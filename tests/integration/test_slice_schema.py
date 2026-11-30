"""Таблицы первого среза: создание, откат и ограничения модели.

Тесты идут на тестовой базе в контейнере. Миграции выполняются под
`erp_migrator`; пустая база проходит цикл `upgrade -> downgrade -> upgrade`,
заполненная база откат не пропускает.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from chitabrita_erp.config import MigrationSettings
from chitabrita_erp.db import create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]

SLICE_TABLES: dict[str, set[str]] = {
    "core": {
        "points",
        "item_groups",
        "catalog_items",
        "item_aliases",
        "external_item_map",
        "external_group_map",
    },
    "pricing": {"sale_prices"},
    "integration": {"evotor_mappings", "outbox"},
    "audit": {"change_log"},
}


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


def _upgrade(engine: Engine) -> None:
    command.upgrade(_alembic_config(engine), "head")


def _downgrade_base(engine: Engine) -> None:
    command.downgrade(_alembic_config(engine), "base")


def _tables(engine: Engine, schema: str) -> set[str]:
    return set(inspect(engine).get_table_names(schema=schema))


def _columns(engine: Engine, schema: str, relation: str) -> set[str]:
    return {
        column["name"]
        for column in inspect(engine).get_columns(relation, schema=schema)
    }


PRICE_CURRENT_COLUMNS: set[str] = {
    "id",
    "cat",
    "point_id",
    "channel",
    "value",
    "valid_from",
    "source",
    "reason",
    "created_by",
    "created_at",
}


@pytest.fixture(scope="module")
def engine(migration_settings: MigrationSettings) -> Iterator[Engine]:
    created = create_migration_engine(migration_settings)
    try:
        yield created
    finally:
        _downgrade_base(created)
        created.dispose()


@pytest.fixture(autouse=True)
def clean_database(engine: Engine) -> Iterator[None]:
    """Каждый тест начинает и заканчивает пустой базой среза."""
    _downgrade_base(engine)
    yield
    _downgrade_base(engine)


def test_upgrade_creates_all_slice_tables(engine: Engine) -> None:
    _upgrade(engine)
    for schema, expected in SLICE_TABLES.items():
        assert expected <= _tables(engine, schema), schema


def test_catalog_items_have_version_status_and_draft(engine: Engine) -> None:
    _upgrade(engine)
    columns = {
        column["name"]
        for column in inspect(engine).get_columns("catalog_items", schema="core")
    }
    assert {"cat", "status", "draft", "version", "updated_at"} <= columns


def test_author_columns_are_bigint(engine: Engine) -> None:
    """Автор — `access.users.id`; отдельной UUID-таблицы нет."""
    _upgrade(engine)
    checks = (
        ("core", "catalog_items", "created_by"),
        ("core", "catalog_items", "updated_by"),
        ("core", "external_item_map", "created_by"),
        ("core", "external_group_map", "created_by"),
        ("pricing", "sale_prices", "created_by"),
        ("integration", "evotor_mappings", "created_by"),
        ("integration", "outbox", "created_by"),
        ("audit", "change_log", "user_id"),
    )
    with engine.connect() as connection:
        for schema, table, column in checks:
            data_type = connection.execute(
                text(
                    "SELECT data_type FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table "
                    "AND column_name = :column"
                ),
                {"schema": schema, "table": table, "column": column},
            ).scalar()
            assert data_type == "bigint", (schema, table, column)


def test_item_group_root_names_are_unique(engine: Engine) -> None:
    """NULL-родитель не обходит уникальность имени корневой группы."""
    _upgrade(engine)
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            for code in ("group-one", "group-two"):
                connection.execute(
                    text(
                        "INSERT INTO core.item_groups (code, name) "
                        "VALUES (:code, 'Одна группа')"
                    ),
                    {"code": code},
                )


def test_one_active_price_per_cat_point_channel(engine: Engine) -> None:
    """Вторая действующая цена того же CAT, точки и канала отклоняется."""
    _upgrade(engine)
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            point_id = connection.execute(
                text(
                    "INSERT INTO core.points (code, name) "
                    "VALUES ('test-point', 'Тестовая точка') RETURNING id"
                )
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO core.catalog_items (cat, name, unit, status) "
                    "VALUES ('CAT-9001', 'Тестовая карточка', 'шт', 'core_managed')"
                )
            )
            for _ in range(2):
                connection.execute(
                    text(
                        "INSERT INTO pricing.sale_prices "
                        "(cat, point_id, value, source) "
                        "VALUES ('CAT-9001', :point_id, 100.00, 'test')"
                    ),
                    {"point_id": point_id},
                )


def test_outbox_idempotency_key_is_unique(engine: Engine) -> None:
    """Повторная операция с тем же ключом идемпотентности отклоняется."""
    _upgrade(engine)
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            point_id = connection.execute(
                text(
                    "INSERT INTO core.points (code, name) "
                    "VALUES ('test-point', 'Тестовая точка') RETURNING id"
                )
            ).scalar_one()
            for cat in ("CAT-9001", "CAT-9002"):
                connection.execute(
                    text(
                        "INSERT INTO core.catalog_items (cat, name, unit, status) "
                        "VALUES (:cat, 'Тестовая карточка', 'шт', 'core_managed')"
                    ),
                    {"cat": cat},
                )
            for cat in ("CAT-9001", "CAT-9002"):
                connection.execute(
                    text(
                        "INSERT INTO integration.outbox "
                        "(id, cat, point_id, store_id, change_type, payload, "
                        "idempotency_key) "
                        "VALUES (gen_random_uuid(), :cat, :point_id, 'store', "
                        "'create_or_replace', '{}'::jsonb, 'same-key')"
                    ),
                    {"cat": cat, "point_id": point_id},
                )


def test_price_current_unusual_flag_and_downgrade_restores_view(
    engine: Engine,
) -> None:
    """`0015` добавляет `is_unusual`, откат возвращает определение `0011`."""
    _upgrade(engine)
    assert _columns(engine, "pricing", "price_current") == (
        PRICE_CURRENT_COLUMNS | {"is_unusual"}
    )

    command.downgrade(_alembic_config(engine), "0014")
    assert _columns(engine, "pricing", "price_current") == PRICE_CURRENT_COLUMNS

    _upgrade(engine)
    assert _columns(engine, "pricing", "price_current") == (
        PRICE_CURRENT_COLUMNS | {"is_unusual"}
    )


def test_downgrade_removes_slice_tables_on_empty_db(engine: Engine) -> None:
    """Полный откат удаляет и схему `access` (поведение 0001, прежнее)."""
    _upgrade(engine)
    assert "catalog_items" in _tables(engine, "core")

    _downgrade_base(engine)
    for schema, expected in SLICE_TABLES.items():
        assert not (expected & _tables(engine, schema)), schema


def test_downgrade_on_populated_db_refuses(engine: Engine) -> None:
    """Откат на базе с карточками отклоняется и не удаляет таблицы."""
    _upgrade(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.points (code, name) "
                "VALUES ('test-point', 'Тестовая точка')"
            )
        )
    try:
        with pytest.raises(RuntimeError):
            _downgrade_base(engine)
        assert "points" in _tables(engine, "core")
    finally:
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM core.points"))
    _downgrade_base(engine)
    assert "points" not in _tables(engine, "core")
