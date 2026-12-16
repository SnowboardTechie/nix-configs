#!/usr/bin/env bash
# Nightly backup of macOS Supernote Partner's synced Supernote folder to the NAS
# (services.supernote-nas-backup).
#
# Resolves direct `<PARTNER_ROOT>` (when `<PARTNER_ROOT>/Note` exists) or
# auto-discovers `<PARTNER_ROOT>/*/Supernote`, verifies and publishes
# `supernote.tar.zst` to the NAS under `$TIMEOUT`, and prunes old snapshots past KEEP.
set -euo pipefail
set -C
umask 077

PARTNER_ROOT=${PARTNER_ROOT:-"$HOME/Documents/Supernote Sync"}
MOUNT_POINT=${MOUNT_POINT:?MOUNT_POINT is required}
DEST_DIR=${DEST_DIR:?DEST_DIR is required}
STAGING_DIR=${STAGING_DIR:-"$HOME/.local/state/supernote-nas-backup"}
METRICS_DIR=${METRICS_DIR:-"$HOME/.local/state/supernote-nas-backup/metrics"}
KEEP=${KEEP-14}
TIMEOUT=${TIMEOUT:-300}
ZSTD=${ZSTD:-zstd}
TIMEOUT_CMD=${TIMEOUT_CMD:-timeout}
MOUNT_CMD=${MOUNT_CMD:-/sbin/mount}
MOUNT_DEVICE_CHECK=${MOUNT_DEVICE_CHECK:-1}

STAMP=${STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}
STAMP_RE='^[0-9]{8}T[0-9]{6}Z$'
ARCHIVE=supernote.tar.zst
METRICS_FILE="$METRICS_DIR/supernote-nas-backup.prom"
LOCK_DIR="$STAGING_DIR/lock"
WORK=""
PARTIAL="$DEST_DIR/.partial-$STAMP"
FINAL="$DEST_DIR/$STAMP"
stage="starting"
locked=0
work_made=0
published=0
partial_made=0
archive_bytes=0

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
fail() { stage="$1"; log "ERROR: $1" >&2; exit 1; }
run() { "$TIMEOUT_CMD" -k 5 "$TIMEOUT" "$@"; }
share_test() {
  local rc=0
  run /bin/test "$@" || rc=$?
  case "$rc" in
    0 | 1) return "$rc" ;;
    *) fail "checking share path $2 timed out or failed (exit $rc)" ;;
  esac
}
json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n'; }

previous_success() {
  [ -f "$METRICS_FILE" ] && [ ! -L "$METRICS_FILE" ] || return 0
  sed -n 's/^supernote_nas_backup_last_success_timestamp_seconds \([0-9][0-9]*\)$/\1/p' "$METRICS_FILE" | head -n 1
}

