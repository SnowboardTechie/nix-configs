#!/usr/bin/env bash
# Nightly verified backup of Studio's Supernote Private Cloud into iCloud-synced
# Documents (`~/Documents/Supernote Private Cloud` by default):
# 1. Refreshes the plain-file VFS mirror (`Files/`).
# 2. Takes an online SQLite backup (`supernote.db`), checks `PRAGMA quick_check`,
#    zstd-compresses + tests (`zstd -t`), verifies SHA-256 readback into `db/`,
#    and retains KEEP stamped DB snapshots.
# 3. Copies the server's blob store (`supernote-user-data/`) into `blobs/`
#    without deleting, so every retained `db/` snapshot plus `blobs/` restores
#    the server (`Files/` stays the human-readable copy).
# 4. Writes Prometheus textfile metrics to `$METRICS_DIR/supernote-icloud-backup.prom`.
set -euo pipefail
set -C
umask 077

STORAGE_DIR=${STORAGE_DIR:?STORAGE_DIR is required}
MIRROR_DIR=${MIRROR_DIR:?MIRROR_DIR is required}
MANIFEST_PATH=${MANIFEST_PATH:?MANIFEST_PATH is required}
DEST_DIR=${DEST_DIR:-"$HOME/Documents/Supernote Private Cloud"}
STAGING_DIR=${STAGING_DIR:?STAGING_DIR is required}
METRICS_DIR=${METRICS_DIR:?METRICS_DIR is required}
KEEP=${KEEP:-7}
PYTHON=${PYTHON:-python3}
MIRROR_SCRIPT=${MIRROR_SCRIPT:?MIRROR_SCRIPT is required}
SQLITE3=${SQLITE3:-sqlite3}
ZSTD=${ZSTD:-zstd}
RSYNC=${RSYNC:-/usr/bin/rsync}
USER_EMAIL=${USER_EMAIL:-}

STAMP=${STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}
STAMP_RE='^[0-9]{8}T[0-9]{6}Z$'
METRICS_FILE="$METRICS_DIR/supernote-icloud-backup.prom"
LOCK_DIR="$STAGING_DIR/lock"
WORK=""
stage="starting"
locked=0
work_made=0
bootstrapped=0
mirror_ok=1
db_bytes=0
files_count=0
blobs_count=0

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
fail() { stage="$1"; log "ERROR: $1" >&2; exit 1; }

