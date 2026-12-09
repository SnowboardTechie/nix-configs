#!/usr/bin/env bash
# Delete Superwhisper meeting audio older than a set number of days.
#
# Superwhisper keeps each recording in <app folder>/superwhisper/recordings/<epoch>/
# as meta.json (summary, notes, transcript) plus output.ogg (the audio) and
# waveform.json. Its own "Keep recordings for" setting deletes the whole folder,
# notes and transcript included, so this removes only the audio of meetings
# (meta.json "kind" == "meeting") and leaves every meta.json in place.
# Superwhisper shows such a meeting with its transcript and no player.
#
# Usage: superwhisper-audio-prune.sh RECORDINGS_DIR MAX_AGE_DAYS [--dry-run]
set -euo pipefail

recordings="${1:?recordings directory}"
days="${2:?maximum age in days}"
dry_run="${3:-}"

[[ "$days" =~ ^[0-9]+$ ]] || { echo "maximum age must be whole days: $days" >&2; exit 2; }
if [[ ! -d "$recordings" ]]; then
  echo "no recordings directory at $recordings; nothing to do"
  exit 0
fi

cutoff=$(( $(date +%s) - days * 86400 ))
removed=0
kept=0
for dir in "$recordings"/*/; do
  dir="${dir%/}"
  name="${dir##*/}"
  # Folders are named by the recording's start time in epoch seconds.
  [[ "$name" =~ ^[0-9]+$ ]] || continue
  [[ -f "$dir/meta.json" ]] || continue
  [[ -e "$dir/output.ogg" || -e "$dir/waveform.json" ]] || continue
  if (( name >= cutoff )); then
    kept=$((kept + 1))
    continue
  fi
  jq -e '.kind == "meeting"' "$dir/meta.json" >/dev/null 2>&1 || continue
  if [[ "$dry_run" == "--dry-run" ]]; then
    echo "would remove audio of $name"
  else
    rm -f "$dir/output.ogg" "$dir/waveform.json"
    echo "removed audio of $name"
  fi
  removed=$((removed + 1))
done
echo "meetings with audio removed: $removed; within ${days} days, kept: $kept"
