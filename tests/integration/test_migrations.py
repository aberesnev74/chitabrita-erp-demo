"""Миграции Alembic: цикл upgrade → downgrade base → upgrade и границы схем."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text

from chitabrita_erp.config import MigrationSettings
from chitabrita_erp.db import create_migration_engine

SCHEMAS: tuple[str, ...] = (
    "core",
    "recipes",
    "pricing",
    "inventory",
    "sales",
    "integration",
    "production",
    "access",
    "audit",
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
MIGRATIONS_DIR = PROJECT_ROOT / "migrations"


def alembic_config(engine: Engine) -> Config:
    """Конфигурация Alembic с миграционным движком из Task 4."""
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = engine
    return config


def run_upgrade(engine: Engine) -> None:
    """Применить все миграции до последней ревизии."""
    command.upgrade(alembic_config(engine), "head")


def run_downgrade(engine: Engine, revision: str) -> None:
    """Откатить миграции до указанной ревизии."""
    command.downgrade(alembic_config(engine), revision)


def schemas(engine: Engine) -> set[str]:
    """Пользовательские схемы базы без системных схем и public."""
    query = text(
        "SELECT schema_name FROM information_schema.schemata "
        "WHERE schema_name NOT IN ('information_schema', 'public') "
        "AND left(schema_name, 3) <> 'pg_'"
    )
    with engine.connect() as connection:
        return {row[0] for row in connection.execute(query)}


def tables(engine: Engine) -> set[str]:
    """Таблицы в пользовательских схемах."""
    inspector = inspect(engine)
    found: set[str] = set()
    for schema in schemas(engine):
        found.update(inspector.get_table_names(schema=schema))
    return found


@pytest.fixture(scope="module")
def engine(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Миграционный движок из Task 4; после тестов схема откатывается."""
    created = create_migration_engine(migration_settings)
    try:
        yield created
    finally:
        run_downgrade(created, "base")
        created.dispose()


@pytest.fixture(autouse=True)
def clean_database(engine: Engine) -> Iterator[None]:
    """Каждый тест начинается и заканчивается без схем доменов."""
    run_downgrade(engine, "base")
    yield
    run_downgrade(engine, "base")


def test_migrations_cycle(engine: Engine) -> None:
    run_upgrade(engine)
    assert schemas(engine) == set(SCHEMAS)

    run_downgrade(engine, "base")
    assert schemas(engine) == set()

    run_upgrade(engine)
    assert schemas(engine) == set(SCHEMAS)


def test_no_foreign_business_tables(engine: Engine) -> None:
    """После upgrade в схемах доменов нет таблиц боевых направлений.

    Набор плановых таблиц проекта растёт в следующих ревизиях (0002+),
    поэтому сравнивать его с пустым нельзя. Чужие таблицы проверяются по имени.
    """
    run_upgrade(engine)
    present = tables(engine)
    assert "products" not in present
    assert "sales_daily" not in present
