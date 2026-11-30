"""Изменение карточки на живой тестовой базе.

Проверяется совпадение версии: устаревшая версия даёт `EditConflict` без
записи и без новой операции очереди; изменение каждого разрешённого поля;
отказ для `legacy_imported`; второй пользователь при одновременном изменении
получает конфликт.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine, text

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.create_user import create_user
from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.catalog import routes as catalog_routes
from chitabrita_erp.catalog.routes import _card_role_allowed
from chitabrita_erp.catalog.service import (
    CatalogDraft,
    EditConflict,
    ItemNotFound,
    ItemReadOnly,
    create_catalog_item,
    update_catalog_item,
)
from chitabrita_erp.config import (
    AppSettings,
    BackupSettings,
    MigrationSettings,
    load_api_settings,
)
from chitabrita_erp.db import (
    AppEngines,
    build_app_engines,
    create_api_engine,
    create_migration_engine,
)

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


@pytest.fixture(scope="module")
def app_engines(settings: AppSettings, migrated: Engine) -> Iterator[AppEngines]:
    engines = build_app_engines(settings)
    try:
        yield engines
    finally:
        engines.access.dispose()
        engines.audit.dispose()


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
def user_ids(admin_engine: Engine) -> Iterator[tuple[int, int]]:
    created: list[tuple[str, int]] = []
    try:
        for _ in range(2):
            name = f"catalog-update-{uuid4().hex[:10]}"
            with admin_engine.begin() as connection:
                user_id = connection.execute(
                    text(
                        "INSERT INTO access.users (name, password_hash) "
                        "VALUES (:name, 'test-hash') RETURNING id"
                    ),
                    {"name": name},
                ).scalar_one()
            created.append((name, user_id))
        yield created[0][1], created[1][1]
    finally:
        with admin_engine.begin() as connection:
            for name, user_id in created:
                connection.execute(
                    text("DELETE FROM access.login_attempts WHERE username = :name"),
                    {"name": name},
                )
                connection.execute(
                    text("DELETE FROM access.users WHERE id = :id"), {"id": user_id}
                )


@pytest.fixture
def point_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.points (code, name) "
                "VALUES ('catalog-update-point', 'Тестовая точка') RETURNING id"
            )
        ).scalar_one()


@pytest.fixture
def group_ids(admin_engine: Engine) -> tuple[int, int]:
    with admin_engine.begin() as connection:
        first = connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES ('catalog-update-group-1', 'Группа 1') RETURNING id"
            )
        ).scalar_one()
        second = connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES ('catalog-update-group-2', 'Группа 2') RETURNING id"
            )
        ).scalar_one()
    return first, second


def _draft(group_id: int | None, **overrides: object) -> CatalogDraft:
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


def _create(
    api_engine: Engine, user_id: int, group_id: int, **overrides: object
) -> str:
    return create_catalog_item(
        api_engine,
        _draft(group_id, **overrides),
        user_id,
        form_key=f"base-{uuid4().hex[:10]}",
    )


def _counts(engine: Engine, cat: str) -> dict[str, int]:
    with engine.connect() as connection:
        return {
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


FIELD_CASES = [
    ("name", "Изменённое имя", "name", "Изменённое имя"),
    ("group_id", None, "group_id", None),
    ("unit", "кг", "unit", "кг"),
    ("cost_price", Decimal("120.00"), "cost_price", Decimal("120.00")),
    ("sellable", False, "sellable", False),
    ("type", "produced", "type", "produced"),
    ("tax", "VAT20", "tax", "VAT20"),
    ("measure_name", "кг", "measure_name", "кг"),
]


@pytest.mark.parametrize(("field", "value", "column", "expected"), FIELD_CASES)
def test_update_changes_each_allowed_field(
    field: str,
    value: object,
    column: str,
    expected: object,
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    user_id, other_id = user_ids
    cat = _create(api_engine, user_id, group_ids[0])

    update_catalog_item(
        api_engine, cat, replace(_draft(group_ids[0]), **{field: value}), 1, other_id
    )

    with admin_engine.connect() as connection:
        row = connection.execute(
            text(f"SELECT {column}, version, updated_by FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert row[0] == expected
    assert row[1] == 2
    assert row[2] == other_id


def test_update_changes_price_and_closes_previous(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    cat = _create(api_engine, user_ids[0], group_ids[0])

    update_catalog_item(
        api_engine, cat, _draft(group_ids[0], price=Decimal("200.00")), 1, user_ids[1]
    )

    with admin_engine.connect() as connection:
        prices = connection.execute(
            text(
                "SELECT value, valid_to FROM pricing.sale_prices "
                "WHERE cat = :cat ORDER BY valid_from, id"
            ),
            {"cat": cat},
        ).all()
    assert len(prices) == 2
    assert prices[0][0] == Decimal("150.00")
    assert prices[0][1] is not None
    assert prices[1][0] == Decimal("200.00")
    assert prices[1][1] is None


def test_update_writes_all_fields_and_one_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    cat = _create(api_engine, user_ids[0], group_ids[0])
    changed = _draft(
        group_ids[1],
        name="Новое имя",
        unit="кг",
        price=Decimal("200.00"),
        cost_price=Decimal("120.00"),
        sellable=False,
        type="produced",
        tax="VAT20",
        measure_name="кг",
    )

    update_catalog_item(
        api_engine, cat, changed, 1, user_ids[1], form_key="update-form"
    )

    with admin_engine.connect() as connection:
        card = connection.execute(
            text(
                "SELECT name, group_id, unit, cost_price, sellable, type, tax, "
                "measure_name, version, updated_by, draft FROM core.catalog_items "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert card == (
            "Новое имя",
            group_ids[1],
            "кг",
            Decimal("120.00"),
            False,
            "produced",
            "VAT20",
            "кг",
            2,
            user_ids[1],
            False,
        )
        audit = connection.execute(
            text(
                "SELECT action, user_id, new_value FROM audit.change_log "
                "WHERE entity_key = :cat ORDER BY id"
            ),
            {"cat": cat},
        ).all()
        assert [row[0] for row in audit] == ["create", "update"]
        assert audit[1][1] == user_ids[1]
        assert audit[1][2]["name"] == "Новое имя"
        outbox = connection.execute(
            text(
                "SELECT count(*), min(idempotency_key) FROM integration.outbox "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert outbox == (1, f"card:{cat}:update-form")

    assert _counts(admin_engine, cat) == {"prices": 2, "audit": 2, "outbox": 1}


def test_stale_version_conflict_changes_nothing(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    cat = _create(api_engine, user_ids[0], group_ids[0])
    update_catalog_item(
        api_engine, cat, _draft(group_ids[0], name="Первый"), 1, user_ids[0]
    )

    with pytest.raises(EditConflict):
        update_catalog_item(
            api_engine, cat, _draft(group_ids[0], name="Второй"), 1, user_ids[1]
        )

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert card == ("Первый", 2)
    assert _counts(admin_engine, cat) == {"prices": 2, "audit": 2, "outbox": 1}


class ManualEngine:
    """Движок без автокоммита: транзакцией управляет тест."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    @contextmanager
    def begin(self) -> Iterator[Connection]:
        yield self._connection