ensure_local_dir() {
  local target="$1" mode="$2" rel rest seg cur
  case "$target" in
    /?*) ;;
    *) log "ERROR: path must be absolute: $target" >&2; return 1 ;;
  esac
  case "$target/" in
    *'/../'* | *'/./'* | *'//'*) log "ERROR: path must be plain: $target" >&2; return 1 ;;
  esac
  cur=""
  rel=${target#/}
  if [ -n "${HOME:-}" ] && { [ "$target" = "$HOME" ] || [[ "$target" == "$HOME"/?* ]]; }; then
    if [ -L "$HOME" ] || [ ! -d "$HOME" ]; then
      log "ERROR: $HOME must not be a symlink" >&2
      return 1
    fi
    [ "$target" = "$HOME" ] && return 0
    cur="$HOME"
    rel=${target#"$HOME"/}
  fi
  rest=$rel
  while [ -n "$rest" ]; do
    seg=${rest%%/*}
    if [ "$seg" = "$rest" ]; then
      rest=""
    else
      rest=${rest#*/}
    fi
    cur="$cur/$seg"
    if [ -L "$cur" ]; then
      log "ERROR: $cur must not be a symlink" >&2
      return 1
    fi
    if [ ! -e "$cur" ]; then
      if [ -z "$rest" ]; then
        mkdir -m "$mode" "$cur" || return 1
      else
        mkdir "$cur" || return 1
      fi
    elif [ ! -d "$cur" ]; then
      log "ERROR: $cur exists and is not a directory" >&2
      return 1
    fi
  done
  if [ -L "$target" ] || [ ! -d "$target" ]; then
    log "ERROR: $target must not be a symlink" >&2
    return 1
  fi
}

write_metrics() {
  local success="$1" now last_success tmp_prom
  now=$(date +%s)
  last_success=$(previous_success)
  [ "$success" = 1 ] && last_success=$now
  ensure_local_dir "$METRICS_DIR" 755 || return 1
  tmp_prom="$METRICS_DIR/.supernote-nas-backup.prom.$$.$RANDOM"
  if ! (
    umask 022
    {
      echo "# HELP supernote_nas_backup_success Whether the last Supernote Partner backup run published an archive to the NAS."
      echo "# TYPE supernote_nas_backup_success gauge"
      echo "supernote_nas_backup_success $success"
      echo "# HELP supernote_nas_backup_last_run_timestamp_seconds When the Supernote Partner backup last finished, successful or not."
      echo "# TYPE supernote_nas_backup_last_run_timestamp_seconds gauge"
      echo "supernote_nas_backup_last_run_timestamp_seconds $now"
      if [ -n "$last_success" ]; then
        echo "# HELP supernote_nas_backup_last_success_timestamp_seconds When a Supernote Partner backup was last published to the NAS."
        echo "# TYPE supernote_nas_backup_last_success_timestamp_seconds gauge"
        echo "supernote_nas_backup_last_success_timestamp_seconds $last_success"
      fi
      if [ "$success" = 1 ]; then
        echo "# HELP supernote_nas_backup_archive_bytes Size of the last published archive."
        echo "# TYPE supernote_nas_backup_archive_bytes gauge"
        echo "supernote_nas_backup_archive_bytes $archive_bytes"
      fi
    } > "$tmp_prom"
  ); then
    rm -f "$tmp_prom"
    return 1
  fi
  if [ -d "$METRICS_FILE" ] && [ ! -L "$METRICS_FILE" ]; then
    rm -f "$tmp_prom"
    return 1
  fi
  if ! mv -fh "$tmp_prom" "$METRICS_FILE"; then
    rm -f "$tmp_prom"
    return 1
  fi
}

on_exit() {
  local code=$?
  trap - EXIT
  [ "$work_made" -eq 1 ] && [ -n "$WORK" ] && rm -rf "$WORK"
  if [ "$code" -ne 0 ] && [ "$published" -eq 0 ] && [ "$partial_made" -eq 1 ]; then
    run rm -rf "$PARTIAL" 2>/dev/null || true
  fi
  if [ "$locked" -eq 1 ]; then
    if [ "$code" -eq 0 ]; then write_metrics 1 || code=1; else write_metrics 0 || true; fi
    rm -f "$LOCK_DIR/pid"
    rmdir "$LOCK_DIR" 2>/dev/null || true
  fi
  [ "$code" -ne 0 ] && log "Backup failed at: $stage" >&2
  exit "$code"
}
trap on_exit EXIT
trap 'exit 143' TERM
trap 'exit 130' HUP INT

# --- lock ------------------------------------------------------------------
ensure_local_dir "$STAGING_DIR" 700 || fail "unsafe staging directory $STAGING_DIR"
ensure_local_dir "$METRICS_DIR" 755 || fail "unsafe metrics directory $METRICS_DIR"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  [ ! -L "$LOCK_DIR" ] || fail "lock path must not be a symlink: $LOCK_DIR"
  holder=""
  if [ -f "$LOCK_DIR/pid" ] && [ ! -L "$LOCK_DIR/pid" ]; then
    holder=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
  fi
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
    log "Another backup (pid $holder) is running; skipping."
    exit 0
  fi
  rm -f "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || fail "could not recover a stale lock at $LOCK_DIR"
  [ ! -L "$LOCK_DIR" ] || fail "lock path must not be a symlink: $LOCK_DIR"
  mkdir "$LOCK_DIR" || fail "could not take the lock at $LOCK_DIR"
  log "Recovered a stale lock."
fi
[ ! -L "$LOCK_DIR" ] || fail "lock path must not be a symlink: $LOCK_DIR"
[ ! -L "$LOCK_DIR/pid" ] || fail "lock pid must not be a symlink: $LOCK_DIR/pid"
echo $$ > "$LOCK_DIR/pid" || fail "could not write lock pid at $LOCK_DIR/pid"
locked=1
shopt -s nullglob
for stale in "$STAGING_DIR"/work-*; do
  if [ -L "$stale" ]; then
    rm -f "$stale" || fail "could not remove symlinked stale working entry $stale"
    log "Removed symlinked stale working entry ${stale##*/}."
  elif [ -d "$stale" ]; then
    rm -rf "$stale" || fail "could not remove the stale working directory $stale"
    log "Removed a stale working directory ${stale##*/}."
  fi
done
shopt -u nullglob

log "=== Supernote NAS backup $STAMP ==="

# --- preflight -------------------------------------------------------------
stage="checking the configuration"
[[ $STAMP =~ $STAMP_RE ]] || fail "STAMP must look like 20260101T000000Z, got '$STAMP'"
case "$KEEP" in '' | *[!0-9]* | 0) fail "KEEP must be a positive integer, got '$KEEP'" ;; esac
case "$TIMEOUT" in '' | *[!0-9]* | 0) fail "TIMEOUT must be a positive integer, got '$TIMEOUT'" ;; esac
case "$DEST_DIR" in
  "$MOUNT_POINT"/?*) ;;
  *) fail "destination $DEST_DIR is not inside the mount point $MOUNT_POINT" ;;
