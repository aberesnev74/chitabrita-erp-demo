"""Окружение Alembic: миграции выполняются под миграционным подключением.

По умолчанию движок создаётся через `create_migration_engine` из настроек.
Тесты могут передать готовый движок или соединение в `config.attributes`,
чтобы не открывать второе подключение.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import Connection, Engine

from chitabrita_erp.config import load_migration_settings
from chitabrita_erp.db import create_migration_engine

config = context.config

# Моделей пока нет: таблицы появляются в отдельных ревизиях.
target_metadata = None

# Версия Alembic хранится в public и не попадает в схемы доменов.
VERSION_TABLE_SCHEMA = "public"


def _run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=VERSION_TABLE_SCHEMA,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    """Сформировать SQL без подключения к базе."""
    url = config.get_main_option("sqlalchemy.url")
    if not url:
        engine = create_migration_engine(load_migration_settings())
        try:
            url = engine.url.render_as_string(hide_password=True)
        finally:
            engine.dispose()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=VERSION_TABLE_SCHEMA,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Выполнить миграции под миграционным подключением."""
    connection = config.attributes.get("connection")

    if isinstance(connection, Engine):
        with connection.connect() as active_connection:
            _run_migrations(active_connection)
        return
    if connection is not None:
        _run_migrations(connection)
        return

    engine = create_migration_engine(load_migration_settings())
    try:
        with engine.connect() as active_connection:
            _run_migrations(active_connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
