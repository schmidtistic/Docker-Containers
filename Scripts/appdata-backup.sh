#!/bin/bash
# Nightly Unraid appdata backup.
#
# For each folder in appdata: stop the running containers that mount it, archive it
# (tar + zstd), then start them again, so databases are copied in a consistent state.
# Each container is down only while its own folder is archived.
#
# Installed on Unraid at /boot/config/scripts/appdata-backup.sh, run by
# /boot/config/plugins/dynamix/appdata-backup.cron (02:00 nightly).
# The gaming rig copies the archives to F:\NAS Backups at 05:00 (scheduled task
# "Pull Unraid Appdata Backups").
#
# Restore one app:  docker stop <ctr>; tar -I zstd -xpf <app>.tar.zst -C /mnt/user/appdata; docker start <ctr>

set -uo pipefail

SRC=/mnt/user/appdata
DEST="/mnt/user/ComputerSyncs/Unraid Appdata Backups"
KEEP_DAYS=7
STAMP=$(date +%Y-%m-%d)
OUT="$DEST/$STAMP"
LOG="$DEST/backup.log"

# Regenerable or redundant data, relative to $SRC.
EXCLUDES=(
  "plex/Library/Application Support/Plex Media Server/Media"
  "plex/Library/Application Support/Plex Media Server/Cache"
  "plex/Library/Application Support/Plex Media Server/Codecs"
  "plex/Library/Application Support/Plex Media Server/Logs"
  "plex/Library/Application Support/Plex Media Server/Crash Reports"
  "sabnzbd/Downloads"
  "sabnzbd/logs"
  "netdata/cache"
  "frigate/model_cache"
  "Home-Assistant-Container/backups"
  "Home-Assistant-Container/home-assistant.log*"
)

# Containers that others depend on start first.
DEP_PATTERN='db|redis|postgres|mariadb|mysql|mosquitto'

mkdir -p "$OUT"
exec >>"$LOG" 2>&1
echo "=== $(date '+%F %T') backup start -> $OUT"

STOPPED=()
restart_stopped() {
  [ ${#STOPPED[@]} -eq 0 ] && return
  for c in $(printf '%s\n' "${STOPPED[@]}" | grep -iE "$DEP_PATTERN"); do docker start "$c" >/dev/null; done
  for c in $(printf '%s\n' "${STOPPED[@]}" | grep -viE "$DEP_PATTERN"); do docker start "$c" >/dev/null; done
  echo "  started: ${STOPPED[*]}"
  STOPPED=()
}
trap restart_stopped EXIT

# Running containers whose mounts sit inside the given appdata folder.
containers_using() {
  local name=$1
  for id in $(docker ps -q); do
    if docker inspect "$id" --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' \
       | grep -qE "^/mnt/(user|cache)/appdata/${name}(/|$)"; then
      docker inspect "$id" --format '{{.Name}}' | sed 's|^/||'
    fi
  done
}

tar_excludes=()
for e in "${EXCLUDES[@]}"; do tar_excludes+=(--exclude="$e"); done

FAILED=()
for dir in "$SRC"/*/; do
  name=$(basename "$dir")
  [ "$name" = "@eaDir" ] && continue

  mapfile -t ctrs < <(containers_using "$name")
  if [ ${#ctrs[@]} -gt 0 ]; then
    docker stop -t 60 "${ctrs[@]}" >/dev/null
    STOPPED=("${ctrs[@]}")
    echo "  stopped: ${ctrs[*]}"
  fi

  start=$SECONDS
  if tar -C "$SRC" "${tar_excludes[@]}" -cpf - "$name" | zstd -q -T0 -3 -o "$OUT/$name.tar.zst.part"; then
    mv "$OUT/$name.tar.zst.part" "$OUT/$name.tar.zst"
    echo "  ok  $name $(du -h "$OUT/$name.tar.zst" | cut -f1) in $((SECONDS - start))s"
  else
    rm -f "$OUT/$name.tar.zst.part"
    FAILED+=("$name")
    echo "  FAIL $name"
  fi

  restart_stopped
done

# Also keep the flash drive config (Unraid settings, plugins, this script).
tar -C /boot -cpf - config 2>/dev/null | zstd -q -T0 -3 -o "$OUT/_unraid-flash-config.tar.zst"

find "$DEST" -mindepth 1 -maxdepth 1 -type d -name '20??-??-??' -mtime +$((KEEP_DAYS - 1)) -exec rm -rf {} +

total=$(du -sh "$OUT" | cut -f1)
if [ ${#FAILED[@]} -eq 0 ]; then
  echo "=== $(date '+%F %T') done, $total"
  logger -t appdata-backup "done, $total"
else
  echo "=== $(date '+%F %T') done with failures: ${FAILED[*]}"
  logger -t appdata-backup "failed: ${FAILED[*]}"
  /usr/local/emhttp/webGui/scripts/notify -i alert -s "Appdata backup failed" \
    -d "Failed folders: ${FAILED[*]}. See $LOG" >/dev/null 2>&1
  exit 1
fi