esac
case "$DEST_DIR/" in *'/../'* | *'/./'* | *'//'*) fail "destination $DEST_DIR must be a plain path" ;; esac

if [ -L "$PARTNER_ROOT" ]; then
  fail "Supernote Partner directory must not be a symlink: $PARTNER_ROOT"
elif ! err=$(ls "$PARTNER_ROOT" 2>&1 >/dev/null); then
  case "$err" in
    *"Operation not permitted"* | *"Permission denied"*)
      fail "cannot read $PARTNER_ROOT (grant Full Disk Access to /usr/local/libexec/supernote-nas-backup/launcher under Privacy & Security; never grant FDA to /bin/bash)" ;;
    *)
      fail "Supernote Partner directory not found at $PARTNER_ROOT" ;;
  esac
elif [ ! -d "$PARTNER_ROOT" ]; then
  fail "Supernote Partner directory not found at $PARTNER_ROOT"
fi
if [ -L "$PARTNER_ROOT/Note" ]; then
  fail "Supernote Note directory must not be a symlink: $PARTNER_ROOT/Note"
elif [ -d "$PARTNER_ROOT/Note" ]; then
  has_file=$(find "$PARTNER_ROOT" -type f ! -name '.DS_Store' ! -name '*.tmp' 2>/dev/null | head -n 1 || true)
  [ -n "$has_file" ] || fail "no synced files found under $PARTNER_ROOT"
  source_dir=$PARTNER_ROOT
