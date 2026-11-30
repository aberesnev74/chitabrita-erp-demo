"""SECURITY DEFINER-команды и оркестратор первого среза.

Проверяется матрица прав и атомарность: `app_api` не пишет в таблицы напрямую,
оркестратор пишет карточку, цену, аудит и очередь одной транзакцией и
откатывает всё при отказе любого шага. Режим `price_only` не трогает поля
карточки. Владение функциями — у owner-ролей, `PUBLIC` без `EXECUTE`,
`legacy_imported` не изменяется ни карточкой, ни ценой, `session_user`
проверяется внутри функции. После миграции не остаётся временного `SET TRUE`,
а застрявшее `SET TRUE` останавливает миграцию.

Тесты идут на тестовой базе в контейнере. Подключение `app_api` берётся по
паролю из окружения; административное подключение нужно для подготовки строк,
для принудительного отказа шага и для проверки временного членства.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from ops.scripts.provision_roles import (
    APP_API_ROLE,
    MIGRATOR_ROLE,
    load_passwords_from_environment,
)
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, ProgrammingError

from chitabrita_erp.config import BackupSettings, MigrationSettings
from chitabrita_erp.db import create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]

CORE_OWNER = "app_core_owner"
PRICING_OWNER = "app_pricing_owner"
INTEGRATION_OWNER = "app_integration_owner"
AUDIT_OWNER = "app_audit_owner"
OWNER_ROLES: tuple[str, ...] = (
    CORE_OWNER,
    PRICING_OWNER,
    INTEGRATION_OWNER,
    AUDIT_OWNER,
)

APPEND_PRICE_SIGNATURE = (
    "pricing.append_sale_price("
    "bigint, text, bigint, pricing.price_channel, numeric, text, text)"
)

# Функции и их владельцы по проекту. Сигнатуры — только типы аргументов.
FUNCTIONS: dict[str, tuple[str, str]] = {
    "core.save_catalog_item": (
        "core.save_catalog_item(bigint, text, text, text, text, bigint, text, "
        "boolean, boolean, text, numeric, text, text, integer)",
        CORE_OWNER,
    ),
    "core.save_catalog_change": (
        "core.save_catalog_change(core.catalog_change_input, bigint)",
        CORE_OWNER,
    ),
    "pricing.append_sale_price": (APPEND_PRICE_SIGNATURE, PRICING_OWNER),
    "audit.append_change": (
        "audit.append_change(bigint, text, text, text, text, text, jsonb, jsonb)",
        AUDIT_OWNER,
    ),
    "integration.enqueue_outbox": (
        "integration.enqueue_outbox(bigint, text, bigint, text, text, jsonb, "
        "integer, text)",
        INTEGRATION_OWNER,
    ),
}

INTERNAL_FUNCTIONS: tuple[str, ...] = (
    "core.save_catalog_item",
    "pricing.append_sale_price",
    "audit.append_change",
    "integration.enqueue_outbox",
)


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
    """Пустая база, поднятая до head; после модуля — снова пустая."""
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
def passwords() -> dict[str, str]:
    return load_passwords_from_environment()


def _clear_slice_data(engine: Engine) -> None:
    """Удалить строки среза в порядке, обратном ссылкам."""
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
    name = "slice-functions-test"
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
                "VALUES ('slice-fn-point', 'Тестовая точка') RETURNING id"
            )
        ).scalar_one()


def _role_url(
    role: str, passwords: dict[str, str], backup_settings: BackupSettings
) -> URL:
    return make_url(backup_settings.backup_admin_database_url).set(
        username=role, password=passwords[role]
    )


@contextmanager
def connect_as(
    role: str,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
) -> Iterator[Connection]:
    engine = create_engine(
        _role_url(role, passwords, backup_settings), pool_pre_ping=True
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def _card_payload(cat: str, point_id: int, **overrides: object) -> dict[str, object]:
    """Вход оркестратора для режима `card_and_price`."""
    payload: dict[str, object] = {
        "operation_mode": "card_and_price",
        "cat": cat,
        "name": "Тестовая карточка",
        "type": "resale",
        "group_id": None,
        "unit": "шт",
        "draft": False,
        "sellable": True,
        "stock_mode": "non_stock",
        "cost_price": 100.0,
        "tax": None,
        "measure_name": None,
        "expected_version": None,
        "point_id": point_id,
        "channel": "касса",
        "price": 150.0,
        "price_source": "core_save",
        "price_reason": None,
        "audit_reason": "test",
        "outbox_change_type": "create_or_replace",
        "outbox_store_id": "store-1",
        "outbox_payload": {"action": "create"},
        "idempotency_key": "slice-key-1",
    }
    payload.update(overrides)
    return payload


def _price_only_payload(
    cat: str, point_id: int, **overrides: object
) -> dict[str, object]:
    """Вход оркестратора для режима `price_only`."""
    payload: dict[str, object] = {
        "operation_mode": "price_only",
        "cat": cat,
        "point_id": point_id,
        "channel": "касса",
        "price": 200.0,
        "price_source": "core_price",
        "price_reason": None,
        "audit_reason": "price test",
        "outbox_change_type": "patch_price",
        "outbox_store_id": "store-1",
        "outbox_payload": {"action": "price"},
        "idempotency_key": "slice-price-key-1",
    }
    payload.update(overrides)
    return payload


def _call_orchestrator(
    connection: Connection,
    *,
    user_id: int,
    payload: dict[str, object],
) -> tuple[object, ...]:
    """Вызвать оркестратор с составным входом из JSON."""
    statement = text(
        """
        SELECT item_version, price_id, audit_id, outbox_id
          FROM core.save_catalog_change(
              jsonb_populate_record(
                  NULL::core.catalog_change_input,
                  CAST(:payload AS jsonb)
              ),
              :user_id
          )
        """
    )
    row = connection.execute(
        statement,
        {
            "payload": json.dumps(payload, ensure_ascii=False),
            "user_id": user_id,
        },
    )
    return tuple(row.one())


def _cat_counts(engine: Engine, cat: str) -> dict[str, int]:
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
                    text(
                        "SELECT count(*) FROM audit.change_log "
                        "WHERE entity_key = :cat"
                    ),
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


def test_app_api_cannot_insert_directly(
    migrated: Engine,
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
) -> None:
    statements = (
        "INSERT INTO core.catalog_items (cat, name, unit, status) "
        "VALUES ('CAT-DIRECT', 'x', 'шт', 'core_managed')",
        "INSERT INTO pricing.sale_prices (cat, point_id, value, source) "
        "VALUES ('CAT-DIRECT', 1, 10, 'x')",
        "INSERT INTO integration.outbox "
        "(id, cat, point_id, store_id, change_type, payload, idempotency_key) "
        "VALUES (gen_random_uuid(), 'CAT-DIRECT', 1, 's', 'c', '{}'::jsonb, 'k')",
        "INSERT INTO audit.change_log "
        "(user_id, action, entity_schema, entity_table, entity_key) "
        "VALUES (1, 'x', 'core', 'catalog_items', 'CAT-DIRECT')",
    )
    for statement in statements:
        with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
            with pytest.raises(ProgrammingError):
                connection.execute(text(statement))

    tables = (
        "core.catalog_items",
        "pricing.sale_prices",
        "integration.outbox",
        "audit.change_log",
    )
    with admin_engine.connect() as connection:
        for table in tables:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert connection.execute(
                    text(
                        "SELECT has_table_privilege(:role, :table, :privilege)"
                    ),
                    {"role": APP_API_ROLE, "table": table, "privilege": privilege},
                ).scalar() is False, (table, privilege)


def test_orchestrator_writes_four_schemas_atomically(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    cat = "CAT-FN-0001"
    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        item_version, price_id, audit_id, outbox_id = _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_card_payload(cat, point_id),
        )
        connection.commit()

    assert item_version == 1
    assert price_id is not None
    assert audit_id is not None
    assert outbox_id is not None

    with admin_engine.connect() as connection:
        card = connection.execute(
            text(
                "SELECT status, draft, sellable, created_by, updated_by, version "
                "FROM core.catalog_items WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert card == ("core_managed", False, True, user_id, user_id, 1)

        price = connection.execute(
            text(
                "SELECT value, created_by, valid_to FROM pricing.sale_prices "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert price[0] == Decimal("150.00")
        assert price[1] == user_id
        assert price[2] is None

        audit = connection.execute(
            text(
                "SELECT user_id, action, entity_schema, entity_table, "
                "old_value, new_value FROM audit.change_log WHERE entity_key = :cat"
            ),
            {"cat": cat},
        ).one()
        assert audit[0] == user_id
        assert audit[1] == "create"
        assert audit[2] == "core"
        assert audit[3] == "catalog_items"
        assert audit[4] is None
        assert audit[5]["version"] == 1

        outbox = connection.execute(
            text(
                "SELECT state, change_type, store_id, created_by "
                "FROM integration.outbox WHERE cat = :cat"
            ),
            {"cat": cat},
        ).one()
        assert outbox == ("queued", "create_or_replace", "store-1", user_id)


def test_price_only_does_not_touch_card(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    cat = "CAT-FN-PRICE-ONLY"
    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_card_payload(cat, point_id, name="Original"),
        )
        connection.commit()

    # «Создание» отправлено: следующая смена цены — отдельная операция
    # `patch_price`, а не дополнение незапущенного снимка.
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sent', finished_at = now() "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        )

    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        item_version, price_id, audit_id, outbox_id = _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_price_only_payload(
                cat,
                point_id,
                name="IGNORED",
                price=200.0,
                idempotency_key="slice-price-key-2",
            ),
        )
        connection.commit()

    assert item_version is None
    assert price_id is not None
    assert audit_id is not None
    assert outbox_id is not None

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
        assert card == ("Original", 1)

        prices = connection.execute(
            text(
                "SELECT value, valid_to FROM pricing.sale_prices "
                "WHERE cat = :cat ORDER BY valid_from"
            ),
            {"cat": cat},
        ).all()
        assert len(prices) == 2
        assert prices[0][0] == Decimal("150.00")
        assert prices[0][1] is not None
        assert prices[1][0] == Decimal("200.00")
        assert prices[1][1] is None

        price_audit = connection.execute(
            text(
                "SELECT action, entity_schema, entity_table, new_value "
                "FROM audit.change_log WHERE entity_key = :cat AND action = 'price'"
            ),
            {"cat": cat},
        ).one()
        assert price_audit[0] == "price"
        assert price_audit[1] == "pricing"
        assert price_audit[2] == "sale_prices"
        assert price_audit[3]["price"] == 200.0

        outbox = connection.execute(
            text(
                "SELECT change_type, idempotency_key FROM integration.outbox "
                "WHERE cat = :cat AND state <> 'sent'"
            ),
            {"cat": cat},
        ).one()
        assert outbox == ("patch_price", "slice-price-key-2")


def test_draft_writes_no_outbox(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    cat = "CAT-FN-DRAFT"
    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        item_version, price_id, audit_id, outbox_id = _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_card_payload(cat, point_id, draft=True),
        )
        connection.commit()

    assert item_version == 1
    assert price_id is not None
    assert audit_id is not None
    assert outbox_id is None
    assert _cat_counts(admin_engine, cat)["outbox"] == 0


def test_legacy_item_update_rejected(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    cat = "CAT-FN-LEGACY"
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.catalog_items "
                "(cat, name, unit, status) "
                "VALUES (:cat, 'Legacy item', 'шт', 'legacy_imported')"
            ),
            {"cat": cat},
        )

    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        with pytest.raises(DBAPIError) as failure:
            _call_orchestrator(
                connection,
                user_id=user_id,
                payload=_card_payload(
                    cat, point_id, expected_version=1, name="Changed"
                ),
            )
    assert "legacy_imported" in str(failure.value)

    with admin_engine.connect() as connection:
        card = connection.execute(
            text("SELECT name, version, updated_by FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert card == ("Legacy item", 1, None)
    assert _cat_counts(admin_engine, cat) == {
        "catalog": 1,
        "prices": 0,
        "audit": 0,
        "outbox": 0,
    }


def test_append_sale_price_rejects_legacy_directly(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    """Прямой вызов цены (не через оркестратор) тоже отклоняет legacy.

    Функция `SECURITY DEFINER` выполняет вызов от имени `app_pricing_owner`;
    `app_api` получает `EXECUTE` только на время теста.
    """
    cat = "CAT-FN-LEGACY-PRICE"
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.catalog_items "
                "(cat, name, unit, status) "
                "VALUES (:cat, 'Legacy price item', 'шт', 'legacy_imported')"
            ),
            {"cat": cat},
        )
        connection.execute(
            text(
                "INSERT INTO pricing.sale_prices "
                "(cat, point_id, value, source) "
                "VALUES (:cat, :point_id, 999, 'legacy')"
            ),
            {"cat": cat, "point_id": point_id},
        )

    with admin_engine.begin() as connection:
        connection.execute(
            text(f"GRANT EXECUTE ON FUNCTION {APPEND_PRICE_SIGNATURE} TO {APP_API_ROLE}")
        )
    try:
        with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
            with pytest.raises(DBAPIError) as failure:
                connection.execute(
                    text(
                        "SELECT pricing.append_sale_price("
                        ":user_id, :cat, :point_id, "
                        "CAST(:channel AS pricing.price_channel), "
                        ":value, :source, NULL)"
                    ),
                    {
                        "user_id": user_id,
                        "cat": cat,
                        "point_id": point_id,
                        "channel": "касса",
                        "value": Decimal("100.00"),
                        "source": "test",
                    },
                )
        assert "legacy_imported" in str(failure.value)
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    f"REVOKE EXECUTE ON FUNCTION {APPEND_PRICE_SIGNATURE} "
                    f"FROM {APP_API_ROLE}"
                )
            )

    with admin_engine.connect() as connection:
        prices = connection.execute(
            text(
                "SELECT value, valid_to FROM pricing.sale_prices WHERE cat = :cat"
            ),
            {"cat": cat},
        ).all()
    assert prices == [(Decimal("999.00"), None)]


@pytest.mark.parametrize("step", ["card", "price", "audit", "outbox"])
def test_orchestrator_rolls_back_on_forced_failure(
    step: str,
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    """Отказ любого шага откатывает все четыре записи."""
    cat = f"CAT-FN-ROLLBACK-{step}"
    failure_ddl = {
        "price": (
            "REVOKE INSERT ON TABLE pricing.sale_prices FROM app_pricing_owner",
            "GRANT INSERT ON TABLE pricing.sale_prices TO app_pricing_owner",
        ),
        "audit": (
            "REVOKE INSERT ON TABLE audit.change_log FROM app_audit_owner",
            "GRANT INSERT ON TABLE audit.change_log TO app_audit_owner",
        ),
        "outbox": (
            "REVOKE INSERT ON TABLE integration.outbox FROM app_integration_owner",
            "GRANT INSERT ON TABLE integration.outbox TO app_integration_owner",
        ),
    }
    if step in failure_ddl:
        revoke, restore = failure_ddl[step]
        with admin_engine.begin() as connection:
            connection.execute(text(revoke))
        try:
            with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
                with pytest.raises(DBAPIError):
                    _call_orchestrator(
                        connection,
                        user_id=user_id,
                        payload=_card_payload(cat, point_id),
                    )
        finally:
            with admin_engine.begin() as connection:
                connection.execute(text(restore))
    else:
        # Отказ шага карточки: обновление несуществующей карточки.
        with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
            with pytest.raises(DBAPIError):
                _call_orchestrator(
                    connection,
                    user_id=user_id,
                    payload=_card_payload(
                        cat, point_id, expected_version=1
                    ),
                )

    assert _cat_counts(admin_engine, cat) == {
        "catalog": 0,
        "prices": 0,
        "audit": 0,
        "outbox": 0,
    }


def test_function_owner_is_owner_role_and_public_revoked(
    admin_engine: Engine,
) -> None:
    with admin_engine.connect() as connection:
        owners = {
            f"{schema}.{name}": owner
            for schema, name, owner in connection.execute(
                text(
                    "SELECT n.nspname, p.proname, pg_get_userbyid(p.proowner) "
                    "FROM pg_proc AS p "
                    "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
                    "WHERE (n.nspname, p.proname) IN ("
                    "('core', 'save_catalog_item'),"
                    "('core', 'save_catalog_change'),"
                    "('pricing', 'append_sale_price'),"
                    "('audit', 'append_change'),"
                    "('integration', 'enqueue_outbox'))"
                )
            )
        }
        assert owners == {name: owner for name, (_, owner) in FUNCTIONS.items()}

        for name, (signature, _) in FUNCTIONS.items():
            public_execute = connection.execute(
                text(
                    "SELECT count(*) FROM pg_proc AS p "
                    "CROSS JOIN LATERAL aclexplode("
                    "coalesce(p.proacl, acldefault('f', p.proowner))) AS acl "
                    "WHERE p.oid = CAST(:signature AS regprocedure) "
                    "AND acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'"
                ),
                {"signature": signature},
            ).scalar_one()
            assert public_execute == 0, name

        assert connection.execute(
            text(
                "SELECT has_function_privilege('app_api', "
                "'core.save_catalog_change(core.catalog_change_input, bigint)', "
                "'EXECUTE')"
            )
        ).scalar() is True

        for signature in INTERNAL_FUNCTIONS:
            assert connection.execute(
                text(
                    "SELECT has_function_privilege('app_api', "
                    "CAST(:signature AS regprocedure), 'EXECUTE')"
                ),
                {"signature": FUNCTIONS[signature][0]},
            ).scalar() is False, signature

        for signature in (
            "pricing.append_sale_price",
            "audit.append_change",
            "integration.enqueue_outbox",
        ):
            assert connection.execute(
                text(
                    "SELECT has_function_privilege('app_core_owner', "
                    "CAST(:signature AS regprocedure), 'EXECUTE')"
                ),
                {"signature": FUNCTIONS[signature][0]},
            ).scalar() is True, signature

        for schema in ("pricing", "integration", "audit"):
            assert connection.execute(
                text("SELECT has_schema_privilege('app_core_owner', :schema, 'USAGE')"),
                {"schema": schema},
            ).scalar() is True, schema

        # Узкое чтение `cat` и `status` нужно команде цены для запрета legacy.
        for column in ("cat", "status"):
            assert connection.execute(
                text(
                    "SELECT has_column_privilege('app_pricing_owner', "
                    "'core.catalog_items', :column, 'SELECT')"
                ),
                {"column": column},
            ).scalar() is True, column
        assert connection.execute(
            text(
                "SELECT has_column_privilege('app_pricing_owner', "
                "'core.catalog_items', 'name', 'SELECT')"
            )
        ).scalar() is False

        # Владение owner-ролями не делает их рабочими: LOGIN и CREATE нет.
        for owner in OWNER_ROLES:
            assert connection.execute(
                text("SELECT rolcanlogin FROM pg_roles WHERE rolname = :role"),
                {"role": owner},
            ).scalar() is False
            for schema in ("core", "pricing", "integration", "audit"):
                assert connection.execute(
                    text("SELECT has_schema_privilege(:role, :schema, 'CREATE')"),
                    {"role": owner, "schema": schema},
                ).scalar() is False, (owner, schema)


def test_function_call_rejects_non_app_api_session(
    admin_engine: Engine,
    user_id: int,
    point_id: int,
) -> None:
    """Даже суперпользователь не проходит проверку `session_user`."""
    with admin_engine.connect() as connection:
        assert connection.execute(text("SELECT session_user")).scalar() != APP_API_ROLE
        with pytest.raises(DBAPIError) as failure:
            _call_orchestrator(
                connection,
                user_id=user_id,
                payload=_card_payload("CAT-FN-SESSION", point_id),
            )
    assert "app_api" in str(failure.value)

    assert _cat_counts(admin_engine, "CAT-FN-SESSION") == {
        "catalog": 0,
        "prices": 0,
        "audit": 0,
        "outbox": 0,
    }


def test_migrator_owns_no_slice_functions(admin_engine: Engine) -> None:
    with admin_engine.connect() as connection:
        owned = connection.execute(
            text(
                "SELECT count(*) FROM pg_proc AS p "
                "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
                "WHERE n.nspname IN ('core', 'pricing', 'integration', 'audit') "
                "AND pg_get_userbyid(p.proowner) = :owner"
            ),
            {"owner": MIGRATOR_ROLE},
        ).scalar_one()
    assert owned == 0


def test_upgrade_leaves_membership_set_false(admin_engine: Engine) -> None:
    """После успешной миграции временного `SET TRUE` не остаётся."""
    with admin_engine.connect() as connection:
        for role in OWNER_ROLES:
            assert connection.execute(
                text("SELECT pg_has_role(:migrator, :role, 'SET')"),
                {"migrator": MIGRATOR_ROLE, "role": role},
            ).scalar() is False, role


def test_stuck_set_true_blocks_upgrade(
    admin_engine: Engine,
    migration_settings: MigrationSettings,
) -> None:
    """Застрявшее `SET TRUE` от прошлого сбоя останавливает миграцию."""
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    try:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    f"GRANT {CORE_OWNER} TO {MIGRATOR_ROLE} "
                    "WITH INHERIT FALSE, SET TRUE"
                )
            )
        with pytest.raises(RuntimeError, match=CORE_OWNER):
            command.upgrade(config, "head")
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text(
                    f"GRANT {CORE_OWNER} TO {MIGRATOR_ROLE} "
                    "WITH INHERIT FALSE, SET FALSE"
                )
            )
        command.upgrade(config, "head")
        engine.dispose()

    with admin_engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM public.alembic_version")
        ).scalar() == "0015"
        assert connection.execute(
            text("SELECT pg_has_role(:migrator, :role, 'SET')"),
            {"migrator": MIGRATOR_ROLE, "role": CORE_OWNER},
        ).scalar() is False


def test_duplicate_key_for_another_cat_is_rejected(
    admin_engine: Engine,
    passwords: dict[str, str],
    backup_settings: BackupSettings,
    user_id: int,
    point_id: int,
) -> None:
    """Ключ действия привязан к CAT: чужой CAT — ошибка, не тихий no-op."""
    cat_a = "CAT-FN-KEY-A"
    cat_b = "CAT-FN-KEY-B"

    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_card_payload(
                cat_a, point_id, idempotency_key="create-a"
            ),
        )
        _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_card_payload(
                cat_b, point_id, idempotency_key="create-b"
            ),
        )
        connection.commit()

    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        _call_orchestrator(
            connection,
            user_id=user_id,
            payload=_price_only_payload(
                cat_a, point_id, idempotency_key="shared-key"
            ),
        )
        connection.commit()

    counts_before = _cat_counts(admin_engine, cat_b)
    with connect_as(APP_API_ROLE, passwords, backup_settings) as connection:
        with pytest.raises(DBAPIError, match="another CAT"):
            _call_orchestrator(
                connection,
                user_id=user_id,
                payload=_price_only_payload(
                    cat_b, point_id, idempotency_key="shared-key"
                ),
            )

    # Отказ откатил транзакцию: у B только запись создания.
    assert _cat_counts(admin_engine, cat_b) == counts_before


def test_journal_and_lookup_are_hidden_from_app_api(
    admin_engine: Engine,
) -> None:
    """Журнал ключей и функция чтения недоступны `app_api`, `PUBLIC` отозван."""
    with admin_engine.connect() as connection:
        owner = connection.execute(
            text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class "
                "WHERE oid = 'integration.outbox_action_keys'::regclass"
            )
        ).scalar_one()
        assert owner == CORE_OWNER

        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert connection.execute(
                text(
                    "SELECT has_table_privilege('app_api', "
                    "'integration.outbox_action_keys', :privilege)"
                ),
                {"privilege": privilege},
            ).scalar() is False, privilege

        public_table = connection.execute(
            text(
                "SELECT count(*) FROM pg_class AS c "
                "CROSS JOIN LATERAL aclexplode("
                "coalesce(c.relacl, acldefault('r', c.relowner))) AS acl "
                "WHERE c.oid = 'integration.outbox_action_keys'::regclass "
                "AND acl.grantee = 0"
            )
        ).scalar_one()
        assert public_table == 0

        assert connection.execute(
            text(
                "SELECT has_function_privilege('app_api', "
                "'integration.outbox_id_by_key(text)', 'EXECUTE')"
            )
        ).scalar() is False

        public_function = connection.execute(
            text(
                "SELECT count(*) FROM pg_proc AS p "
                "CROSS JOIN LATERAL aclexplode("
                "coalesce(p.proacl, acldefault('f', p.proowner))) AS acl "
                "WHERE p.oid = 'integration.outbox_id_by_key(text)'"
                "::regprocedure "
                "AND acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'"
            )
        ).scalar_one()
        assert public_function == 0
