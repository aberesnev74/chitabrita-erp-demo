"""Смена цены на живой тестовой базе.

Проверяется одна действующая цена на «CAT + точка + канал», закрытие прежней
без потери истории, флаг необычной нулевой цены без запрета продажи, отказ
отрицательной цены и отказ изменения `legacy_imported`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.catalog import routes as catalog_routes
from chitabrita_erp.catalog.service import (
    CatalogDraft,
    ItemNotFound,
    ItemReadOnly,
    create_catalog_item,
)
from chitabrita_erp.config import (
    AppSettings,
    BackupSettings,
    MigrationSettings,
    load_api_settings,
)
from chitabrita_erp.db import (
    build_app_engines,
    create_api_engine,
    create_migration_engine,
)
from chitabrita_erp.pricing import routes as pricing_routes
from chitabrita_erp.pricing.service import DEFAULT_CHANNEL, append_price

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
    name = f"price-change-{uuid4().hex[:10]}"
    with admin_engine.begin() as connection:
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
                text("DELETE FROM access.login_attempts WHERE username = :name"),
                {"name": name},
            )
            connection.execute(
                text("DELETE FROM access.users WHERE id = :id"), {"id": created}
            )


@pytest.fixture
def point_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.points (code, name) "
                "VALUES ('price-change-point', 'Тестовая точка') RETURNING id"
            )
        ).scalar_one()


@pytest.fixture
def group_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES ('price-change-group', 'Группа') RETURNING id"
            )
        ).scalar_one()


def _draft(group_id: int, **overrides: object) -> CatalogDraft:
    values: dict[str, object] = {
        "name": "Базовая карточка",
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


def _create(api_engine: Engine, user_id: int, group_id: int, **overrides: object) -> str:
    return create_catalog_item(
        api_engine,
        _draft(group_id, **overrides),
        user_id,
        form_key=f"price-{uuid4().hex[:10]}",
    )


def _prices(engine: Engine, cat: str) -> list[tuple[Decimal, object, bool]]:
    """История цены: значение, конец действия и флаг необычной цены."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT value, valid_to, is_unusual FROM pricing.sale_prices "
                "WHERE cat = :cat ORDER BY valid_from, id"
            ),
            {"cat": cat},
        ).all()
    return [(row[0], row[1], row[2]) for row in rows]


def _active_count(engine: Engine, cat: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pricing.sale_prices "
                    "WHERE cat = :cat AND valid_to IS NULL"
                ),
                {"cat": cat},
            ).scalar_one()
        )


def test_new_price_closes_previous_and_keeps_one_active(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id)

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("200.00"), user_id)

    assert _active_count(admin_engine, cat) == 1
    prices = _prices(admin_engine, cat)
    assert len(prices) == 2
    assert prices[0][0] == Decimal("150.00")
    assert prices[0][1] is not None
    assert prices[1][0] == Decimal("200.00")
    assert prices[1][1] is None


def test_zero_price_marks_unusual_and_keeps_sellable(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id, sellable=True)

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("0.00"), user_id)

    active = [row for row in _prices(admin_engine, cat) if row[1] is None]
    assert len(active) == 1
    assert active[0][0] == Decimal("0.00")
    assert active[0][2] is True

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT sellable, version FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    # Нулевая цена не запрещает продажу и не меняет карточку.
    assert card == (True, 1)


def test_non_zero_price_is_not_unusual(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id)

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("200.00"), user_id)

    active = [row for row in _prices(admin_engine, cat) if row[1] is None]
    assert active[0][2] is False


def _current_price_view(engine: Engine, cat: str) -> list[tuple[Decimal, bool]]:
    """Действующие цены CAT из представления `pricing.price_current`."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT value, is_unusual FROM pricing.price_current "
                "WHERE cat = :cat ORDER BY id"
            ),
            {"cat": cat},
        ).all()
    return [(row[0], row[1]) for row in rows]


def test_price_current_view_returns_unusual_for_non_zero_price(
    api_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Обычная ненулевая цена видна в представлении без признака."""
    cat = _create(api_engine, user_id, group_id)

    assert _current_price_view(api_engine, cat) == [(Decimal("150.00"), False)]