else
  latest_path=""
  latest_mtime=-1
  for acct in "$PARTNER_ROOT"/*; do
    [ -d "$acct" ] && [ ! -L "$acct" ] || continue
    cand="$acct/Supernote"
    [ -d "$cand" ] && [ ! -L "$cand" ] || continue
    # Pick the account with the newest synced regular file; skip empty accounts.
    mtime=$(find "$cand" -type f ! -name '.DS_Store' ! -name '*.tmp' -exec stat -f %m {} + 2>/dev/null | sort -nr | head -n 1 || true)
    [ -n "$mtime" ] || continue
    if [ "$mtime" -gt "$latest_mtime" ]; then
      latest_mtime=$mtime
      latest_path=$cand
    fi
  done
  [ -n "$latest_path" ] || fail "no synced Supernote folder found under $PARTNER_ROOT"
  source_dir=$latest_path
fi

stage="checking the share is mounted"
mount_table=$("$MOUNT_CMD") || fail "could not read the mount table"
grep -qF " on $MOUNT_POINT (smbfs," <<<"$mount_table" \
  || fail "$MOUNT_POINT is not mounted (no smbfs entry in the mount table)"
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  mp_dev=$(run stat -f %d "$MOUNT_POINT" 2>/dev/null) || fail "cannot stat $MOUNT_POINT"
  parent_dev=$(stat -f %d "$(dirname "$MOUNT_POINT")")
  [ "$mp_dev" != "$parent_dev" ] || fail "$MOUNT_POINT is on the same device as its parent, so it is not a live mount"
fi

# --- archive and verify on local disk --------------------------------------
WORK=$(mktemp -d "$STAGING_DIR/work-${STAMP}.XXXXXX") || fail "could not create working directory under $STAGING_DIR"
[ -d "$WORK" ] && [ ! -L "$WORK" ] || fail "working directory is not a real directory: $WORK"
work_made=1
stage="creating compressed archive"
tar -C "$source_dir" -cf - --exclude '.DS_Store' --exclude '*.tmp' . > "$WORK/members.tar" \
  || fail "archiving $source_dir failed"
[ -f "$WORK/members.tar" ] && [ ! -L "$WORK/members.tar" ] || fail "archive input must be a regular file: $WORK/members.tar"
tar -tf - < "$WORK/members.tar" | grep -v '/$' | LC_ALL=C sort > "$WORK/members" \
  || fail "listing archive members failed"
[ -f "$WORK/members" ] && [ ! -L "$WORK/members" ] || fail "member list must be a regular file: $WORK/members"
files=$(wc -l < "$WORK/members" | tr -d ' ')
"$ZSTD" -q -T0 -c "$WORK/members.tar" > "$WORK/$ARCHIVE" || fail "zstd compression failed"
rm -f "$WORK/members.tar"

stage="verifying archive"
[ -f "$WORK/$ARCHIVE" ] && [ ! -L "$WORK/$ARCHIVE" ] || fail "archive must be a regular file: $WORK/$ARCHIVE"
"$ZSTD" -t -q "$WORK/$ARCHIVE" || fail "zstd integrity check failed"
"$ZSTD" -d -q -c "$WORK/$ARCHIVE" | tar -tf - | grep -v '/$' | LC_ALL=C sort > "$WORK/listed" \
  || fail "reading back $ARCHIVE failed"
[ -f "$WORK/members" ] && [ ! -L "$WORK/members" ] && [ -f "$WORK/listed" ] && [ ! -L "$WORK/listed" ] \
  || fail "verification list must be a regular file"
cmp -s "$WORK/members" "$WORK/listed" \
  || fail "verified member list differs from source ($files files expected)"

archive_sha=$(shasum -a 256 "$WORK/$ARCHIVE" | awk '{print $1}')
archive_bytes=$(stat -f %z "$WORK/$ARCHIVE")
[ ! -L "$WORK/MANIFEST.json" ] && [ ! -e "$WORK/MANIFEST.json" ] || fail "unexpected pre-existing manifest: $WORK/MANIFEST.json"
cat > "$WORK/MANIFEST.json" <<EOF || fail "could not write $WORK/MANIFEST.json"
{"stamp": "$STAMP", "host": "$(json_escape "$(hostname -s)")", "source": "$(json_escape "$source_dir")", "archive": "$ARCHIVE", "sha256": "$archive_sha", "bytes": $archive_bytes, "files": $files, "format": "tar, zstd"}
EOF
[ -f "$WORK/MANIFEST.json" ] && [ ! -L "$WORK/MANIFEST.json" ] || fail "manifest must be a regular file: $WORK/MANIFEST.json"
manifest_sha=$(shasum -a 256 "$WORK/MANIFEST.json" | awk '{print $1}')

# --- publish ---------------------------------------------------------------
stage="writing to the NAS"
nearest_existing="$MOUNT_POINT"
cur="$MOUNT_POINT"
rel_dest=${DEST_DIR#"$MOUNT_POINT"/}
IFS='/' read -r -a dest_parts <<<"$rel_dest"
for seg in "${dest_parts[@]}"; do
  cur="$cur/$seg"
  if share_test -L "$cur"; then
    fail "$cur must not be a symlink"
  fi
  if share_test -e "$cur"; then
    nearest_existing="$cur"
  fi
done
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  [ "$(run stat -L -f %d "$nearest_existing" 2>/dev/null)" = "$mp_dev" ] || fail "$nearest_existing is not on the mounted share"
fi
run mkdir -p "$DEST_DIR" || fail "could not create $DEST_DIR"
if share_test -L "$DEST_DIR"; then
  fail "$DEST_DIR must not be a symlink"
fi
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  [ "$(run stat -L -f %d "$DEST_DIR" 2>/dev/null)" = "$mp_dev" ] || fail "$DEST_DIR is not on the mounted share"
fi
run mkdir "$PARTIAL" || fail "could not create $PARTIAL"
partial_made=1
run cp -P "$WORK/$ARCHIVE" "$WORK/MANIFEST.json" "$PARTIAL/" || fail "copying to $PARTIAL failed"
stage="reading the NAS copy back"
for f in "$ARCHIVE" MANIFEST.json; do
  if [ "$f" = "$ARCHIVE" ]; then want="$archive_sha"; else want="$manifest_sha"; fi
  if share_test -L "$PARTIAL/$f"; then
    fail "NAS copy $PARTIAL/$f must not be a symlink"
  fi
  if ! share_test -f "$PARTIAL/$f"; then
    fail "NAS copy $PARTIAL/$f is not a regular file"
  fi
  got=$(run shasum -a 256 "$PARTIAL/$f" | awk '{print $1}') || fail "could not read back $f"
  [ "$want" = "$got" ] || fail "checksum mismatch on the NAS copy of $f"
done
stage="publishing"
if share_test -L "$FINAL" || share_test -e "$FINAL"; then
  fail "destination snapshot already exists or is a symlink: $FINAL"
fi
run mv -h "$PARTIAL" "$FINAL" || fail "could not rename $PARTIAL to $FINAL"
published=1
log "Published $FINAL ($files files, $archive_bytes bytes from $source_dir)."

# --- retention (only after a successful publish) ---------------------------
stage="pruning old backups"
listing=$(run find "$DEST_DIR" -mindepth 1 -maxdepth 1 -type d -print) || fail "could not list $DEST_DIR"
backups=()
partials=()
while IFS= read -r path; do
  name=${path##*/}
  if [[ $name =~ $STAMP_RE ]]; then
    backups+=("$name")
  elif [[ $name == .partial-* && ${name#.partial-} =~ $STAMP_RE ]]; then
    partials+=("$name")
  fi
done < <(printf '%s\n' "$listing" | LC_ALL=C sort)
excess=$(( ${#backups[@]} - KEEP ))
i=0
while [ "$i" -lt "$excess" ]; do
  run rm -rf "${DEST_DIR:?}/${backups[$i]}" || fail "could not remove old backup ${backups[$i]}"
  log "Removed old backup ${backups[$i]}."
  i=$((i + 1))
done
for name in ${partials[@]+"${partials[@]}"}; do
  run rm -rf "${DEST_DIR:?}/$name" || fail "could not remove unfinished $name"
  log "Removed unfinished $name."
done

stage="done"
log "=== done ==="
