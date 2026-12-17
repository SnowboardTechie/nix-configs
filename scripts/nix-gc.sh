#!/bin/sh
# Scheduled Nix garbage collection for Determinate Nix hosts on macOS.
#
# Prunes old nix-darwin system generations (keeping KEEP_GENERATIONS) and runs
# `nix store gc` so unreferenced store paths and old rollbacks do not grow
# without bound. Writes Prometheus textfile metrics when METRICS_DIR is set.
#
# Environment:
#   KEEP_GENERATIONS   positive integer; number of system generations to retain
#   SYSTEM_PROFILE     absolute path to the system profile (default /nix/var/nix/profiles/system)
#   METRICS_DIR        optional; absolute path for node_exporter's nix-gc.prom textfile
#   NIX_ENV_CMD        optional; path to nix-env (stand-in for tests)
#   NIX_CMD            optional; path to nix (stand-in for tests)
#   DF_CMD             optional; path to df (stand-in for tests)
#   NIX_STORE_MOUNT    optional; mountpoint passed to df -k (default /nix)
#   NOW                optional; epoch seconds (for deterministic tests)
set -u
umask 022

is_uint() {
  case ${1:-} in
    '' | *[!0-9]*) return 1 ;;
  esac
  return 0
}

KEEP_GENERATIONS=${KEEP_GENERATIONS:-}
SYSTEM_PROFILE=${SYSTEM_PROFILE:-/nix/var/nix/profiles/system}
METRICS_DIR=${METRICS_DIR:-}
NIX_ENV_CMD=${NIX_ENV_CMD:-/nix/var/nix/profiles/default/bin/nix-env}
NIX_CMD=${NIX_CMD:-/nix/var/nix/profiles/default/bin/nix}
DF_CMD=${DF_CMD:-/bin/df}
NIX_STORE_MOUNT=${NIX_STORE_MOUNT:-/nix}

if ! is_uint "$KEEP_GENERATIONS" || [ "$KEEP_GENERATIONS" -lt 1 ]; then
  echo "nix-gc: KEEP_GENERATIONS must be a positive integer, got '$KEEP_GENERATIONS'" >&2
  exit 2
fi

case $SYSTEM_PROFILE in
  /*) ;;
  *)
    echo "nix-gc: SYSTEM_PROFILE must be an absolute path, got '$SYSTEM_PROFILE'" >&2
    exit 2
    ;;
esac

if [ -n "$METRICS_DIR" ]; then
  case $METRICS_DIR in
    /*) ;;
    *)
      echo "nix-gc: METRICS_DIR must be an absolute path, got '$METRICS_DIR'" >&2
      exit 2
      ;;
  esac
fi

if [ -n "${NOW:-}" ]; then
  if ! is_uint "$NOW"; then
    echo "nix-gc: NOW must be epoch seconds, got '$NOW'" >&2
    exit 2
  fi
fi

now_epoch() {
  if [ -n "${NOW:-}" ]; then
    printf '%s\n' "$NOW"
  else
    /bin/date +%s
  fi
}

log() {
  ts=$(now_epoch)
  printf '%s nix-gc: %s\n' "$(/bin/date -u -r "$ts" +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

avail_bytes() {
  out=$("$DF_CMD" -k "$NIX_STORE_MOUNT" 2>/dev/null | /usr/bin/awk 'NR==2 && $4 ~ /^[0-9]+$/ { printf "%.0f\n", $4 * 1024 }')
  if is_uint "$out"; then
    printf '%s\n' "$out"
  else
    printf '0\n'
  fi
}

start_ts=$(now_epoch)
avail_before=$(avail_bytes)
rc=0

if [ ! -x "$NIX_ENV_CMD" ]; then
  log "ERROR: nix-env not executable at $NIX_ENV_CMD" >&2
  rc=1
elif [ -e "$SYSTEM_PROFILE" ] || [ -L "$SYSTEM_PROFILE" ]; then
  log "pruning $SYSTEM_PROFILE (keeping +$KEEP_GENERATIONS)"
  if ! "$NIX_ENV_CMD" --profile "$SYSTEM_PROFILE" --delete-generations "+$KEEP_GENERATIONS"; then
    log "ERROR: failed to prune generations in $SYSTEM_PROFILE" >&2
    rc=1
  fi
else
  log "WARN: system profile $SYSTEM_PROFILE not found; skipping generation prune"
fi

if [ ! -x "$NIX_CMD" ]; then
  log "ERROR: nix not executable at $NIX_CMD" >&2
  rc=1
else
  log "running nix store gc"
  if ! "$NIX_CMD" store gc; then
    log "ERROR: nix store gc failed" >&2
    rc=1
  fi
fi

end_ts=$(now_epoch)
duration=$((end_ts - start_ts))
if [ "$duration" -lt 0 ]; then
  duration=0
fi

avail_after=$(avail_bytes)
reclaimed=0
if [ "$avail_after" -gt "$avail_before" ]; then
  reclaimed=$((avail_after - avail_before))
fi

success=0
if [ "$rc" -eq 0 ]; then
  success=1
fi

log "finished status=$rc reclaimed_bytes=$reclaimed avail_bytes=$avail_after duration_seconds=$duration"

if [ -n "$METRICS_DIR" ]; then
  if /bin/mkdir -p "$METRICS_DIR"; then
    prom=$METRICS_DIR/nix-gc.prom
    prev_success=
    if [ -f "$prom" ]; then
      prev_success=$(/usr/bin/awk '$1 == "nix_gc_last_success_timestamp_seconds" { print $2; exit }' "$prom" 2>/dev/null)
      is_uint "$prev_success" || prev_success=
    fi
    last_success=$prev_success
    if [ "$success" -eq 1 ]; then
      last_success=$end_ts
    fi

    tmp="$prom.tmp.$$"
    if {
      echo "# HELP nix_gc_success Whether the last scheduled Nix GC run succeeded (1) or failed (0)."
      echo "# TYPE nix_gc_success gauge"
      echo "nix_gc_success $success"
      echo "# HELP nix_gc_last_run_timestamp_seconds Unix time when the last scheduled Nix GC run finished."
      echo "# TYPE nix_gc_last_run_timestamp_seconds gauge"
      echo "nix_gc_last_run_timestamp_seconds $end_ts"
      if [ -n "$last_success" ]; then
        echo "# HELP nix_gc_last_success_timestamp_seconds Unix time when the last scheduled Nix GC run succeeded."
        echo "# TYPE nix_gc_last_success_timestamp_seconds gauge"
        echo "nix_gc_last_success_timestamp_seconds $last_success"
      fi
      echo "# HELP nix_gc_duration_seconds Wall-clock duration of the last scheduled Nix GC run."
      echo "# TYPE nix_gc_duration_seconds gauge"
      echo "nix_gc_duration_seconds $duration"
      echo "# HELP nix_gc_reclaimed_bytes Net increase in available bytes on the Nix volume during the last GC run."
      echo "# TYPE nix_gc_reclaimed_bytes gauge"
      echo "nix_gc_reclaimed_bytes $reclaimed"
    } >"$tmp" && /bin/mv -f "$tmp" "$prom"; then
      :
    else
      /bin/rm -f "$tmp"
      log "ERROR: failed to write metrics to $prom" >&2
      rc=1
    fi
  else
    log "ERROR: failed to create metrics directory $METRICS_DIR" >&2
    rc=1
  fi
fi

exit "$rc"