def test_price_current_view_returns_unusual_for_zero_price(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Нулевая цена: признак `is_unusual` из базы; история в представление не входит."""
    cat = _create(api_engine, user_id, group_id)

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("0.00"), user_id)

    # Действующая цена одна: прежняя закрыта и в представление не попадает.
    assert _current_price_view(api_engine, cat) == [(Decimal("0.00"), True)]
    with admin_engine.connect() as connection:
        history = connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert history == 2


def test_negative_price_rejected_without_new_rows(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id)

    with pytest.raises(ValueError):
        append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("-1.00"), user_id)

    assert _active_count(admin_engine, cat) == 1
    assert len(_prices(admin_engine, cat)) == 1


def test_legacy_price_change_rejected(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
) -> None:
    cat = "CAT-LEGACY-PRICE"
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.catalog_items (cat, name, unit, status) "
                "VALUES (:cat, 'Legacy item', 'шт', 'legacy_imported')"
            ),
            {"cat": cat},
        )

    with pytest.raises(ItemReadOnly):
        append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("100.00"), user_id)

    with admin_engine.connect() as connection:
        price_count = connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
        audit_count = connection.execute(
            text("SELECT count(*) FROM audit.change_log WHERE entity_key = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert (price_count, audit_count) == (0, 0)


def test_unknown_cat_not_found(
    api_engine: Engine,
    user_id: int,
    point_id: int,
) -> None:
    with pytest.raises(ItemNotFound):
        append_price(
            api_engine, "CAT-MISSING", point_id, DEFAULT_CHANNEL, Decimal("10.00"), user_id
        )


def test_price_change_writes_audit_and_coalesces_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id)
    # «Создание» отправлено: ценовая правка образует отдельную `patch_price`.
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sent', finished_at = now() "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        )

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("200.00"), user_id)

    with admin_engine.connect() as connection:
        actions = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT action FROM audit.change_log "
                    "WHERE entity_key = :cat ORDER BY id"
                ),
                {"cat": cat},
            ).all()
        ]
        price_audit = connection.execute(
            text(
                "SELECT new_value FROM audit.change_log "
                "WHERE entity_key = :cat AND action = 'price'"
            ),
            {"cat": cat},
        ).scalar_one()
        outbox = connection.execute(
            text(
                "SELECT count(*), min(change_type) FROM integration.outbox "
                "WHERE cat = :cat AND state <> 'sent'"
            ),
            {"cat": cat},
        ).one()
    assert actions == ["create", "price"]
    assert Decimal(str(price_audit["price"])) == Decimal("200.00")
    # Отправленное «создание» не считается: ценовая правка — одна `patch_price`.
    assert outbox == (1, "patch_price")


def test_draft_card_price_change_writes_price_and_audit_without_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Смена цены черновика: цена и аудит есть, записи очереди нет.

    Черновик не отправляется в Эвотор, поэтому `price_only` передаёт
    `draft = true`, и оркестратор не создаёт операцию очереди.
    """
    cat = _create(api_engine, user_id, group_id, cost_price=None)

    append_price(api_engine, cat, point_id, DEFAULT_CHANNEL, Decimal("200.00"), user_id)

    assert _active_count(admin_engine, cat) == 1
    prices = _prices(admin_engine, cat)
    assert [row[0] for row in prices] == [Decimal("150.00"), Decimal("200.00")]

    with admin_engine.connect() as connection:
        actions = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT action FROM audit.change_log "
                    "WHERE entity_key = :cat ORDER BY id"
                ),
                {"cat": cat},
            ).all()
        ]
        outbox_count = int(
            connection.execute(
                text("SELECT count(*) FROM integration.outbox WHERE cat = :cat"),
                {"cat": cat},
            ).scalar_one()
        )
    assert actions == ["create", "price"]
    assert outbox_count == 0


def test_double_post_same_price_form_adds_one_price(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
    settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Два POST одного рендера формы — одна цена, один аудит, одна операция."""
    cat = _create(api_engine, user_id, group_id)
    # «Создание» отправлено, чтобы ценовая правка была отдельной операцией.
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sent', finished_at = now() "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        )

    engines = build_app_engines(settings)
    app = create_app(settings, engines, api_engine=api_engine)
    session_token = "price-form-session"
    csrf_token = issue_csrf_token(session_token)
    monkeypatch.setattr(
        pricing_routes,
        "current_session",
        lambda request: (
            session_token,
            SimpleNamespace(user_id=user_id, username="tester"),
        ),
    )
    monkeypatch.setattr(
        catalog_routes, "_card_role_allowed", lambda engines, owner: True
    )
    try:
        with TestClient(app, follow_redirects=False) as client:
            page = client.get(f"/catalog/{cat}/price")
            assert page.status_code == 200
            match = re.search(
                r'name="form_key" value="([^"]+)"', page.text
            )
            assert match is not None
            form_key = match.group(1)
            data = {
                "csrf_token": csrf_token,
                "price": "200",
                "form_key": form_key,
            }
            first = client.post(f"/catalog/{cat}/price", data=data)
            second = client.post(f"/catalog/{cat}/price", data=data)
            assert first.status_code == 303
            assert second.status_code == 303
    finally:
        engines.access.dispose()
        engines.audit.dispose()

    assert [row[0] for row in _prices(admin_engine, cat)] == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    with admin_engine.connect() as connection:
        actions = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT action FROM audit.change_log "
                    "WHERE entity_key = :cat ORDER BY id"
                ),
                {"cat": cat},
            ).all()
        ]
        outbox = connection.execute(
            text(
                "SELECT count(*), min(idempotency_key) FROM integration.outbox "
                "WHERE cat = :cat AND state <> 'sent'"
            ),
            {"cat": cat},
        ).one()
    assert actions == ["create", "price"]
    assert outbox == (1, f"price:{cat}:{form_key}")