def _has_lock_wait(admin_engine: Engine, timeout: float = 5.0) -> bool:
    """Дождаться, пока второй запрос встанет в ожидание блокировки строки."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with admin_engine.connect() as connection:
            waiting = int(
                connection.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' "
                        "AND query LIKE '%save_catalog_change%'"
                    )
                ).scalar_one()
            )
        if waiting > 0:
            return True
        time.sleep(0.05)
    return False


def test_blocked_update_second_user_gets_conflict(
    admin_engine: Engine,
    api_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    """T1 держит транзакцию, T2 ждёт блокировку, после коммита T1 — конфликт."""
    first_user, second_user = user_ids
    cat = _create(api_engine, first_user, group_ids[0])

    t1_engine = create_api_engine(load_api_settings())
    t2_engine = create_api_engine(load_api_settings())
    t1_connection = t1_engine.connect()
    transaction = t1_connection.begin()
    try:
        update_catalog_item(
            ManualEngine(t1_connection),
            cat,
            _draft(group_ids[0], name="Первый"),
            1,
            first_user,
        )

        def run_second() -> str:
            try:
                update_catalog_item(
                    t2_engine,
                    cat,
                    _draft(group_ids[0], name="Второй"),
                    1,
                    second_user,
                )
                return "ok"
            except EditConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_second)
            assert _has_lock_wait(admin_engine), "второе изменение не ждёт блокировку"
            assert not future.done()
            transaction.commit()
            assert future.result(timeout=60) == "conflict"
    finally:
        if transaction.is_active:
            transaction.rollback()
        t1_connection.close()
        t1_engine.dispose()
        t2_engine.dispose()

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version, updated_by FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert card == ("Первый", 2, first_user)
    assert _counts(admin_engine, cat) == {"prices": 2, "audit": 2, "outbox": 1}


def test_legacy_item_update_is_rejected(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    cat = "CAT-LEGACY-UPDATE"
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.catalog_items (cat, name, unit, status) "
                "VALUES (:cat, 'Legacy item', 'шт', 'legacy_imported')"
            ),
            {"cat": cat},
        )

    with pytest.raises(ItemReadOnly):
        update_catalog_item(
            api_engine, cat, _draft(group_ids[0], name="Нельзя"), 1, user_ids[0]
        )

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert card == ("Legacy item", 1)
    assert _counts(admin_engine, cat) == {"prices": 0, "audit": 0, "outbox": 0}


def test_unknown_cat_is_not_found(
    api_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    with pytest.raises(ItemNotFound):
        update_catalog_item(
            api_engine, "CAT-MISSING", _draft(group_ids[0]), 1, user_ids[0]
        )


def test_update_from_draft_to_ready_creates_outbox(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
) -> None:
    cat = _create(api_engine, user_ids[0], group_ids[0], cost_price=None)
    assert _counts(admin_engine, cat)["outbox"] == 0

    update_catalog_item(
        api_engine,
        cat,
        _draft(group_ids[0], cost_price=Decimal("100.00")),
        1,
        user_ids[0],
    )

    with admin_engine.connect() as connection:
        draft = connection.execute(
            text("SELECT draft FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert draft is False
    assert _counts(admin_engine, cat)["outbox"] == 1


def test_card_role_allowed_uses_access_user_roles(
    app_engines: AppEngines,
    admin_engine: Engine,
) -> None:
    """Роль читается из access.user_roles: manager допущен, tester — нет."""
    manager_name = f"role-manager-{uuid4().hex[:8]}"
    tester_name = f"role-tester-{uuid4().hex[:8]}"
    with app_engines.access.begin() as connection:
        manager_id = create_user(
            connection, manager_name, "test-password", role="manager"
        )
        tester_id = create_user(
            connection, tester_name, "test-password", role="tester"
        )
    try:
        assert _card_role_allowed(app_engines, manager_id) is True
        assert _card_role_allowed(app_engines, tester_id) is False
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    "DELETE FROM access.user_roles "
                    "WHERE user_id IN (:manager_id, :tester_id)"
                ),
                {"manager_id": manager_id, "tester_id": tester_id},
            )
            connection.execute(
                text(
                    "DELETE FROM access.users "
                    "WHERE id IN (:manager_id, :tester_id)"
                ),
                {"manager_id": manager_id, "tester_id": tester_id},
            )


def test_double_post_same_edit_form_creates_one_operation(
    api_engine: Engine,
    admin_engine: Engine,
    user_ids: tuple[int, int],
    point_id: int,
    group_ids: tuple[int, int],
    settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Два POST одной формы правки — одна операция и один аудит."""
    cat = _create(api_engine, user_ids[0], group_ids[0])

    engines = build_app_engines(settings)
    app = create_app(settings, engines, api_engine=api_engine)
    session_token = "edit-form-session"
    csrf_token = issue_csrf_token(session_token)
    monkeypatch.setattr(
        catalog_routes,
        "current_session",
        lambda request: (
            session_token,
            SimpleNamespace(user_id=user_ids[0], username="tester"),
        ),
    )
    monkeypatch.setattr(
        catalog_routes, "_card_role_allowed", lambda engines, owner: True
    )
    try:
        with TestClient(app, follow_redirects=False) as client:
            page = client.get(f"/catalog/{cat}/edit")
            assert page.status_code == 200
            match = re.search(r'name="form_key" value="([^"]+)"', page.text)
            assert match is not None
            form_key = match.group(1)
            data = {
                "csrf_token": csrf_token,
                "expected_version": "1",
                "form_key": form_key,
                "name": "Новое имя",
                "group_id": str(group_ids[1]),
                "unit": "кг",
                "price": "200",
                "cost_price": "120",
                "sellable": "1",
                "type": "produced",
                "tax": "VAT20",
                "measure_name": "кг",
            }
            first = client.post(f"/catalog/{cat}", data=data)
            second = client.post(f"/catalog/{cat}", data=data)
            assert first.status_code == 303
            assert second.status_code == 303
    finally:
        engines.access.dispose()
        engines.audit.dispose()

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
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
        prices = [
            row[0]
            for row in connection.execute(
                text(
                    "SELECT value FROM pricing.sale_prices "
                    "WHERE cat = :cat ORDER BY valid_from, id"
                ),
                {"cat": cat},
            ).all()
        ]
        outbox = connection.execute(
            text(
                "SELECT count(*), min(idempotency_key) FROM integration.outbox "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
    assert card == ("Новое имя", 2)
    assert actions == ["create", "update"]
    assert prices == [Decimal("150.00"), Decimal("200.00")]
    assert outbox == (1, f"card:{cat}:{form_key}")
