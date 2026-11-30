# Изолированная среда разработки ERP (D-32).
# Сборка: из каталога ERP/ — docker compose -f ops/docker-compose.yml build dev
# Контекст сборки — ERP/, внутрь образа код не копируется: репозиторий монтируется.

# Клиентские утилиты PostgreSQL (pg_dump, pg_restore, psql) берутся из
# официального образа postgres:16-bookworm: это тот же Debian 12 (bookworm),
# что и у dev-образа, поэтому двоичные файлы совместимы по glibc. Тег `16`
# собран на Debian 13 (trixie) и для python:3.12-slim-bookworm не подходит.
# Сторонние пакеты не устанавливаются: копируются только исполняемые файлы и
# недостающие библиотеки.
FROM postgres:16-bookworm AS pgclient

FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates git procps less; \
    rm -rf /var/lib/apt/lists/*

# Node.js 22 из официального образа: отдельная установка NodeSource не нужна.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN set -eux; \
    ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm; \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx; \
    node --version; \
    npm --version

# Агент ставится из официального реестра npm при сборке образа.
RUN npm install -g @anthropic-ai/claude-code

# Зависимости приложения ставятся из lock-файла (uv.lock), версии не задаются вручную.
# В образ копируются только манифест и lock: сам репозиторий монтируется в /workspace,
# поэтому окружение создаётся вне проекта — в /opt/venv, а не в /workspace/.venv.
# --no-install-project: код проекта в образ не попадает, пакет берётся из /workspace/src
# через PYTHONPATH. Кэш uv при сборке не нужен.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_CACHE=1
COPY pyproject.toml uv.lock /opt/app/
RUN set -eux; \
    pip install --no-cache-dir uv; \
    uv sync --project /opt/app --frozen --no-install-project
ENV PATH="/opt/venv/bin:${PATH}"

# Клиент PostgreSQL из официального образа postgres:16-bookworm (стадия
# pgclient). В python:3.12-slim-bookworm нет libpq и OpenLDAP 2.5; остальные
# зависимости (OpenSSL, krb5, gnutls, zstd, lz4) уже есть. Копируются только
# недостающие библиотеки; версии в именах не фиксируются, чтобы обновление
# образа postgres:16-bookworm не ломало сборку.
COPY --from=pgclient /usr/lib/postgresql/16 /usr/lib/postgresql/16
COPY --from=pgclient /lib/x86_64-linux-gnu/libpq.so.5* /lib/x86_64-linux-gnu/
COPY --from=pgclient /lib/x86_64-linux-gnu/libldap-2.5.so.0* /lib/x86_64-linux-gnu/
COPY --from=pgclient /lib/x86_64-linux-gnu/liblber-2.5.so.0* /lib/x86_64-linux-gnu/
RUN ldconfig
ENV PATH="${PATH}:/usr/lib/postgresql/16/bin"

# Непривилегированный пользователь: процесс агента не работает от root.
ARG DEV_UID=1000
ARG DEV_GID=1000
RUN set -eux; \
    groupadd --gid "${DEV_GID}" dev; \
    useradd --uid "${DEV_UID}" --gid "${DEV_GID}" --create-home --shell /bin/bash dev

# Каталог монтируется с хоста и принадлежит другому пользователю: без этой
# строки git в контейнере отказывается работать (`dubious ownership`).
# Настройка системная и только для контейнера; конфиг хоста не затрагивается.
RUN git config --system --add safe.directory /workspace

WORKDIR /workspace
USER dev

CMD ["sleep", "infinity"]
