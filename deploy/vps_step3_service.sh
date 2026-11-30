#!/usr/bin/env bash
# Шаг 3: systemd-служба демо на 127.0.0.1:8001.
#
# Боевой ERP на 8000, PostgreSQL 16/main и nginx не затрагиваются.
# Запуск от root:
#   bash /opt/chitabrita-demo/app/deploy/vps_step3_service.sh

set -Eeuo pipefail

APP_DIR="/opt/chitabrita-demo/app"
VENV="/opt/chitabrita-demo/venv"
APP_ENV="/etc/chitabrita-demo/app.env"
UNIT="/etc/systemd/system/chitabrita-demo.service"

fail() {
    printf 'STEP3_FAILED: %s\n' "$1" >&2
    exit 1
}

[ "$(id -u)" -eq 0 ] || fail "запускать от root"
[ -x "$VENV/bin/python" ] || fail "нет venv $VENV"
[ -f "$APP_ENV" ] || fail "нет $APP_ENV"
id chitabrita-demo >/dev/null 2>&1 || fail "нет пользователя chitabrita-demo"

cat > "$UNIT" <<'EOF'
[Unit]
Description=ChitaBrita ERP demo (uvicorn on 127.0.0.1:8001)
After=network-online.target postgresql@16-demo.service
Wants=network-online.target postgresql@16-demo.service

[Service]
Type=simple
User=chitabrita-demo
Group=chitabrita-demo
WorkingDirectory=/opt/chitabrita-demo/app
EnvironmentFile=/etc/chitabrita-demo/app.env
Environment=PYTHONPATH=/opt/chitabrita-demo/app/src:/opt/chitabrita-demo/app
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/chitabrita-demo/venv/bin/python -m chitabrita_erp
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
KillSignal=SIGTERM

NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ReadWritePaths=/opt/chitabrita-demo/app/var
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native
UMask=0077

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now chitabrita-demo.service

for _ in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:8001/health/live >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

curl -fsS http://127.0.0.1:8001/health/live >/dev/null 2>&1 \
    || fail "health/live не отвечает на 127.0.0.1:8001"

systemctl --no-pager --full status chitabrita-demo.service | sed -n '1,8p'
curl -fsS http://127.0.0.1:8001/health/live
printf '\nSTEP3_OK\n'
