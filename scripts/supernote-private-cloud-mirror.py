#!/usr/bin/env python3
"""Mirror Allen Porter Open Private Cloud SQLite VFS + blobs to plain Supernote folders.

Reads `<storage-dir>/system/supernote.db` in read-only mode, resolves active files in the
user's VFS (`f_user_file`), unwraps Ratta category containers (`NOTE/Note` -> `Note`,
`NOTE/MyStyle` -> `MyStyle`, `DOCUMENT/Document` -> `Document`), and mirrors plain files
atomically into `<mirror-dir>` without symlinks.

Also writes Prometheus textfile metrics to `<metrics-dir>/supernote-private-cloud-mirror.prom`.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path

OS_ROOT_SYMLINKS = frozenset({Path("/var"), Path("/tmp"), Path("/etc")})


def _nfc_key(s: str) -> str:
    """Normalize Unicode composition cleanly while preserving letter case."""
    return unicodedata.normalize("NFC", s)


def _apfs_key(s: str) -> str:
    """Normalize Unicode and case the way APFS compares path components."""
    return _nfc_key(s).casefold()

USER_DATA_BUCKET = "supernote-user-data"
CATEGORY_CONTAINERS = {"NOTE", "DOCUMENT"}
SYSTEM_CATEGORY_CONTAINER_MAP = {
    "Note": "NOTE",
    "MyStyle": "NOTE",
    "Document": "DOCUMENT",
}
PROM_FILENAME = "supernote-private-cloud-mirror.prom"
LAST_SUCCESS_RE = re.compile(
    r"^supernote_mirror_last_success_timestamp_seconds\s+(\d+)$",
    re.MULTILINE,
)


class MirrorError(RuntimeError):
    """Raised on any consistency, security, or filesystem error during mirroring."""


def _validate_plain_dir_path(raw: str, label: str) -> Path:
    if not raw or "\n" in raw or "\r" in raw or "\x00" in raw:
        raise MirrorError(f"{label} must be a non-empty plain path")
    p = Path(raw)
    if not p.is_absolute():
        raise MirrorError(f"{label} must be an absolute path: {raw}")
    if len(p.parts) < 2:
        raise MirrorError(f"{label} must not be filesystem root: {raw}")
    if any(part in ("", ".", "..") for part in p.parts[1:]):
        raise MirrorError(f"{label} must not contain traversal segments: {raw}")
    if "//" in raw:
        raise MirrorError(f"{label} must not contain empty path segments: {raw}")
    return p


def _verify_existing_path_no_symlinks(path: Path) -> None:
    """Refuse symlinks on any existing ancestor or target component without creating directories."""
    for seg in list(reversed(path.parents)) + [path]:
        if seg == Path("/") or seg in OS_ROOT_SYMLINKS:
            continue
        if seg.is_symlink():
            raise MirrorError(f"path must not be or traverse a symlink: {seg}")
        if not seg.exists():
            break


def _verify_mirror_disjoint(mirror_dir: Path, protected: list[Path]) -> None:
    """Refuse overlapping mirrorDir and runtime storage/manifest paths before pruning."""
    mirror_variants = {_apfs_key(os.path.normpath(str(mirror_dir))), _apfs_key(os.path.realpath(mirror_dir))}
    if "/" in mirror_variants:
        raise MirrorError(f"mirror-dir must not resolve to filesystem root: {mirror_dir}")
    for item in protected:
        item_variants = {_apfs_key(os.path.normpath(str(item))), _apfs_key(os.path.realpath(item))}
        for m in mirror_variants:
            for p in item_variants:
                if m == p or p.startswith(m + "/") or m.startswith(p + "/"):
                    raise MirrorError(f"mirror-dir {mirror_dir} overlaps protected path {item}")


def _ensure_dir_no_symlinks(path: Path, mode: int = 0o700, root: Path | None = None) -> None:
    """Create directories if needed while refusing symlinks along every created/verified segment."""
    if path.is_symlink():
        raise MirrorError(f"path must not be a symlink: {path}")
    if root is not None:
        if root.is_symlink():
            raise MirrorError(f"path must not be a symlink: {root}")
        if path != root:
            try:
                rel = path.relative_to(root)
            except ValueError as err:
                raise MirrorError(f"path {path} is not under {root}") from err
            cur = root
            for i, part in enumerate(rel.parts):
                cur = cur / part
                if cur.is_symlink():
                    raise MirrorError(f"path must not traverse a symlink: {cur}")
                if not cur.exists():
                    cur.mkdir(mode=mode if i == len(rel.parts) - 1 else 0o755)
                elif not cur.is_dir():
                    raise MirrorError(f"expected directory at {cur}")
    else:
        ancestors = list(reversed(path.parents)) + [path]
        missing: list[Path] = []
        for idx, seg in enumerate(ancestors):
            if seg == Path("/") or seg in OS_ROOT_SYMLINKS:
                continue
            if seg.is_symlink():
                raise MirrorError(f"path must not be or traverse a symlink: {seg}")
            if seg.exists():
                if not seg.is_dir():
                    raise MirrorError(f"expected directory at {seg}")
            else:
                missing = ancestors[idx:]
                break
        for i, d in enumerate(missing):
            d.mkdir(mode=mode if i == len(missing) - 1 else 0o755)
    if path.is_symlink() or not path.is_dir():
        raise MirrorError(f"expected non-symlink directory at {path}")


def _read_previous_last_success(metrics_file: Path) -> int | None:
    if not metrics_file.exists() or metrics_file.is_symlink() or metrics_file.is_dir():
        return None
    try:
        text = metrics_file.read_text(encoding="utf-8")
    except OSError:
        return None
    match = LAST_SUCCESS_RE.search(text)
    return int(match.group(1)) if match else None


def _write_metrics(
    metrics_dir: Path,
    *,
    success: int,
    bootstrapped: int,
    files_count: int,
) -> None:
    _ensure_dir_no_symlinks(metrics_dir, mode=0o755)
    metrics_file = metrics_dir / PROM_FILENAME
    if metrics_file.is_symlink() or (metrics_file.exists() and metrics_file.is_dir()):
        raise MirrorError(f"metrics target is invalid: {metrics_file}")

    now = int(time.time())
    last_success = now if success == 1 and bootstrapped == 1 else _read_previous_last_success(metrics_file)

    lines = [
        "# HELP supernote_mirror_success Whether the last Supernote Private Cloud plain-file mirror succeeded.",
        "# TYPE supernote_mirror_success gauge",
        f"supernote_mirror_success {success}",
        "# HELP supernote_mirror_bootstrapped Whether Supernote Private Cloud has at least one active user account.",
        "# TYPE supernote_mirror_bootstrapped gauge",
        f"supernote_mirror_bootstrapped {bootstrapped}",
        "# HELP supernote_mirror_files Number of active files currently mirrored.",
        "# TYPE supernote_mirror_files gauge",
        f"supernote_mirror_files {files_count}",
        "# HELP supernote_mirror_last_run_timestamp_seconds Epoch seconds when the mirror run last finished.",
        "# TYPE supernote_mirror_last_run_timestamp_seconds gauge",
        f"supernote_mirror_last_run_timestamp_seconds {now}",
    ]
    if last_success is not None:
        lines.extend(
            [
                "# HELP supernote_mirror_last_success_timestamp_seconds Epoch seconds when a bootstrapped mirror run last succeeded.",
                "# TYPE supernote_mirror_last_success_timestamp_seconds gauge",
                f"supernote_mirror_last_success_timestamp_seconds {last_success}",
            ]
        )

    tmp_path = metrics_dir / f".{PROM_FILENAME}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, metrics_file)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _validate_segment(segment: str) -> None:
    if (
        not segment
        or segment in (".", "..")
        or "/" in segment
        or "\\" in segment
        or "\x00" in segment
    ):
        raise MirrorError(f"invalid VFS path segment: {segment!r}")


def _unwrap_category_segments(segments: list[str]) -> list[str]:
    if len(segments) >= 2:
        expected_container = SYSTEM_CATEGORY_CONTAINER_MAP.get(segments[1])
        if expected_container is not None and segments[0] == expected_container:
            return segments[1:]
    return segments


def _select_user(conn: sqlite3.Connection, requested_email: str | None) -> int | None:
    try:
        rows = conn.execute(
            "SELECT id, email FROM users WHERE is_active = 1 ORDER BY id ASC"
        ).fetchall()
    except sqlite3.OperationalError as err:
        if "no such table" in str(err).lower():
            return None
        raise

    if not rows:
        return None

    if requested_email is not None:
        for user_id, email in rows:
            if email == requested_email:
                return int(user_id)
        raise MirrorError(f"active user {requested_email!r} was not found in supernote.db")

    if len(rows) > 1:
        raise MirrorError(
            f"multiple active users exist ({len(rows)}); pass --user-email to disambiguate"
        )
    return int(rows[0][0])


def _resolve_vfs(
    conn: sqlite3.Connection, user_id: int
) -> tuple[dict[tuple[str, ...], dict], set[tuple[str, ...]]]:
    rows = conn.execute(
        """
        SELECT id, directory_id, file_name, is_folder, size, storage_key, update_time
        FROM f_user_file
        WHERE user_id = ? AND is_active = 'Y'
        """,
        (user_id,),
    ).fetchall()

    nodes: dict[int, tuple[int, str, str, int, str | None, int]] = {}
    for row in rows:
        node_id = int(row[0])
        dir_id = int(row[1])
        file_name = str(row[2])
        is_folder = str(row[3])
        size = int(row[4] or 0)
        storage_key = None if row[5] is None else str(row[5])
        update_time = int(row[6] or 0)
        if node_id in nodes:
            raise MirrorError(f"duplicate active VFS node id: {node_id}")
        nodes[node_id] = (dir_id, file_name, is_folder, size, storage_key, update_time)

    resolved_cache: dict[int, list[str] | None] = {}

    def resolve_chain(node_id: int) -> list[str] | None:
        if node_id in resolved_cache:
            return resolved_cache[node_id]
        chain: list[str] = []
        visiting: set[int] = set()
        cur = node_id
        while cur != 0:
            if cur in visiting:
                raise MirrorError(f"cycle detected in f_user_file at node id {cur}")
            if cur not in nodes:
                print(
                    f"WARN: skipping orphaned VFS node {node_id} (missing parent {cur})",
                    file=sys.stderr,
                )
                resolved_cache[node_id] = None
                return None
            visiting.add(cur)
            parent_id, name, _, _, _, _ = nodes[cur]
            _validate_segment(name)
            chain.append(name)
            cur = parent_id
        chain.reverse()
        resolved_cache[node_id] = chain
        return chain

    active_files: dict[tuple[str, ...], dict] = {}
    active_file_norm: set[str] = set()
    active_dirs: set[tuple[str, ...]] = set()
    active_dir_norm: set[str] = set()

    for node_id, (_, _, is_folder, size, storage_key, update_time) in nodes.items():
        raw_segments = resolve_chain(node_id)
        if raw_segments is None:
            continue
        norm = _unwrap_category_segments(raw_segments)
        if not norm:
            continue
        norm_tuple = tuple(norm)
        if is_folder == "Y":
            if len(norm_tuple) == 1 and norm_tuple[0] in CATEGORY_CONTAINERS:
                continue
            for i in range(1, len(norm_tuple) + 1):
                prefix = norm_tuple[:i]
                active_dirs.add(prefix)
                active_dir_norm.add(_apfs_key("/".join(prefix)))
        else:
            if not storage_key or len(storage_key) < 3 or "/" in storage_key or "\\" in storage_key or ".." in storage_key:
                raise MirrorError(f"invalid storage_key for node {node_id}: {storage_key!r}")
            folded = _apfs_key("/".join(norm_tuple))
            if folded in active_file_norm:
                raise MirrorError(f"duplicate normalized VFS target path: {'/'.join(norm_tuple)}")
            active_file_norm.add(folded)
            for i in range(1, len(norm_tuple)):
                prefix = norm_tuple[:i]
                active_dirs.add(prefix)
                active_dir_norm.add(_apfs_key("/".join(prefix)))
            active_files[norm_tuple] = {
                "storage_key": storage_key,
                "size": size,
                "update_time": update_time,
            }

    # Verify a file path does not collide with a directory path (including NFC/case-folded)
    for file_parts in active_files:
        if _apfs_key("/".join(file_parts)) in active_dir_norm:
            raise MirrorError(f"VFS path collides between file and directory: {'/'.join(file_parts)}")

    return active_files, active_dirs


def _load_manifest(manifest_path: Path) -> dict[str, dict]:
    if not manifest_path.exists():
        return {}
    if manifest_path.is_symlink() or manifest_path.is_dir():
        raise MirrorError(f"manifest path is invalid: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        print(f"WARN: ignoring unreadable manifest {manifest_path}: {err}", file=sys.stderr)
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return {}
    return data["files"]


def _write_manifest(manifest_path: Path, files_map: dict[str, dict]) -> None:
    _ensure_dir_no_symlinks(manifest_path.parent, mode=0o700)
    if manifest_path.is_symlink() or (manifest_path.exists() and manifest_path.is_dir()):
        raise MirrorError(f"manifest path is invalid: {manifest_path}")
    tmp_path = manifest_path.parent / f".{manifest_path.name}.tmp.{os.getpid()}"
    payload = {"version": 1, "files": files_map}
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, manifest_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _verify_existing_tree_no_symlinks(mirror_dir: Path) -> None:
    if mirror_dir.is_symlink():
        raise MirrorError(f"mirror directory must not be a symlink: {mirror_dir}")
    for root_str, dirnames, filenames in os.walk(mirror_dir, followlinks=False):
        root_p = Path(root_str)
        for name in dirnames + filenames:
            candidate = root_p / name
            if candidate.is_symlink():
                raise MirrorError(f"refusing symlink inside mirror directory: {candidate}")


def _copy_atomic(src: Path, dst: Path, mtime_ms: int) -> None:
    tmp_path = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    try:
        src_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(src_fd, "rb") as src_f:
            dst_fd = os.open(
                tmp_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o644,
            )
            with os.fdopen(dst_fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f, 1024 * 1024)
                dst_f.flush()
                os.fsync(dst_f.fileno())
        if mtime_ms > 0:
            mtime_sec = mtime_ms // 1000
            os.utime(tmp_path, (mtime_sec, mtime_sec))
        os.replace(tmp_path, dst)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prune_mirror(
    mirror_dir: Path,
    active_file_keys: set[str],
    active_dir_keys: set[str],
) -> None:
    """Remove stale files, leftover temp files, and non-active directories."""
    for root_str, dirnames, filenames in os.walk(mirror_dir, topdown=False, followlinks=False):
        root_p = Path(root_str)
        for fname in filenames:
            fp = root_p / fname
            if fp.is_symlink():
                raise MirrorError(f"refusing symlink during prune: {fp}")
            if _nfc_key(str(fp.relative_to(mirror_dir))) not in active_file_keys:
                fp.unlink()
        for dname in dirnames:
            dp = root_p / dname
            if dp.is_symlink():
                raise MirrorError(f"refusing symlink dir during prune: {dp}")
            if _nfc_key(str(dp.relative_to(mirror_dir))) not in active_dir_keys:
                try:
                    dp.rmdir()
                except OSError as err:
                    raise MirrorError(f"failed to prune directory {dp}: {err}") from err


def sync_mirror(
    storage_dir: Path,
    mirror_dir: Path,
    manifest_path: Path,
    metrics_dir: Path,
    user_email: str | None,
) -> tuple[int, int]:
    """Run one serialized mirror pass. Returns (bootstrapped, files_count)."""
    _verify_existing_path_no_symlinks(storage_dir)
    _verify_existing_path_no_symlinks(storage_dir / "system")
    _verify_existing_path_no_symlinks(mirror_dir)
    _ensure_dir_no_symlinks(manifest_path.parent, mode=0o700)
    lock_path = manifest_path.parent / f"{manifest_path.name}.lock"
    _verify_mirror_disjoint(mirror_dir, [storage_dir, manifest_path, lock_path, metrics_dir])
    if lock_path.is_symlink():
        raise MirrorError(f"lock path must not be a symlink: {lock_path}")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return _sync_mirror_locked(storage_dir, mirror_dir, manifest_path, user_email)
    finally:
        os.close(lock_fd)


def _sync_mirror_locked(
    storage_dir: Path,
    mirror_dir: Path,
    manifest_path: Path,
    user_email: str | None,
) -> tuple[int, int]:
    _verify_existing_path_no_symlinks(storage_dir)
    _verify_existing_path_no_symlinks(storage_dir / "system")
    db_path = storage_dir / "system" / "supernote.db"
    if db_path.is_symlink():
        raise MirrorError(f"database path must not be a symlink: {db_path}")
    if not db_path.exists():
        _ensure_dir_no_symlinks(mirror_dir, mode=0o700)
        return (0, 0)
    if not db_path.is_file():
        raise MirrorError(f"database path is not a regular file: {db_path}")

    # Query DB in read-only URI mode and close promptly before doing file copies.
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10.0)
    try:
        user_id = _select_user(conn, user_email)
        if user_id is None:
            _ensure_dir_no_symlinks(mirror_dir, mode=0o700)
            return (0, 0)
        active_files, active_dirs = _resolve_vfs(conn, user_id)
    finally:
        conn.close()

    _ensure_dir_no_symlinks(mirror_dir, mode=0o700)
    _verify_existing_tree_no_symlinks(mirror_dir)

    blob_root = storage_dir / USER_DATA_BUCKET
    _verify_existing_path_no_symlinks(blob_root)
    if blob_root.exists() and not blob_root.is_dir():
        raise MirrorError(f"storage blob directory must be a real directory: {blob_root}")

    # Pre-validate all target blobs BEFORE pruning so a failing run leaves mirror_dir intact.
    validated_blobs: dict[tuple[str, ...], Path] = {}
    for file_parts, meta in active_files.items():
        rel_str = "/".join(file_parts)
        storage_key = meta["storage_key"]
        prefix_dir = blob_root / storage_key[:2]
        if prefix_dir.is_symlink() or not prefix_dir.exists() or not prefix_dir.is_dir():
            raise MirrorError(f"invalid or missing blob prefix directory for {rel_str}: {prefix_dir}")
        raw_blob = prefix_dir / storage_key
        if raw_blob.is_symlink() or not raw_blob.exists() or not raw_blob.is_file():
            raise MirrorError(f"missing or symlinked blob for {rel_str}: {raw_blob}")
        validated_blobs[file_parts] = raw_blob

    prior_manifest = _load_manifest(manifest_path)

    # Prune deleted/stale paths (using case-sensitive NFC keys so case-only renames
    # update on APFS) BEFORE creating dirs or copying files so file <-> dir
    # transitions at the same VFS path succeed cleanly.
    active_file_keys = {_nfc_key(os.path.join(*parts)) for parts in active_files}
    active_dir_keys = {_nfc_key(os.path.join(*parts)) for parts in active_dirs}
    _prune_mirror(mirror_dir, active_file_keys, active_dir_keys)

    for dir_parts in sorted(active_dirs):
        _ensure_dir_no_symlinks(mirror_dir.joinpath(*dir_parts), mode=0o755, root=mirror_dir)

    new_manifest: dict[str, dict] = {}
    for file_parts, meta in sorted(active_files.items()):
        rel_str = "/".join(file_parts)
        storage_key = meta["storage_key"]
        raw_blob = validated_blobs[file_parts]

        dst_path = mirror_dir.joinpath(*file_parts)
        _ensure_dir_no_symlinks(dst_path.parent, mode=0o755, root=mirror_dir)
        if dst_path.is_symlink():
            raise MirrorError(f"destination path must not be a symlink: {dst_path}")
        if dst_path.exists() and dst_path.is_dir():
            raise MirrorError(f"destination path is a directory where a file belongs: {dst_path}")

        src_stat = raw_blob.stat()
        expected_mtime_sec = meta["update_time"] // 1000 if meta["update_time"] > 0 else None
        prev = prior_manifest.get(rel_str)
        up_to_date = False
        if (
            dst_path.exists()
            and dst_path.is_file()
            and isinstance(prev, dict)
            and prev.get("storage_key") == storage_key
            and prev.get("size") == meta["size"]
            and prev.get("update_time") == meta["update_time"]
        ):
            dst_stat = dst_path.stat()
            if dst_stat.st_size == src_stat.st_size and (
                expected_mtime_sec is None or int(dst_stat.st_mtime) == expected_mtime_sec
            ):
                up_to_date = True

        if not up_to_date:
            _copy_atomic(raw_blob, dst_path, meta["update_time"])

        new_manifest[rel_str] = {
            "storage_key": storage_key,
            "size": meta["size"],
            "update_time": meta["update_time"],
        }

    _write_manifest(manifest_path, new_manifest)
    return (1, len(new_manifest))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mirror Supernote Private Cloud VFS to plain files.")
    parser.add_argument("--storage-dir", required=True)
    parser.add_argument("--mirror-dir", required=True)
    parser.add_argument("--manifest-path", required=True)
    parser.add_argument("--metrics-dir", required=True)
    parser.add_argument("--user-email", default=None)
    args = parser.parse_args(argv)

    metrics_dir: Path | None = None
    try:
        storage_dir = _validate_plain_dir_path(args.storage_dir, "storage-dir")
        mirror_dir = _validate_plain_dir_path(args.mirror_dir, "mirror-dir")
        manifest_path = _validate_plain_dir_path(args.manifest_path, "manifest-path")
        metrics_dir = _validate_plain_dir_path(args.metrics_dir, "metrics-dir")
        bootstrapped, files_count = sync_mirror(
            storage_dir=storage_dir,
            mirror_dir=mirror_dir,
            manifest_path=manifest_path,
            metrics_dir=metrics_dir,
            user_email=args.user_email,
        )
        _write_metrics(
            metrics_dir,
            success=1,
            bootstrapped=bootstrapped,
            files_count=files_count,
        )
        return 0
    except Exception as err:
        print(f"ERROR: {err}", file=sys.stderr)
        if metrics_dir is not None:
            try:
                _write_metrics(
                    metrics_dir,
                    success=0,
                    bootstrapped=0,
                    files_count=0,
                )
            except Exception as merr:
                print(f"ERROR: failed writing failure metrics: {merr}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
