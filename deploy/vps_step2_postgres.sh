#!/usr/bin/env bash
# Шаг 2: отдельный кластер PostgreSQL для демо.
#
# Создаёт кластер 16/demo на 127.0.0.1:5433, базу chitabrita_demo, роли,
# применяет миграции и заполняет синтетические данные. Боевой кластер 16/main,
# ERP, nginx и сайты не затрагивает.
#
# Запуск от root:
#   bash /opt/chitabrita-demo/app/deploy/vps_step2_postgres.sh
#
# Скрипт идемпотентен: повторный запуск не пересоздаёт базу и не дублирует
# демо-данные. Секреты генерируются один раз и остаются в /etc/chitabrita-demo.

set -Eeuo pipefail

CLUSTER_VERSION="16"
CLUSTER_NAME="demo"
PORT="5433"
DB_NAME="chitabrita_demo"
APP_DIR="/opt/chitabrita-demo/app"
VENV="/opt/chitabrita-demo/venv"
ENV_DIR="/etc/chitabrita-demo"
SETUP_ENV="${ENV_DIR}/setup.env"
APP_ENV="${ENV_DIR}/app.env"

fail() {
    printf 'STEP2_FAILED: %s\n' "$1" >&2
    exit 1
}

[ "$(id -u)" -eq 0 ] || fail "запускать от root"
[ -d "$APP_DIR/.git" ] || fail "нет $APP_DIR"
[ -x "$VENV/bin/python" ] || fail "нет venv $VENV"
command -v pg_createcluster >/dev/null 2>&1 || fail "нет pg_createcluster"
command -v pg_conftool >/dev/null 2>&1 || fail "нет pg_conftool"
command -v openssl >/dev/null 2>&1 || fail "нет openssl"

install -d -m 750 -o root -g postgres "$ENV_DIR"

cluster_exists() {
    pg_lsclusters -h | awk -v v="$CLUSTER_VERSION" -v n="$CLUSTER_NAME" \
        '$1 == v && $2 == n { found = 1 } END { exit found ? 0 : 1 }'
}

if ! cluster_exists; then
    pg_createcluster "$CLUSTER_VERSION" "$CLUSTER_NAME" --port "$PORT" --start
fi

pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set listen_addresses "'127.0.0.1'"
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set port "$PORT"

# pg_conftool может записать адрес без кавычек; PostgreSQL такое не читает.
PG_CONF="/etc/postgresql/${CLUSTER_VERSION}/${CLUSTER_NAME}/postgresql.conf"
sed -i "s/^listen_addresses = .*/listen_addresses = '127.0.0.1'/" "$PG_CONF"
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set shared_buffers 64MB
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set max_connections 20
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set work_mem 2MB
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set maintenance_work_mem 32MB
pg_conftool "$CLUSTER_VERSION" "$CLUSTER_NAME" set effective_cache_size 256MB

pg_ctlcluster "$CLUSTER_VERSION" "$CLUSTER_NAME" restart \
    || pg_ctlcluster "$CLUSTER_VERSION" "$CLUSTER_NAME" start
systemctl enable "postgresql@${CLUSTER_VERSION}-${CLUSTER_NAME}.service" >/dev/null

for _ in $(seq 1 30); do
    if pg_isready -h 127.0.0.1 -p "$PORT" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
pg_isready -h 127.0.0.1 -p "$PORT" >/dev/null 2>&1 \
    || fail "кластер не отвечает на 127.0.0.1:$PORT"

if ! runuser -u postgres -- psql -p "$PORT" -tAc \
    "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME'" | grep -qx 1; then
    runuser -u postgres -- createdb -p "$PORT" "$DB_NAME"
fi

if [ ! -f "$SETUP_ENV" ]; then
    umask 077
    {
        printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)"
        for role in ERP_MIGRATOR APP_CORE APP_RECIPES APP_PRICING APP_INVENTORY \
                    APP_SALES APP_INTEGRATION APP_PRODUCTION APP_ACCESS APP_AUDIT APP_API; do
            printf 'ERP_ROLE_PASSWORD_%s=%s\n' "$role" "$(openssl rand -hex 24)"
        done
        printf "BACKUP_ADMIN_DATABASE_URL='postgresql+psycopg:///chitabrita_demo?host=/var/run/postgresql&port=%s'\n" "$PORT"
    } > "$SETUP_ENV"
fi

# Ранняя версия писала URL без кавычек: `&` обрывает строку при чтении.
if grep -q '^BACKUP_ADMIN_DATABASE_URL=postgresql' "$SETUP_ENV"; then
    grep -v '^BACKUP_ADMIN_DATABASE_URL=' "$SETUP_ENV" > "${SETUP_ENV}.new"
    printf "BACKUP_ADMIN_DATABASE_URL='postgresql+psycopg:///chitabrita_demo?host=/var/run/postgresql&port=%s'\n" "$PORT" \
        >> "${SETUP_ENV}.new"
    mv "${SETUP_ENV}.new" "$SETUP_ENV"
fi
chown root:postgres "$SETUP_ENV"
chmod 640 "$SETUP_ENV"

set -a
# shellcheck disable=SC1090
. "$SETUP_ENV"
set +a

if [ ! -f "$APP_ENV" ]; then
    umask 077
    {
        printf 'APP_ENV=production\n'
        printf 'DATABASE_URL_APP_ACCESS=postgresql+psycopg://app_access:%s@127.0.0.1:%s/%s\n' \
            "$ERP_ROLE_PASSWORD_APP_ACCESS" "$PORT" "$DB_NAME"
        printf 'DATABASE_URL_APP_AUDIT=postgresql+psycopg://app_audit:%s@127.0.0.1:%s/%s\n' \
            "$ERP_ROLE_PASSWORD_APP_AUDIT" "$PORT" "$DB_NAME"
        printf 'DATABASE_URL_APP_API=postgresql+psycopg://app_api:%s@127.0.0.1:%s/%s\n' \
            "$ERP_ROLE_PASSWORD_APP_API" "$PORT" "$DB_NAME"
        printf 'MIGRATION_DATABASE_URL=postgresql+psycopg://erp_migrator:%s@127.0.0.1:%s/%s\n' \
            "$ERP_ROLE_PASSWORD_ERP_MIGRATOR" "$PORT" "$DB_NAME"
        printf 'SESSION_SECRET=%s\n' "$(openssl rand -hex 32)"
        printf 'COOKIE_SECURE=true\n'
        printf 'HOST=127.0.0.1\n'
        printf 'PORT=8001\n'
    } > "$APP_ENV"
fi
chown root:postgres "$APP_ENV"
chmod 640 "$APP_ENV"

# Роли и права создаёт штатный провижининг под администратором postgres.
runuser -u postgres -- bash -c \
    "set -a; . '$SETUP_ENV'; set +a; cd '$APP_DIR'; '$VENV/bin/python' -m ops.scripts.provision_roles"

# Миграции — под erp_migrator; административное подключение — postgres peer.
# Поэтому процесс запускается от postgres, а не от root.
runuser -u postgres -- bash -c \
    "set -a; . '$SETUP_ENV'; . '$APP_ENV'; set +a; cd '$APP_DIR'; PYTHONDONTWRITEBYTECODE=1 '$VENV/bin/alembic' upgrade head"

# Демо-данные: администратор — postgres через peer, приложение — app_api.
runuser -u postgres -- bash -c \
    "set -a; . '$SETUP_ENV'; . '$APP_ENV'; set +a; cd '$APP_DIR'; PYTHONDONTWRITEBYTECODE=1 '$VENV/bin/python' -m demo.seed_demo"

printf 'STEP2_OK\n'
