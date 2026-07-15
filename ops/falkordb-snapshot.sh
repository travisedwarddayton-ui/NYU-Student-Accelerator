#!/usr/bin/env bash
# falkordb-snapshot — guarded BGSAVE of nyu-student-accelerator-falkordb-1 + rotated backup.
#
# Auto-BGSAVE is disabled in docker-compose.override.yml because the fork's
# copy-on-write spike on a ~27 GB dataset OOMed the box mid-day (2026-07-12).
# This runs from falkordb-snapshot.timer at 05:00 when the box is idle, and
# refuses to fork unless there is real memory headroom.
set -euo pipefail

CONTAINER=nyu-student-accelerator-falkordb-1
VOLUME_DUMP=/var/lib/docker/volumes/nyu-student-accelerator_falkordb-data/_data/dump.rdb
BACKUP_DIR=/mnt/projects/backups/falkordb
KEEP=5
MIN_AVAIL_KB=$((15 * 1024 * 1024))   # 15 GiB headroom required to fork

# redis-cli in this image has no --timeout flag; a loading/blocked server just
# hangs the exec, so bound every call with coreutils timeout instead.
rcli() { timeout 15 docker exec "$CONTAINER" redis-cli "$@"; }

if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true; then
    echo "SKIP: $CONTAINER not running"
    exit 0
fi

if [ "$(rcli ping)" != "PONG" ]; then
    echo "SKIP: redis not answering (still loading?)"
    exit 0
fi

changes=$(rcli info persistence | tr -d '\r' | awk -F: '/^rdb_changes_since_last_save/{print $2}')
avail_kb=$(awk '/^MemAvailable/{print $2}' /proc/meminfo)

if [ "${changes:-0}" -gt 0 ]; then
    if [ "$avail_kb" -lt "$MIN_AVAIL_KB" ]; then
        echo "SKIP BGSAVE: only $((avail_kb / 1024)) MiB available (< 15 GiB guard); backing up existing dump"
    else
        before=$(rcli lastsave)
        rcli bgsave
        for _ in $(seq 1 360); do   # up to 30 min
            sleep 5
            [ "$(rcli lastsave)" != "$before" ] && break
        done
        if [ "$(rcli lastsave)" = "$before" ]; then
            echo "ERROR: BGSAVE did not complete within 30 min"
            exit 1
        fi
        echo "BGSAVE complete ($changes changes since last save)"
    fi
else
    echo "No changes since last save; backing up existing dump"
fi

if [ ! -f "$VOLUME_DUMP" ]; then
    echo "ERROR: $VOLUME_DUMP not found — is the falkordb-data volume mounted at /var/lib/falkordb/data?"
    exit 1
fi

mkdir -p "$BACKUP_DIR"
dest="$BACKUP_DIR/dump-$(date +%F).rdb"
tmp="$dest.partial"
cp "$VOLUME_DUMP" "$tmp"
mv "$tmp" "$dest"
echo "Backed up $(du -h "$dest" | cut -f1) to $dest"

# Prune: keep newest $KEEP daily snapshots (dump-YYYY-MM-DD.rdb only;
# hand-named dumps like dump-2026-07-10-corpus-final.rdb are never touched).
ls -1t "$BACKUP_DIR"/dump-????-??-??.rdb 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
    echo "Pruning $old"
    rm -f "$old"
done
