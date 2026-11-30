#!/usr/bin/env bash
# Шаг 4: nginx и HTTPS для demo.chitabrita.ru.
#
# Требует, чтобы DNS-запись demo уже указывала на сервер. Боевой
# erp.chitabrita.ru, сайты и их сертификаты не затрагиваются.
#
# Запуск от root:
#   bash /opt/chitabrita-demo/app/deploy/vps_step4_nginx.sh

set -Eeuo pipefail

DOMAIN="demo.chitabrita.ru"
APP_PORT="8001"
ACME_ROOT="/var/www/chitabrita-demo-acme"
AVAILABLE="/etc/nginx/sites-available/${DOMAIN}.conf"
ENABLED="/etc/nginx/sites-enabled/${DOMAIN}.conf"
CERT="/etc/letsencrypt/live/${DOMAIN}/fullchain.pem"

fail() {
    printf 'STEP4_FAILED: %s\n' "$1" >&2
    exit 1
}

[ "$(id -u)" -eq 0 ] || fail "запускать от root"
command -v nginx >/dev/null 2>&1 || fail "нет nginx"
[ -x /usr/local/sbin/certbot-system ] \
    || fail "нет штатного запускатора /usr/local/sbin/certbot-system"

if ! getent ahostsv4 "$DOMAIN" | grep -q .; then
    fail "DNS $DOMAIN ещё не разрешается; добавьте A-запись и подождите"
fi

install -d -o www-data -g www-data -m 755 "$ACME_ROOT"

cat > "$AVAILABLE" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${DOMAIN};

    location ^~ /.well-known/acme-challenge/ {
        root ${ACME_ROOT};
        default_type text/plain;
        try_files \$uri =404;
    }

    location / {
        return 503;
    }
}
EOF

ln -sfn "$AVAILABLE" "$ENABLED"

if ! nginx -t; then
    rm -f "$ENABLED"
    fail "nginx -t не прошёл; конфигурация демо отключена"
fi
systemctl reload nginx

/usr/local/sbin/certbot-system certonly --webroot -w "$ACME_ROOT" -d "$DOMAIN" \
    --non-interactive --agree-tos --keep-until-expiring

[ -f "$CERT" ] || fail "сертификат не выпущен"

cat > "$AVAILABLE" <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${DOMAIN};

    location ^~ /.well-known/acme-challenge/ {
        root ${ACME_ROOT};
        default_type text/plain;
        try_files \$uri =404;
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name ${DOMAIN};

    ssl_certificate ${CERT};
    ssl_certificate_key /etc/letsencrypt/live/${DOMAIN}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_timeout 1d;
    ssl_session_cache shared:ChitaBritaDemoTLS:10m;
    ssl_session_tickets off;

    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;

    location ^~ /.well-known/acme-challenge/ {
        root ${ACME_ROOT};
        default_type text/plain;
        try_files \$uri =404;
    }

    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
        client_max_body_size 1m;
    }
}
EOF

if ! nginx -t; then
    fail "nginx -t не прошёл после HTTPS-конфигурации"
fi
systemctl reload nginx

for _ in $(seq 1 30); do
    if curl -fsS "https://${DOMAIN}/health/live" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

curl -fsS "https://${DOMAIN}/health/live" >/dev/null 2>&1 \
    || fail "https://${DOMAIN}/health/live не отвечает"

curl -fsS "https://${DOMAIN}/health/live"
printf '\nSTEP4_OK\n'
