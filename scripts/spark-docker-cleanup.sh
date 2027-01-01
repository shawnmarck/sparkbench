#!/usr/bin/env bash
# Monthly Docker housekeeping — protects the 4TB SSD from layer pile-up.
# Safe by design: never removes tagged images (engine pins), running
# containers, or recent build cache. Pulls are cheap now that Docker pulls
# through the polyNAS mirror (see install/docker-mirror-setup.sh).
set -u
LOG=/opt/spark/logs/docker-cleanup.log
exec >>"$LOG" 2>&1

echo "=== docker cleanup $(date -u +%FT%TZ) ==="
df -h / | tail -1
docker system df

docker image prune -f                          # dangling (untagged) layers only
docker builder prune -f --filter "until=720h"  # build cache older than 30 days
# NOTE: no `docker container prune` — its until-filter matches CREATED time,
# which would delete long-lived stopped services (learned the hard way 2026-10-20).

echo "--- after ---"
docker system df
df -h / | tail -1

# Disk guard: loud warning if root fs crosses 70%
USAGE=$(df --output=pcent / | tail -1 | tr -dc '0-9')
if [ "${USAGE:-0}" -ge 70 ]; then
  echo "WARNING: root fs at ${USAGE}% — review 'docker system df' and old engine images"
fi
echo
