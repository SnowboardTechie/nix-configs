#!/usr/bin/env bash
# Nightly backup of macOS Supernote Partner's synced Supernote folder to the NAS
# (services.supernote-nas-backup).
#
# Resolves SOURCE_DIR (explicit override) or auto-discovers
# `<PARTNER_ROOT>/*/Supernote`, packs it into one zstd-compressed tar
# (`supernote.tar.zst`) on local disk, verifies `zstd -t` and `tar -tf`, checks
# SHA-256 readback from a `.partial-<stamp>` directory on the NAS, atomically
# renames to `<stamp>`, and prunes stamp-named directories past KEEP.
#
# Refuses to write unless MOUNT_POINT is a live SMB mount (mount table plus
# device-id check). Every share step runs under timeout. Writes Prometheus
# textfile metrics to METRICS_DIR/supernote-nas-backup.prom.
set -euo pipefail
umask 077

PARTNER_ROOT=${PARTNER_ROOT:-"$HOME/Library/Containers/com.ratta.supernote/Data/Library/Application Support/com.ratta.supernote"}
SOURCE_DIR=${SOURCE_DIR:-}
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
WORK="$STAGING_DIR/work-$STAMP"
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
json_escape() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n'; }

previous_success() {
  [ -f "$METRICS_FILE" ] || return 0
  sed -n 's/^supernote_nas_backup_last_success_timestamp_seconds \([0-9][0-9]*\)$/\1/p' "$METRICS_FILE" | head -n 1
}

write_metrics() {
  local success="$1" now last_success
  now=$(date +%s)
  last_success=$(previous_success)
  [ "$success" = 1 ] && last_success=$now
  mkdir -p "$METRICS_DIR"
  chmod 755 "$METRICS_DIR"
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
  } > "$METRICS_DIR/.supernote-nas-backup.prom.$$"
  chmod 644 "$METRICS_DIR/.supernote-nas-backup.prom.$$"
  mv -f "$METRICS_DIR/.supernote-nas-backup.prom.$$" "$METRICS_FILE"
}

on_exit() {
  local code=$?
  trap - EXIT
  [ "$work_made" -eq 1 ] && rm -rf "$WORK"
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
mkdir -p "$STAGING_DIR"
chmod 700 "$STAGING_DIR"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  holder=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
    log "Another backup (pid $holder) is running; skipping."
    exit 0
  fi
  rm -f "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || fail "could not recover a stale lock at $LOCK_DIR"
  mkdir "$LOCK_DIR" || fail "could not take the lock at $LOCK_DIR"
  log "Recovered a stale lock."
fi
echo $$ > "$LOCK_DIR/pid"
locked=1
for stale in "$STAGING_DIR"/work-*; do
  [ -d "$stale" ] && [ ! -L "$stale" ] || continue
  rm -rf "$stale" || fail "could not remove the stale working directory $stale"
  log "Removed a stale working directory ${stale##*/}."
done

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

if [ -n "$SOURCE_DIR" ]; then
  [ -d "$SOURCE_DIR" ] && [ ! -L "$SOURCE_DIR" ] || fail "SOURCE_DIR is not a real directory: $SOURCE_DIR"
else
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
  SOURCE_DIR=$latest_path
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
mkdir -p "$WORK"
work_made=1
stage="creating compressed archive"
tar -C "$SOURCE_DIR" -cf "$WORK/members.tar" --exclude '.DS_Store' --exclude '*.tmp' . \
  || fail "archiving $SOURCE_DIR failed"
tar -tf "$WORK/members.tar" | grep -v '/$' | LC_ALL=C sort > "$WORK/members" \
  || fail "listing archive members failed"
files=$(wc -l < "$WORK/members" | tr -d ' ')
"$ZSTD" -q -T0 --rm "$WORK/members.tar" -o "$WORK/$ARCHIVE" || fail "zstd compression failed"

stage="verifying archive"
"$ZSTD" -t -q "$WORK/$ARCHIVE" || fail "zstd integrity check failed"
"$ZSTD" -d -q -c "$WORK/$ARCHIVE" | tar -tf - | grep -v '/$' | LC_ALL=C sort > "$WORK/listed" \
  || fail "reading back $ARCHIVE failed"
cmp -s "$WORK/members" "$WORK/listed" \
  || fail "verified member list differs from source ($files files expected)"

sha=$(shasum -a 256 "$WORK/$ARCHIVE" | awk '{print $1}')
archive_bytes=$(stat -f %z "$WORK/$ARCHIVE")
cat > "$WORK/MANIFEST.json" <<EOF
{"stamp": "$STAMP", "host": "$(json_escape "$(hostname -s)")", "source": "$(json_escape "$SOURCE_DIR")", "archive": "$ARCHIVE", "sha256": "$sha", "bytes": $archive_bytes, "files": $files, "format": "tar, zstd"}
EOF

# --- publish ---------------------------------------------------------------
stage="writing to the NAS"
nearest_existing="$MOUNT_POINT"
cur="$MOUNT_POINT"
rel_dest=${DEST_DIR#"$MOUNT_POINT"/}
IFS='/' read -r -a dest_parts <<<"$rel_dest"
for seg in "${dest_parts[@]}"; do
  cur="$cur/$seg"
  [ ! -L "$cur" ] || fail "$cur must not be a symlink"
  if [ -e "$cur" ]; then
    nearest_existing="$cur"
  fi
done
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  [ "$(run stat -L -f %d "$nearest_existing" 2>/dev/null)" = "$mp_dev" ] || fail "$nearest_existing is not on the mounted share"
fi
run mkdir -p "$DEST_DIR" || fail "could not create $DEST_DIR"
[ ! -L "$DEST_DIR" ] || fail "$DEST_DIR must not be a symlink"
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  [ "$(run stat -L -f %d "$DEST_DIR" 2>/dev/null)" = "$mp_dev" ] || fail "$DEST_DIR is not on the mounted share"
fi
run mkdir "$PARTIAL" || fail "could not create $PARTIAL"
partial_made=1
run cp "$WORK/$ARCHIVE" "$WORK/MANIFEST.json" "$PARTIAL/" || fail "copying to $PARTIAL failed"
stage="reading the NAS copy back"
for f in "$ARCHIVE" MANIFEST.json; do
  want=$(shasum -a 256 "$WORK/$f" | awk '{print $1}')
  got=$(run shasum -a 256 "$PARTIAL/$f" | awk '{print $1}') || fail "could not read back $f"
  [ "$want" = "$got" ] || fail "checksum mismatch on the NAS copy of $f"
done
stage="publishing"
run mv "$PARTIAL" "$FINAL" || fail "could not rename $PARTIAL to $FINAL"
published=1
log "Published $FINAL ($files files, $archive_bytes bytes from $SOURCE_DIR)."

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
