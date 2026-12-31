#!/bin/bash
# Nightly encrypted backup of the bot service's state to the NAS
# (services.pi-bots-backup).
#
# What it takes: the service's state directory (each bot's Matrix key store,
# bridge journal, sync position and Pi session; SQLite databases through
# SQLite's online backup, each quick_check'd) and its secrets directory
# (recovery keys, access tokens, the owner file and the application-service
# registration). Not taken: sockets, lock files, SQLite -wal/-shm/-journal
# files (the online backup already holds their contents) and the metrics
# directory. Bot directories are in Git and are not taken.
#
# Everything goes into one tar, compressed with zstd and encrypted with age to
# AGE_RECIPIENTS (public keys only) on local disk, so nothing readable leaves
# the Studio. The age identity that decrypts it never goes to the NAS.
#
# Safety rules, as in hermes-nas-backup.sh:
# - The destination must sit under MOUNT_POINT, and MOUNT_POINT must be a live
#   SMB mount (mount table plus a device-id check), so an unmounted share never
#   turns into a "backup" on the local disk.
# - The NAS only receives a finished archive, written to .partial-<stamp>,
#   read back and checksummed, then renamed to <stamp>.
# - Retention deletes only directories named exactly like a stamp, and only
#   after a new backup is published.
# - Every step on the share runs under a timeout: a stuck share fails the run
#   instead of hanging it.
# - With AGE_IDENTITY set, the archive is decrypted locally and listed before
#   it is published, so a backup that cannot be opened is a failed run.
#
# Each run writes METRICS_DIR/pi-bots-backup.prom for node_exporter: success
# of the last run, when it ran, when a backup last succeeded and its size.
# Prometheus alerts on a failed or overdue backup.
#
# Configuration comes from the environment (the Nix module sets all of it).
set -euo pipefail
set -C
umask 077

STATE_DIR=${STATE_DIR:?STATE_DIR is required}
SECRETS_DIR=${SECRETS_DIR:?SECRETS_DIR is required}
MOUNT_POINT=${MOUNT_POINT:?MOUNT_POINT is required}
DEST_DIR=${DEST_DIR:?DEST_DIR is required}
STAGING_DIR=${STAGING_DIR:?STAGING_DIR is required}
METRICS_DIR=${METRICS_DIR:?METRICS_DIR is required}
AGE_RECIPIENTS=${AGE_RECIPIENTS:?AGE_RECIPIENTS is required}
AGE_IDENTITY=${AGE_IDENTITY:-}
KEEP=${KEEP-14}
TIMEOUT=${TIMEOUT:-300}
SQLITE=${SQLITE:-/usr/bin/sqlite3}
ZSTD=${ZSTD:-zstd}
AGE=${AGE:-age}
TIMEOUT_CMD=${TIMEOUT_CMD:-timeout}
MOUNT_CMD=${MOUNT_CMD:-/sbin/mount}
MOUNT_DEVICE_CHECK=${MOUNT_DEVICE_CHECK:-1}

STAMP=${STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}
STAMP_RE='^[0-9]{8}T[0-9]{6}Z$'
ARCHIVE=pi-bots-state.tar.zst.age
METRICS_FILE="$METRICS_DIR/pi-bots-backup.prom"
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

# Validate every path segment under HOME (or macOS /var, /tmp when outside HOME)
# is not a symlink; create missing directory segments when mode is non-empty.
walk_local_dir() {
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
  else
    case "$target" in
      /var/*) cur="/var"; rel=${target#/var/} ;;
      /tmp/*) cur="/tmp"; rel=${target#/tmp/} ;;
    esac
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
      if [ -z "$mode" ]; then
        log "ERROR: directory not found at $target" >&2
        return 1
      elif [ -z "$rest" ]; then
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

ensure_local_dir() { walk_local_dir "$1" "$2"; }
require_local_dir() { walk_local_dir "$1" ""; }
require_local_file() {
  local target="$1"
  require_local_dir "$(dirname "$target")" || return 1
  if [ -L "$target" ] || [ ! -f "$target" ]; then
    log "ERROR: $target must be a regular non-symlink file" >&2
    return 1
  fi
}

# in_local_dir DIR CMD...: enter DIR, verify the resolved physical directory
# still matches DIR (not swapped for a symlink after preflight), then run CMD
# from inside that open directory so a later rename cannot redirect it.
in_local_dir() (
  local dir="$1" real
  shift
  cd "$dir" || exit 1
  real=$(pwd -P)
  if [ "$real" != "$dir" ] && [ "$real" != "/private$dir" ]; then
    log "ERROR: $dir moved or became a symlink" >&2
    exit 1
  fi
  "$@"
)

_write_rel() { cat > "./$1"; }
write_work_file() { in_local_dir "$WORK" _write_rel "$1"; }

_find_sqlite_dbs() {
  local f
  while IFS= read -r -d '' f; do
    case "$f" in ./lock | */lock | *.lock) continue ;; esac
    if [ ! -L "$f" ] && [ "$(head -c 15 "$f" 2>/dev/null)" = "SQLite format 3" ]; then
      printf '%s\0' "${f#./}"
    fi
  done < <(find . -type f ! -name '*-wal' ! -name '*-shm' ! -name '*-journal' -print0)
}

