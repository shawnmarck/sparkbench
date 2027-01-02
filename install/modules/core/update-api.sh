#!/usr/bin/env bash
# Update check API, daily timer, and optional nightly auto-update.
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=../../common.sh
source "${INSTALL_DIR}/common.sh"
TARGET="${SPARK_ROOT}"
UNIT="/etc/systemd/system/spark-update-api.service"
TIMER_UNIT="/etc/systemd/system/spark-update.service"
TIMER="/etc/systemd/system/spark-update.timer"
SUDOERS="/etc/sudoers.d/spark-update"

# Git runs as the checkout's owner, so the services do too.
RUN_USER="$(stat -c %U "${TARGET}")"

chmod +x "${TARGET}/scripts/spark-update"
chmod +x "${TARGET}/scripts/spark-update.py"
chmod +x "${TARGET}/scripts/spark-update-api.py"
mkdir -p "${TARGET}/run"

# Files an earlier root-run version may have left behind
find "${TARGET}/run" -maxdepth 1 -name 'update*' -exec chown -hR "${RUN_USER}" {} +

# Only these restarts need root. Keep in step with RESTART_UNITS in spark-update.py.
if [[ "${RUN_USER}" != root ]]; then
  RULE="$(mktemp)"
  {
    echo "# Written by install/modules/core/update-api.sh"
    for unit in gpu-metrics shelf-api hf-api inference-api benchmaster-api client-activity inference-gateway update-api; do
      echo "${RUN_USER} ALL=(root) NOPASSWD: /usr/bin/systemctl restart spark-${unit}.service"
    done
    echo "${RUN_USER} ALL=(root) NOPASSWD: /usr/bin/systemctl reload nginx.service"
  } > "${RULE}"
  visudo -cqf "${RULE}"
  install -m 440 -o root -g root "${RULE}" "${SUDOERS}"
  rm -f "${RULE}"
fi

cat > "${UNIT}" <<EOF
[Unit]
Description=SparkBench update API
After=network.target

[Service]
Type=simple
User=${RUN_USER}
Environment=SPARK_ROOT=${TARGET}
ExecStart=${TARGET}/venv/bin/python ${TARGET}/scripts/spark-update-api.py --serve
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > "${TIMER_UNIT}" <<EOF
[Unit]
Description=SparkBench daily update check

[Service]
Type=oneshot
User=${RUN_USER}
Environment=SPARK_ROOT=${TARGET}
ExecStart=${TARGET}/scripts/spark-update nightly
EOF

cat > "${TIMER}" <<EOF
[Unit]
Description=Daily SparkBench update check (03:30)

[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

# Apply and settings need this token over HTTP. Kept on re-run.
TOKEN_FILE="/etc/spark/update-token"
install -d -m 755 /etc/spark
if [[ ! -s "${TOKEN_FILE}" ]]; then
  (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "${TOKEN_FILE}")
fi
chown "${RUN_USER}" "${TOKEN_FILE}"
chmod 600 "${TOKEN_FILE}"

systemctl daemon-reload
systemctl enable spark-update-api.service
systemctl restart spark-update-api.service
systemctl enable spark-update.timer
systemctl start spark-update.timer

maybe_write_nginx_portal_site

sleep 1
curl -fsS "http://127.0.0.1:8771/api/update/status" >/dev/null
if ! install_batch_active; then
  curl -fsS "http://127.0.0.1/api/update/status" >/dev/null
fi
echo "OK: update API at http://sparky/api/update/status"
echo "    Save the update token in Settings. Show it with: spark update token"
