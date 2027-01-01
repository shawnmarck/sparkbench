#!/usr/bin/env bash
# Point Docker at the polyNAS pull-through registry mirror (192.168.0.91:5000).
#
# registry-mirrors is SIGHUP-reloadable, so this applies live via
# `systemctl reload docker` — running containers (inference engine, spark-bot)
# are never restarted. Idempotent; merges if a daemon.json already exists.
set -euo pipefail

MIRROR="http://192.168.0.91:5000"
F=/etc/docker/daemon.json

install -d -m 0755 /etc/docker

if [[ -f "$F" ]]; then
  cp "$F" "${F}.bak.$(date +%s)"
  python3 - "$F" "$MIRROR" <<'PY2'
import json, sys
path, mirror = sys.argv[1], sys.argv[2]
with open(path) as fh:
    cfg = json.load(fh)
mirrors = cfg.setdefault("registry-mirrors", [])
if mirror not in mirrors:
    mirrors.append(mirror)
with open(path + ".tmp", "w") as fh:
    json.dump(cfg, fh, indent=2)
PY2
  mv "${F}.tmp" "$F"
else
  printf '{\n  "registry-mirrors": ["%s"]\n}\n' "$MIRROR" > "$F"
fi

chmod 0644 "$F"
echo "--- daemon.json ---"
cat "$F"

systemctl reload docker
sleep 2
echo "--- verification (docker info) ---"
if docker info 2>/dev/null | grep -A2 "Registry Mirrors"; then
  echo "OK: mirror is live"
else
  echo "FAILED: registry-mirrors did not apply" >&2
  exit 1
fi