# The last successful backup's time survives failed runs: read it back from
# the previous metrics file.
previous_success() {
  [ -f "$METRICS_FILE" ] && [ ! -L "$METRICS_FILE" ] || return 0
  sed -n 's/^pi_bots_backup_last_success_timestamp_seconds \([0-9][0-9]*\)$/\1/p' "$METRICS_FILE" | head -n 1
}

write_metrics() {
  local success="$1" now last_success tmp_prom
  now=$(date +%s)
  last_success=$(previous_success)
  [ "$success" = 1 ] && last_success=$now
  ensure_local_dir "$METRICS_DIR" 755 || return 1
  tmp_prom="$METRICS_DIR/.pi-bots-backup.prom.$$.$RANDOM"
  if ! (
    umask 022
    {
      echo "# HELP pi_bots_backup_success Whether the last bot service backup run published an archive to the NAS."
      echo "# TYPE pi_bots_backup_success gauge"
      echo "pi_bots_backup_success $success"
      echo "# HELP pi_bots_backup_last_run_timestamp_seconds When the bot service backup last finished, successful or not."
      echo "# TYPE pi_bots_backup_last_run_timestamp_seconds gauge"
      echo "pi_bots_backup_last_run_timestamp_seconds $now"
      if [ -n "$last_success" ]; then
        echo "# HELP pi_bots_backup_last_success_timestamp_seconds When a bot service backup was last published to the NAS."
        echo "# TYPE pi_bots_backup_last_success_timestamp_seconds gauge"
        echo "pi_bots_backup_last_success_timestamp_seconds $last_success"
      fi
      if [ "$success" = 1 ]; then
        echo "# HELP pi_bots_backup_archive_bytes Size of the last published archive."
        echo "# TYPE pi_bots_backup_archive_bytes gauge"
        echo "pi_bots_backup_archive_bytes $archive_bytes"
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
# A run killed outright (power loss, SIGKILL) leaves its working directory,
# which can hold a plaintext copy of the secrets; remove any before going on.
for stale in "$STAGING_DIR"/work-*; do
  if [ -L "$stale" ]; then
    rm -f "$stale" || fail "could not remove symlinked stale working entry $stale"
    log "Removed symlinked stale working entry ${stale##*/}."
  elif [ -d "$stale" ]; then
    rm -rf "$stale" || fail "could not remove the stale working directory $stale"
    log "Removed a stale working directory ${stale##*/}."
  fi
done

log "=== bot service backup $STAMP ==="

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
recipients=()
for r in $AGE_RECIPIENTS; do
  [[ $r =~ ^age1[0-9a-z]{58}$ ]] || fail "AGE_RECIPIENTS must hold age public keys (age1...), got '$r'"
  recipients+=(-r "$r")
done
[ ${#recipients[@]} -gt 0 ] || fail "AGE_RECIPIENTS is empty"
require_local_dir "$STATE_DIR" || fail "unsafe or missing state directory at $STATE_DIR"
require_local_dir "$SECRETS_DIR" || fail "unsafe or missing secrets directory at $SECRETS_DIR"
if [ -n "$AGE_IDENTITY" ]; then
  require_local_file "$AGE_IDENTITY" || fail "unsafe or missing age identity at $AGE_IDENTITY"
fi

stage="checking the share is mounted"
mount_table=$("$MOUNT_CMD") || fail "could not read the mount table"
grep -qF " on $MOUNT_POINT (smbfs," <<<"$mount_table" \
  || fail "$MOUNT_POINT is not mounted (no smbfs entry in the mount table)"
if share_test -L "$MOUNT_POINT"; then
  fail "$MOUNT_POINT must not be a symlink"
fi
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  mp_dev=$(run stat -f %d "$MOUNT_POINT" 2>/dev/null) || fail "cannot stat $MOUNT_POINT"
  parent_dev=$(stat -f %d "$(dirname "$MOUNT_POINT")")
  [ "$mp_dev" != "$parent_dev" ] || fail "$MOUNT_POINT is on the same device as its parent, so it is not a live mount"
fi

WORK=$(mktemp -d "$STAGING_DIR/work-${STAMP}.XXXXXX") || fail "could not create working directory under $STAGING_DIR"
[ -d "$WORK" ] && [ ! -L "$WORK" ] || fail "working directory is not a real directory: $WORK"
work_made=1
in_local_dir "$WORK" mkdir -p ./tree/state ./tree/secrets || fail "could not initialize working directory $WORK"

# --- state: plain files, then SQLite databases through the online backup ---
stage="copying the state directory"
excludes=(--exclude '*.sock' --exclude 'lock' --exclude '*.lock' --exclude '*-journal'
  --exclude '*-wal' --exclude '*-shm' --exclude '.DS_Store' --exclude './metrics')
databases=()
in_local_dir "$STATE_DIR" _find_sqlite_dbs | write_work_file dbs \
  || fail "scanning the state directory failed"
while IFS= read -r -d '' rel; do
  databases+=("$rel")
done < <(in_local_dir "$WORK" cat ./dbs)
in_local_dir "$WORK" rm -f ./dbs
db_excludes=()
for rel in ${databases[@]+"${databases[@]}"}; do db_excludes+=(--exclude "./$rel"); done
in_local_dir "$STATE_DIR" tar -cf - "${excludes[@]}" ${db_excludes[@]+"${db_excludes[@]}"} . \
  | in_local_dir "$WORK/tree/state" tar -xf - \
  || fail "copying the state directory failed"

stage="copying the SQLite databases"
for rel in ${databases[@]+"${databases[@]}"}; do
  db_parent=$(dirname "$rel")
  if [ "$db_parent" = "." ]; then
    require_local_dir "$WORK/tree/state" || fail "unsafe working state directory $WORK/tree/state"
  else
    ensure_local_dir "$WORK/tree/state/$db_parent" 700 || fail "unsafe working directory $WORK/tree/state/$db_parent"
  fi
  [ ! -L "$WORK/tree/state/$rel" ] && [ ! -e "$WORK/tree/state/$rel" ] \
    || fail "working database path already exists or is a symlink: $WORK/tree/state/$rel"
  # -init /dev/null disables user-writable ~/.sqliterc; -nofollow and
  # in_local_dir stop a mid-run symlink swap on STATE_DIR or the DB file.
  in_local_dir "$STATE_DIR" "$SQLITE" -init /dev/null -nofollow "./$rel" \
    ".timeout 60000" ".backup '$WORK/tree/state/$rel'" \
    || fail "SQLite online backup of $rel failed"
  # The copy can keep the source's WAL mode, and Apple's SQLite can leave
  # -wal and -shm files beside it; switch it to rollback mode so the one file
  # holds everything and opens on its own.
  in_local_dir "$WORK/tree/state" "$SQLITE" -init /dev/null -nofollow "./$rel" \
    "PRAGMA journal_mode=DELETE;" >/dev/null \
    || fail "could not take the copy of $rel out of WAL mode"
  check=$(in_local_dir "$WORK/tree/state" "$SQLITE" -init /dev/null -nofollow "./$rel" \
    "PRAGMA quick_check;" 2>&1 || true)
  [ "$check" = "ok" ] || fail "quick_check on the copy of $rel returned: $(printf '%s' "$check" | head -n 3)"
  in_local_dir "$WORK/tree/state" test ! -s "./$rel-wal" || fail "the copy of $rel still has a WAL file"
  in_local_dir "$WORK/tree/state" rm -f "./$rel-wal" "./$rel-shm"
done

stage="copying the secrets directory"
in_local_dir "$SECRETS_DIR" tar -cf - --exclude '.DS_Store' . \
  | in_local_dir "$WORK/tree/secrets" tar -xf - \
  || fail "copying the secrets directory failed"
# Listed by tar, as the check below lists the decrypted archive, so both
# sides escape names (non-ASCII ones in the C locale) the same way.
in_local_dir "$WORK/tree" tar -cf - state secrets | tar -tf - | grep -v '/$' | LC_ALL=C sort \
  | write_work_file members \
  || fail "listing the archive's members failed"
files=$(in_local_dir "$WORK" wc -l ./members | awk '{print $1}')

# --- archive and encrypt on local disk -------------------------------------
stage="encrypting the archive"
in_local_dir "$WORK/tree" tar -cf - state secrets | "$ZSTD" -q -T0 -c | "$AGE" -e "${recipients[@]}" \
  | write_work_file "$ARCHIVE" \
  || fail "building the encrypted archive failed"
in_local_dir "$WORK" rm -rf ./tree
if [ -n "$AGE_IDENTITY" ]; then
  stage="checking the archive opens"
  require_local_file "$AGE_IDENTITY" || fail "unsafe or missing age identity at $AGE_IDENTITY"
  in_local_dir "$WORK" test ! -L "./$ARCHIVE" || fail "working archive must not be a symlink"
  in_local_dir "$WORK" "$AGE" -d -i "$AGE_IDENTITY" "./$ARCHIVE" | "$ZSTD" -q -d -c | tar -tf - | grep -v '/$' \
    | LC_ALL=C sort | write_work_file listed || true
  in_local_dir "$WORK" cmp -s ./members ./listed \
    || fail "the archive does not open to the $files files put in (got $(in_local_dir "$WORK" wc -l ./listed 2>/dev/null | awk '{print $1}'))"
fi
in_local_dir "$WORK" test ! -L "./$ARCHIVE" || fail "working archive must not be a symlink"
sha=$(in_local_dir "$WORK" shasum -a 256 "./$ARCHIVE" | awk '{print $1}')
archive_bytes=$(in_local_dir "$WORK" stat -f %z "./$ARCHIVE")
write_work_file MANIFEST.json <<EOF
{"stamp": "$STAMP", "archive": "$ARCHIVE", "sha256": "$sha", "bytes": $archive_bytes, "files": $files, "databases": ${#databases[@]}, "encryption": "age", "format": "tar of state/ and secrets/, zstd, age"}
EOF

# --- publish ---------------------------------------------------------------
stage="writing to the NAS"
if share_test -L "$MOUNT_POINT"; then
  fail "$MOUNT_POINT must not be a symlink"
fi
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
  [ "$(run stat -L -f %d "$nearest_existing" 2>/dev/null)" = "$mp_dev" ] \
    || fail "$nearest_existing is not on the mounted share"
fi
run mkdir -p "$DEST_DIR" || fail "could not create $DEST_DIR"
if share_test -L "$DEST_DIR"; then
  fail "$DEST_DIR must not be a symlink"
fi
if [ "$MOUNT_DEVICE_CHECK" = 1 ]; then
  [ "$(run stat -L -f %d "$DEST_DIR" 2>/dev/null)" = "$mp_dev" ] \
    || fail "$DEST_DIR is not on the mounted share"
fi
run mkdir "$PARTIAL" || fail "could not create $PARTIAL"
partial_made=1
in_local_dir "$WORK" run cp -P "./$ARCHIVE" "./MANIFEST.json" "$PARTIAL/" || fail "copying to $PARTIAL failed"
stage="reading the NAS copy back"
for f in "$ARCHIVE" MANIFEST.json; do
  if share_test -L "$PARTIAL/$f"; then
    fail "NAS copy $PARTIAL/$f must not be a symlink"
  fi
  if ! share_test -f "$PARTIAL/$f"; then
    fail "NAS copy $PARTIAL/$f is not a regular file"
  fi
  want=$(in_local_dir "$WORK" shasum -a 256 "./$f" | awk '{print $1}')
  got=$(run shasum -a 256 "$PARTIAL/$f" | awk '{print $1}') || fail "could not read back $f"
  [ "$want" = "$got" ] || fail "checksum mismatch on the NAS copy of $f"
done
stage="publishing"
if share_test -L "$FINAL" || share_test -e "$FINAL"; then
  fail "destination snapshot already exists or is a symlink: $FINAL"
fi
run mv -h "$PARTIAL" "$FINAL" || fail "could not rename $PARTIAL to $FINAL"
published=1
log "Published $FINAL ($files files, ${#databases[@]} databases, $archive_bytes bytes)."

# --- retention (only after a successful publish) ---------------------------
stage="pruning old backups"
# One timed listing of the share: directories (not links) named like a stamp,
# oldest first, and unfinished .partial-<stamp> directories.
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
