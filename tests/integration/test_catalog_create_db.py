"""Создание карточки на живой тестовой базе.

Проверяется одна транзакция оркестратора: карточка `core_managed`, цена,
аудит и очередь создаются вместе; черновик не попадает в очередь; повторная
отправка той же формы не создаёт второй CAT.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text

from chitabrita_erp.catalog.service import CatalogDraft, create_catalog_item
from chitabrita_erp.catalog.views import (
    first_active_point,
    get_catalog_edit_item,
    get_current_price,
)
from chitabrita_erp.config import BackupSettings, MigrationSettings, load_api_settings
from chitabrita_erp.db import create_api_engine, create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def admin_engine(backup_settings: BackupSettings) -> Iterator[Engine]:
    engine = create_engine(backup_settings.backup_admin_database_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")
        engine.dispose()


@pytest.fixture(scope="module")
def api_engine() -> Iterator[Engine]:
    engine = create_api_engine(load_api_settings())
    try:
        yield engine
    finally:
        engine.dispose()


def _clear_slice_data(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM integration.outbox_action_keys"))
        connection.execute(text("DELETE FROM integration.outbox"))
        connection.execute(text("DELETE FROM pricing.sale_prices"))
        connection.execute(text("DELETE FROM audit.change_log"))
        connection.execute(text("DELETE FROM core.catalog_items"))
        connection.execute(text("DELETE FROM core.item_groups"))
        connection.execute(text("DELETE FROM core.points"))


@pytest.fixture(autouse=True)
def clean_slice(admin_engine: Engine, migrated: Engine) -> Iterator[None]:
    _clear_slice_data(admin_engine)
    yield
    _clear_slice_data(admin_engine)


@pytest.fixture
def user_id(admin_engine: Engine) -> Iterator[int]:
    name = "catalog-create-test"
    with admin_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM access.users WHERE name = :name"), {"name": name}
        )
        created = connection.execute(
            text(
                "INSERT INTO access.users (name, password_hash) "
                "VALUES (:name, 'test-hash') RETURNING id"
            ),
            {"name": name},
        ).scalar_one()
    try:
        yield created
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM access.users WHERE id = :id"), {"id": created}
            )


@pytest.fixture
def point_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.points (code, name) "
                "VALUES ('catalog-create-point', 'Тестовая точка') RETURNING id"
            )
        ).scalar_one()


@pytest.fixture
def group_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES ('catalog-create-group', 'Тестовая группа') RETURNING id"
            )
        ).scalar_one()


def _draft(group_id: int | None, **overrides: object) -> CatalogDraft:
    values: dict[str, object] = {
        "name": "Новый хлеб",
        "group_id": group_id,
        "unit": "шт",
        "price": Decimal("150.00"),
        "cost_price": Decimal("100.00"),
        "sellable": True,
        "type": "resale",
        "tax": "NONE",
        "measure_name": "шт",
    }
    values.update(overrides)
    return CatalogDraft(**values)  # type: ignore[arg-type]


def _counts(engine: Engine, cat: str) -> dict[str, int]:
    with engine.connect() as connection:
        return {
            "catalog": int(
                connection.execute(
                    text("SELECT count(*) FROM core.catalog_items WHERE cat = :cat"),
                    {"cat": cat},
                ).scalar_one()
            ),
            "prices": int(
                connection.execute(
                    text("SELECT count(*) FROM pricing.sale_prices WHERE cat = :cat"),
                    {"cat": cat},
                ).scalar_one()
            ),
            "audit": int(
                connection.execute(
                    text("SELECT count(*) FROM audit.change_log WHERE entity_key = :cat"),
                    {"cat": cat},
                ).scalar_one()
            ),
            "outbox": int(
                connection.execute(
                    text("SELECT count(*) FROM integration.outbox WHERE cat = :cat"),
                    {"cat": cat},
                ).scalar_one()
            ),
        }


def test_create_writes_card_price_audit_and_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = create_catalog_item(
        api_engine, _draft(group_id), user_id, form_key="create-main"
    )

    assert cat.startswith("CAT-")
    with admin_engine.connect() as connection:
        card = connection.execute(
            text(
                "SELECT status, draft, sellable, cost_price, version, created_by, "
                "updated_by, name, type, group_id, unit, tax, measure_name, stock_mode "
                "FROM core.catalog_items WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert card == (
            "core_managed",
            False,
            True,
            Decimal("100.00"),
            1,
            user_id,
            user_id,
            "Новый хлеб",
            "resale",
            group_id,
            "шт",
            "NONE",
            "шт",
            "non_stock",
        )

        price = connection.execute(
            text(
                "SELECT value, valid_to, created_by, channel::text, source "
                "FROM pricing.sale_prices WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert price == (Decimal("150.00"), None, user_id, "касса", "core_card")

        audit = connection.execute(
            text(
                "SELECT user_id, action, entity_schema, entity_table, new_value "
                "FROM audit.change_log WHERE entity_key = :cat"
            ),
            {"cat": cat},
        ).one()
        assert audit[0:4] == (user_id, "create", "core", "catalog_items")
        assert Decimal(str(audit[4]["cost_price"])) == Decimal("100.00")

        outbox = connection.execute(
            text(
                "SELECT state, change_type, store_id, idempotency_key, created_by "
                "FROM integration.outbox WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert outbox == (
            "queued",
            "create_or_replace",
            "local",
            # Ключ идемпотентности — nonce формы, не версия и не содержимое.
            f"card:{cat}:create-main",
            user_id,
        )


def test_create_without_cost_price_is_draft_without_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = create_catalog_item(
        api_engine,
        _draft(group_id, cost_price=None),
        user_id,
        form_key="create-draft-cost",
    )

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT draft, sellable FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert card == (True, True)
    assert _counts(admin_engine, cat) == {
        "catalog": 1,
        "prices": 1,
        "audit": 1,
        "outbox": 0,
    }


def test_create_without_group_is_draft_without_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
) -> None:
    cat = create_catalog_item(
        api_engine, _draft(None), user_id, form_key="create-draft-group"
    )

    with admin_engine.connect() as connection:
        draft = connection.execute(
            text("SELECT draft FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert draft is True
    assert _counts(admin_engine, cat)["outbox"] == 0


def test_double_submit_same_form_key_creates_one_cat(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    first = create_catalog_item(
        api_engine, _draft(group_id), user_id, form_key="double-submit"
    )
    second = create_catalog_item(
        api_engine, _draft(group_id), user_id, form_key="double-submit"
    )

    assert first == second
    assert _counts(admin_engine, first) == {
        "catalog": 1,
        "prices": 1,
        "audit": 1,
        "outbox": 1,
    }


def test_create_validation_happens_before_write(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    with pytest.raises(ValueError, match="Название"):
        create_catalog_item(
            api_engine, _draft(group_id, name="  "), user_id, form_key="invalid"
        )

    with admin_engine.connect() as connection:
        total = connection.execute(
            text("SELECT count(*) FROM core.catalog_items")
        ).scalar_one()
    assert total == 0


def test_create_uses_first_active_point(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = create_catalog_item(
        api_engine, _draft(group_id), user_id, form_key="point-check"
    )

    with admin_engine.connect() as connection:
        used_point = connection.execute(
            text("SELECT point_id FROM pricing.sale_prices WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert used_point == point_id


def test_edit_view_and_price_are_readable_by_app_api(
    api_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Форма редактирования читает карточку и цену через представления."""
    cat = create_catalog_item(
        api_engine, _draft(group_id), user_id, form_key="edit-view"
    )

    with api_engine.connect() as connection:
        item = get_catalog_edit_item(connection, cat)
        point = first_active_point(connection)
        assert point is not None
        price = get_current_price(
            connection, cat=cat, point_id=point.id, channel="касса"
        )

    assert item is not None
    assert item.cost_price == Decimal("100.00")
    assert item.version == 1
    assert item.name == "Новый хлеб"
    assert price is not None
    assert price.value == Decimal("150.00")
    assert price.is_unusual is False


def test_two_simultaneous_creates_same_form_key_make_one_cat(
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Две одновременные отправки той же формы дают один CAT и один outbox."""
    barrier = threading.Barrier(2)
    engines = [create_api_engine(load_api_settings()) for _ in range(2)]

    def create(engine: Engine) -> str:
        barrier.wait(timeout=15)
        return create_catalog_item(
            engine, _draft(group_id), user_id, form_key="simultaneous-form"
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(create, engine) for engine in engines]
            cats = [future.result(timeout=60) for future in futures]
    finally:
        for engine in engines:
            engine.dispose()

    assert cats[0] == cats[1]
    assert _counts(admin_engine, cats[0]) == {
        "catalog": 1,
        "prices": 1,
        "audit": 1,
        "outbox": 1,
    }