previous_success() {
  [ -f "$METRICS_FILE" ] && [ ! -L "$METRICS_FILE" ] || return 0
  sed -n 's/^supernote_icloud_backup_last_success_timestamp_seconds \([0-9][0-9]*\)$/\1/p' "$METRICS_FILE" | head -n 1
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
  if [ "$success" = 1 ] && [ "$bootstrapped" = 1 ]; then
    last_success=$now
  fi
  ensure_local_dir "$METRICS_DIR" 755 || return 1
  tmp_prom="$METRICS_DIR/.supernote-icloud-backup.prom.$$.$RANDOM"
  if ! (
    umask 022
    {
      echo "# HELP supernote_icloud_backup_success Whether the last Supernote Private Cloud iCloud backup run succeeded."
      echo "# TYPE supernote_icloud_backup_success gauge"
      echo "supernote_icloud_backup_success $success"
      echo "# HELP supernote_icloud_backup_bootstrapped Whether Supernote Private Cloud has at least one active user account."
      echo "# TYPE supernote_icloud_backup_bootstrapped gauge"
      echo "supernote_icloud_backup_bootstrapped $bootstrapped"
      echo "# HELP supernote_icloud_backup_last_run_timestamp_seconds When the Supernote Private Cloud iCloud backup last finished, successful or not."
      echo "# TYPE supernote_icloud_backup_last_run_timestamp_seconds gauge"
      echo "supernote_icloud_backup_last_run_timestamp_seconds $now"
      if [ -n "$last_success" ]; then
        echo "# HELP supernote_icloud_backup_last_success_timestamp_seconds When a bootstrapped Supernote Private Cloud iCloud backup last succeeded."
        echo "# TYPE supernote_icloud_backup_last_success_timestamp_seconds gauge"
        echo "supernote_icloud_backup_last_success_timestamp_seconds $last_success"
      fi
      if [ "$success" = 1 ] && [ "$bootstrapped" = 1 ]; then
        echo "# HELP supernote_icloud_backup_db_bytes Size of the last published compressed supernote.db archive."
        echo "# TYPE supernote_icloud_backup_db_bytes gauge"
        echo "supernote_icloud_backup_db_bytes $db_bytes"
        echo "# HELP supernote_icloud_backup_files Number of plain files synced to iCloud Drive."
        echo "# TYPE supernote_icloud_backup_files gauge"
        echo "supernote_icloud_backup_files $files_count"
        echo "# HELP supernote_icloud_backup_blobs Number of server blob-store files synced to iCloud Drive."
        echo "# TYPE supernote_icloud_backup_blobs gauge"
        echo "supernote_icloud_backup_blobs $blobs_count"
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
  if [ "$work_made" -eq 1 ] && [ -n "$WORK" ]; then
    rm -rf "$WORK"
  fi
  if [ "$locked" -eq 1 ]; then
    if [ "$code" -eq 0 ]; then
      write_metrics 1 || code=1
    else
      write_metrics 0 || true
    fi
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
  elif [ -d "$stale" ]; then
    rm -rf "$stale" || fail "could not remove stale working directory $stale"
  fi
done
shopt -u nullglob

log "=== Supernote Private Cloud iCloud backup $STAMP ==="

# --- preflight & bootstrap check -------------------------------------------
stage="checking the configuration"
[[ $STAMP =~ $STAMP_RE ]] || fail "STAMP must look like 20260101T000000Z, got '$STAMP'"
case "$KEEP" in '' | *[!0-9]* | 0) fail "KEEP must be a positive integer, got '$KEEP'" ;; esac

ensure_local_dir "$STORAGE_DIR" 700 || fail "unsafe storage directory $STORAGE_DIR"
[ ! -L "$STORAGE_DIR/system" ] || fail "storage system path must not be a symlink: $STORAGE_DIR/system"
[ ! -L "$MIRROR_DIR" ] || fail "mirror directory must not be a symlink: $MIRROR_DIR"
[ ! -L "$DEST_DIR" ] || fail "destination directory must not be a symlink: $DEST_DIR"
BLOB_DIR="$STORAGE_DIR/supernote-user-data"
[ ! -L "$BLOB_DIR" ] || fail "blob store must not be a symlink: $BLOB_DIR"

db_file="$STORAGE_DIR/system/supernote.db"
[ ! -L "$db_file" ] || fail "database path must not be a symlink: $db_file"
if [ ! -e "$db_file" ]; then
  log "Supernote Private Cloud database not initialized yet at $db_file; skipping backup cleanly."
  bootstrapped=0
  exit 0
fi
[ -f "$db_file" ] || fail "database path is not a regular file: $db_file"

user_table=$("$SQLITE3" -readonly "$db_file" ".timeout 10000" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='users';") || fail "could not inspect SQLite schema"
if [ "$user_table" -eq 0 ]; then
  log "Supernote Private Cloud database schema not bootstrapped yet; skipping backup cleanly."
  bootstrapped=0
  exit 0
fi

active_users=$("$SQLITE3" -readonly "$db_file" ".timeout 10000" "SELECT count(*) FROM users WHERE is_active = 1;") || fail "could not count active users"
if [ "$active_users" -eq 0 ]; then
  log "Supernote Private Cloud has no active user account yet; skipping backup cleanly."
  bootstrapped=0
  exit 0
fi
bootstrapped=1

# --- step A: refresh plain mirror ------------------------------------------
# A mirror refusal (e.g. APFS-colliding folders) must not cost the server backup:
# keep the previous Files/, still back up db/ and blobs/, then fail at the end.
stage="refreshing local VFS mirror"
mirror_cmd=("$PYTHON" "$MIRROR_SCRIPT" --storage-dir "$STORAGE_DIR" --mirror-dir "$MIRROR_DIR" --manifest-path "$MANIFEST_PATH" --metrics-dir "$METRICS_DIR")
if [ -n "$USER_EMAIL" ]; then
  mirror_cmd+=(--user-email "$USER_EMAIL")
fi
if ! "${mirror_cmd[@]}"; then
  mirror_ok=0
  log "WARN: mirror refresh failed; keeping the previous Files/ and backing up db/ and blobs/" >&2
fi

# --- step B: online SQLite backup & verify ---------------------------------
WORK=$(mktemp -d "$STAGING_DIR/work-${STAMP}.XXXXXX") || fail "could not create working directory under $STAGING_DIR"
[ -d "$WORK" ] && [ ! -L "$WORK" ] || fail "working directory is not a real directory: $WORK"
work_made=1

stage="backing up SQLite database"
"$SQLITE3" "$db_file" ".timeout 10000" ".backup '$WORK/supernote.db'" || fail "SQLite online backup failed"
[ -f "$WORK/supernote.db" ] && [ ! -L "$WORK/supernote.db" ] || fail "backed up SQLite file missing: $WORK/supernote.db"

qc=$("$SQLITE3" "$WORK/supernote.db" "PRAGMA quick_check;") || fail "SQLite PRAGMA quick_check failed"
[ "$qc" = "ok" ] || fail "SQLite quick_check did not return ok: '$qc'"

db_archive_name="supernote-${STAMP}.db.zst"
"$ZSTD" -q -o "$WORK/$db_archive_name" "$WORK/supernote.db" || fail "zstd compression failed"
"$ZSTD" -t -q "$WORK/$db_archive_name" || fail "zstd integrity check failed"

db_sha=$(shasum -a 256 "$WORK/$db_archive_name" | awk '{print $1}')
db_bytes=$(stat -f %z "$WORK/$db_archive_name")

# --- step C: publish to DEST_DIR -------------------------------------------
stage="publishing to iCloud Drive"
ensure_local_dir "$DEST_DIR" 700 || fail "cannot prepare $DEST_DIR (allow Documents access for the launcher if macOS prompts)"
ensure_local_dir "$DEST_DIR/Files" 755 || fail "cannot prepare $DEST_DIR/Files"
ensure_local_dir "$DEST_DIR/db" 700 || fail "cannot prepare $DEST_DIR/db"
ensure_local_dir "$DEST_DIR/blobs" 700 || fail "cannot prepare $DEST_DIR/blobs"

# Refuse symlinks inside DEST_DIR/Files, DEST_DIR/db or DEST_DIR/blobs before syncing.
if [ -n "$(find "$DEST_DIR/Files" "$DEST_DIR/db" "$DEST_DIR/blobs" -type l 2>/dev/null | head -n 1)" ]; then
  fail "refusing pre-existing symlink under $DEST_DIR"
fi

# Hold the mirror's flock (macOS lockf(1) uses flock(2)) across rsync so a concurrent
# launchd mirror run cannot mutate files or leave .*.tmp.* behind.
if [ "$mirror_ok" = 1 ]; then
  [ ! -L "${MANIFEST_PATH}.lock" ] || fail "mirror lock must not be a symlink: ${MANIFEST_PATH}.lock"
  /usr/bin/lockf -k "${MANIFEST_PATH}.lock" "$RSYNC" -a --delete --no-links --exclude='.DS_Store' --exclude='.*.tmp.*' "$MIRROR_DIR/" "$DEST_DIR/Files/" || fail "rsync of mirrored files failed"
fi
files_count=$(find "$DEST_DIR/Files" -type f 2>/dev/null | wc -l | tr -d ' ')

# Blob store, copied after the DB snapshot so blobs it references are present; only a
# blob purged in the minutes between the two steps can be missing from this run.
# No --delete: upstream gives each revision a new blob key and deletes the superseded
# one, so older db/ snapshots still need blobs the live store has dropped.
stage="copying the blob store"
if [ -d "$BLOB_DIR" ]; then
  "$RSYNC" -a --no-links --exclude='.DS_Store' "$BLOB_DIR/" "$DEST_DIR/blobs/" || fail "rsync of the blob store failed"
fi
blobs_count=$(find "$DEST_DIR/blobs" -type f 2>/dev/null | wc -l | tr -d ' ')

partial_db="$DEST_DIR/db/.partial-${db_archive_name}"
final_db="$DEST_DIR/db/$db_archive_name"
rm -f "$partial_db"
cp -P "$WORK/$db_archive_name" "$partial_db" || fail "copying $db_archive_name failed"
[ -f "$partial_db" ] && [ ! -L "$partial_db" ] || fail "copied DB archive is invalid: $partial_db"
got_sha=$(shasum -a 256 "$partial_db" | awk '{print $1}')
[ "$db_sha" = "$got_sha" ] || fail "SHA-256 mismatch on copied $db_archive_name"
mv -fh "$partial_db" "$final_db" || fail "moving $db_archive_name into place failed"

# --- step D: retention on DB snapshots -------------------------------------
stage="pruning old DB backups"
DB_SNAP_RE='^supernote-[0-9]{8}T[0-9]{6}Z\.db\.zst$'
listing=$(find "$DEST_DIR/db" -mindepth 1 -maxdepth 1 -type f -print) || fail "could not list $DEST_DIR/db"
snaps=()
partials=()
while IFS= read -r path; do
  [ -n "$path" ] || continue
  name=${path##*/}
  if [[ $name =~ $DB_SNAP_RE ]]; then
    snaps+=("$name")
  elif [[ $name == .partial-supernote-* ]]; then
    partials+=("$name")
  fi
done < <(printf '%s\n' "$listing" | LC_ALL=C sort)

excess=$(( ${#snaps[@]} - KEEP ))
i=0
while [ "$i" -lt "$excess" ]; do
  rm -f "${DEST_DIR:?}/db/${snaps[$i]}" || fail "could not remove old DB snapshot ${snaps[$i]}"
  log "Removed old DB snapshot ${snaps[$i]}."
  i=$((i + 1))
done
for name in ${partials[@]+"${partials[@]}"}; do
  rm -f "${DEST_DIR:?}/db/$name" || fail "could not remove unfinished $name"
done

[ "$mirror_ok" = 1 ] || fail "mirror refresh failed (db/ and blobs/ were backed up)"

stage="done"
log "Published $files_count files + $blobs_count blobs + $db_archive_name ($db_bytes bytes) to $DEST_DIR."
