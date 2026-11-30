"""Права первого среза: app_api, владельцы домена и неизменяемый журнал.

Проверяется матрица из проекта: `app_api` не имеет прямого DML, владельцы
домена получают права только в своей схеме, `audit.change_log` доступен
владельцу только на чтение и вставку, старая роль `app_audit` не может
менять журнал. Провижининг идемпотентен.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from ops.scripts.provision_roles import (
    APP_API_ROLE,
    APP_ROLE_SCHEMAS,
    MIGRATOR_ROLE,
    OWNER_ROLE_SCHEMAS,
    ROLE_NAMES,
    TABLE_PRIVILEGES,
    load_passwords_from_environment,
    provision_roles,
)
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ProgrammingError

from chitabrita_erp.catalog.views import list_catalog
from chitabrita_erp.config import BackupSettings, MigrationSettings
from chitabrita_erp.db import create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OWNER_ROLE_BY_SCHEMA = {schema: role for role, schema in OWNER_ROLE_SCHEMAS.items()}

SLICE_SCHEMAS: tuple[str, ...] = ("core", "pricing", "integration", "audit")
SLICE_BASE_TABLES: tuple[str, ...] = (
    "core.points",
    "core.item_groups",
    "core.catalog_items",
    "core.item_aliases",
    "core.external_item_map",
    "core.external_group_map",
    "pricing.sale_prices",
    "integration.evotor_mappings",
    "integration.outbox",
    "integration.outbox_action_keys",
    "audit.worker_heartbeat",
    "audit.backup_control",
    "audit.change_log",
)
DML_PRIVILEGES: tuple[str, ...] = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")

# Представления первого среза и их владельцы. `app_api` читает только их.
SLICE_VIEWS: tuple[tuple[str, str, str], ...] = (
    ("core", "catalog_list", "app_core_owner"),
    ("core", "catalog_edit", "app_core_owner"),
    ("core", "group_list", "app_core_owner"),
    ("core", "point_list", "app_core_owner"),
    ("pricing", "price_current", "app_pricing_owner"),
    ("audit", "change_history", "app_audit_owner"),
    ("integration", "outbox_status", "app_integration_owner"),
)

EXPECTED_VIEW_COLUMNS: dict[tuple[str, str], set[str]] = {
    ("core", "catalog_list"): {
        "id",
        "cat",
        "name",
        "type",
        "group_id",
        "group_name",
        "unit",
        "status",
        "draft",
        "sellable",
        "stock_mode",
        "tax",
        "measure_name",
        "version",
        "created_at",
        "updated_at",
    },
    ("core", "group_list"): {
        "id",
        "code",
        "name",
        "parent_id",
        "is_active",
        "created_at",
        "updated_at",
    },
    ("core", "catalog_edit"): {
        "cat",
        "name",
        "type",
        "group_id",
        "unit",
        "status",
        "draft",
        "sellable",
        "stock_mode",
        "cost_price",
        "tax",
        "measure_name",
        "version",
    },
    ("core", "point_list"): {
        "id",
        "code",
        "name",
        "is_active",
        "created_at",
        "updated_at",
    },
    ("pricing", "price_current"): {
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
        "is_unusual",
    },
    ("audit", "change_history"): {
        "id",
        "occurred_at",
        "user_id",
        "action",
        "entity_schema",
        "entity_table",
        "entity_key",
        "reason",
        "old_value",
        "new_value",
    },
    ("integration", "outbox_status"): {
        "id",
        "cat",
        "point_id",
        "store_id",
        "change_type",
        "payload_version",
        "state",
        "attempts",
        "next_attempt_at",
        "external_id",
        "response_code",
        "error_message",
        "created_at",
        "finished_at",
        "updated_at",
    },
}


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
def provisioned(admin_engine: Engine) -> dict[str, str]:
    """Роли созданы до миграций — документированный порядок.

    На чистой базе схем ещё нет, поэтому права на схемы и таблицы обязаны
    появиться из миграций, без повторного провижининга.
    """
    passwords = load_passwords_from_environment()
    provision_roles(admin_engine, passwords)
    return passwords


@pytest.fixture(scope="module")
def migrated(
    provisioned: dict[str, str], migration_settings: MigrationSettings
) -> Iterator[Engine]:
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")
        engine.dispose()


def _role_url(
    role: str, passwords: dict[str, str], backup_settings: BackupSettings
) -> URL:
    return make_url(backup_settings.backup_admin_database_url).set(
        username=role, password=passwords[role]
    )


@contextmanager
def connect_as(
    role: str, passwords: dict[str, str], backup_settings: BackupSettings
) -> Iterator[Connection]:
    engine = create_engine(
        _role_url(role, passwords, backup_settings), pool_pre_ping=True
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def test_owner_roles_have_no_login(
    provisioned: dict[str, str], admin_engine: Engine
) -> None:
    with admin_engine.connect() as connection:
        rows = connection.execute(
            text("SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname::text = ANY(:names)"),
            {"names": list(OWNER_ROLE_SCHEMAS)},
        ).all()
    assert {row[0] for row in rows} == set(OWNER_ROLE_SCHEMAS)
    assert all(row[1] is False for row in rows)


def test_owner_roles_have_dml_only_in_their_domain(
    provisioned: dict[str, str], admin_engine: Engine, migrated: Engine
) -> None:
    checks = {
        "core": ("core.catalog_items", "core.points"),
        "pricing": ("pricing.sale_prices",),
        "integration": ("integration.outbox", "integration.evotor_mappings"),
    }
    with admin_engine.connect() as connection:
        for schema, tables in checks.items():
            owner = OWNER_ROLE_BY_SCHEMA[schema]
            for table in tables:
                for privilege in TABLE_PRIVILEGES:
                    assert connection.execute(
                        text("SELECT has_table_privilege(:role, :table, :privilege)"),
                        {"role": owner, "table": table, "privilege": privilege},
                    ).scalar() is True, (owner, table, privilege)
        # Чужая схема: владелец core не получает DML на цены.
        assert connection.execute(
            text("SELECT has_table_privilege('app_core_owner', 'pricing.sale_prices', 'SELECT')")
        ).scalar() is False
        assert connection.execute(
            text("SELECT has_table_privilege('app_pricing_owner', 'core.catalog_items', 'UPDATE')")
        ).scalar() is False


def test_change_log_owner_can_only_read_and_insert(
    provisioned: dict[str, str], admin_engine: Engine, migrated: Engine
) -> None:
    with admin_engine.connect() as connection:
        privileges = {
            privilege: connection.execute(
                text("SELECT has_table_privilege('app_audit_owner', 'audit.change_log', :privilege)"),
                {"privilege": privilege},
            ).scalar()
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
        }
    assert privileges["SELECT"] is True
    assert privileges["INSERT"] is True
    assert privileges["UPDATE"] is False
    assert privileges["DELETE"] is False


def test_app_audit_cannot_update_or_delete_change_log(
    provisioned: dict[str, str],
    admin_engine: Engine,
    migrated: Engine,
    backup_settings: BackupSettings,
) -> None:
    user_name = "slice-privilege-test"
    with admin_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM access.users WHERE name = :name"),
            {"name": user_name},
        )
        user_id = connection.execute(
            text(
                "INSERT INTO access.users (name, password_hash) "
                "VALUES (:name, 'test-hash') RETURNING id"
            ),
            {"name": user_name},
        ).scalar_one()
        log_id = connection.execute(
            text(
                "INSERT INTO audit.change_log "
                "(user_id, action, entity_schema, entity_table, entity_key) "
                "VALUES (:user_id, 'test', 'core', 'catalog_items', "
                "'CAT-9001') RETURNING id"
            ),
            {"user_id": user_id},
        ).scalar_one()
    try:
        statements = (
            "UPDATE audit.change_log SET action = 'changed' WHERE id = :id",
            "DELETE FROM audit.change_log WHERE id = :id",
        )
        for statement in statements:
            with connect_as("app_audit", provisioned, backup_settings) as connection:
                with pytest.raises(ProgrammingError):
                    connection.execute(text(statement), {"id": log_id})
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM audit.change_log WHERE id = :id"), {"id": log_id}
            )
            connection.execute(
                text("DELETE FROM access.users WHERE id = :id"), {"id": user_id}
            )


def test_app_api_has_usage_but_no_table_privileges(
    provisioned: dict[str, str],
    admin_engine: Engine,
    migrated: Engine,
    backup_settings: BackupSettings,
) -> None:
    with admin_engine.connect() as connection:
        for schema in ("core", "pricing", "integration", "audit"):
            assert connection.execute(
                text("SELECT has_schema_privilege(:role, :schema, 'USAGE')"),
                {"role": APP_API_ROLE, "schema": schema},
            ).scalar() is True
            assert connection.execute(
                text("SELECT has_schema_privilege(:role, :schema, 'CREATE')"),
                {"role": APP_API_ROLE, "schema": schema},
            ).scalar() is False
        for table in (
            "core.catalog_items",
            "pricing.sale_prices",
            "integration.outbox",
            "audit.change_log",
        ):
            assert connection.execute(
                text("SELECT has_table_privilege(:role, :table, 'SELECT')"),
                {"role": APP_API_ROLE, "table": table},
            ).scalar() is False

    for statement in (
        "SELECT count(*) FROM core.catalog_items",
        "INSERT INTO core.points (code, name) VALUES ('x', 'x')",
    ):
        with connect_as(APP_API_ROLE, provisioned, backup_settings) as connection:
            with pytest.raises(ProgrammingError):
                connection.execute(text(statement))


def test_owner_roles_have_no_create_after_migrations(
    admin_engine: Engine, migrated: Engine
) -> None:
    """Owner-роли работают без CREATE: он нужен только шагу передачи владения."""
    with admin_engine.connect() as connection:
        for owner_role in OWNER_ROLE_SCHEMAS:
            for schema in SLICE_SCHEMAS:
                assert connection.execute(
                    text("SELECT has_schema_privilege(:role, :schema, 'CREATE')"),
                    {"role": owner_role, "schema": schema},
                ).scalar() is False, (owner_role, schema)


def test_owner_roles_have_usage_on_slice_schemas_and_access(
    admin_engine: Engine, migrated: Engine
) -> None:
    """Права 0009 существуют сразу после миграций, без повторного провижининга."""
    with admin_engine.connect() as connection:
        for owner_role in OWNER_ROLE_SCHEMAS:
            for schema in SLICE_SCHEMAS:
                assert connection.execute(
                    text("SELECT has_schema_privilege(:role, :schema, 'USAGE')"),
                    {"role": owner_role, "schema": schema},
                ).scalar() is True, (owner_role, schema)
            for table in ("access.roles", "access.user_roles"):
                assert connection.execute(
                    text("SELECT has_table_privilege(:role, :table, 'SELECT')"),
                    {"role": owner_role, "table": table},
                ).scalar() is True, (owner_role, table)


def test_migrator_owns_no_slice_functions(
    admin_engine: Engine, migrated: Engine
) -> None:
    """Функции среза будут принадлежать owner-ролям, не мигратору."""
    query = text(
        "SELECT count(*) FROM pg_proc AS p "
        "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
        "WHERE n.nspname = ANY(:schemas) AND pg_get_userbyid(p.proowner) = :owner"
    )
    with admin_engine.connect() as connection:
        assert connection.execute(
            query, {"schemas": list(SLICE_SCHEMAS), "owner": MIGRATOR_ROLE}
        ).scalar() == 0


def test_app_audit_has_no_privileges_on_change_log(
    admin_engine: Engine, migrated: Engine
) -> None:
    with admin_engine.connect() as connection:
        for privilege in (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        ):
            assert connection.execute(
                text(
                    "SELECT has_table_privilege('app_audit', "
                    "'audit.change_log', :privilege)"
                ),
                {"privilege": privilege},
            ).scalar() is False, privilege


def test_app_api_has_no_dml_on_slice_base_tables(
    admin_engine: Engine, migrated: Engine
) -> None:
    with admin_engine.connect() as connection:
        for table in SLICE_BASE_TABLES:
            for privilege in DML_PRIVILEGES:
                assert connection.execute(
                    text("SELECT has_table_privilege(:role, :table, :privilege)"),
                    {"role": APP_API_ROLE, "table": table, "privilege": privilege},
                ).scalar() is False, (table, privilege)


def test_journal_is_closed_after_provisioning(
    admin_engine: Engine,
    provisioned: dict[str, str],
    migrated: Engine,
) -> None:
    """После повторного провижининга журнал закрыт для доменных ролей."""
    provision_roles(admin_engine, provisioned)
    with admin_engine.connect() as connection:
        owner = connection.execute(
            text(
                "SELECT pg_get_userbyid(relowner) FROM pg_class "
                "WHERE oid = 'integration.outbox_action_keys'::regclass"
            )
        ).scalar_one()
        assert owner == "app_core_owner"

        for role in ("app_api", "app_integration_owner", "app_integration"):
            for privilege in DML_PRIVILEGES:
                assert connection.execute(
                    text("SELECT has_table_privilege(:role, :table, :privilege)"),
                    {
                        "role": role,
                        "table": "integration.outbox_action_keys",
                        "privilege": privilege,
                    },
                ).scalar() is False, (role, privilege)

        assert connection.execute(
            text(
                "SELECT has_table_privilege(:role, :table, 'SELECT')"
            ),
            {"role": MIGRATOR_ROLE, "table": "integration.outbox_action_keys"},
        ).scalar() is True
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            assert connection.execute(
                text("SELECT has_table_privilege(:role, :table, :privilege)"),
                {
                    "role": MIGRATOR_ROLE,
                    "table": "integration.outbox_action_keys",
                    "privilege": privilege,
                },
            ).scalar() is False, privilege

        public = connection.execute(
            text(
                "SELECT count(*) FROM pg_class AS c "
                "CROSS JOIN LATERAL aclexplode("
                "coalesce(c.relacl, acldefault('r', c.relowner))) AS acl "
                "WHERE c.oid = 'integration.outbox_action_keys'::regclass "
                "AND acl.grantee = 0"
            )
        ).scalar_one()
        assert public == 0


def test_slice_views_exist_with_exact_allowed_columns(
    admin_engine: Engine, migrated: Engine
) -> None:
    """Набор колонок каждого представления совпадает с разрешённым.

    Равенство, а не подмножество: лишняя колонка (например, `payload` в
    очереди или автор карточки в каталоге) должна ломать тест.
    """
    with admin_engine.connect() as connection:
        for (schema, view), expected in EXPECTED_VIEW_COLUMNS.items():
            columns = set(
                connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = :schema AND table_name = :view"
                    ),
                    {"schema": schema, "view": view},
                ).scalars()
            )
            assert expected == columns, (
                schema,
                view,
                "missing",
                expected - columns,
                "extra",
                columns - expected,
            )


def test_slice_views_are_owned_by_domain_owners(
    admin_engine: Engine, migrated: Engine
) -> None:
    """Владение представлениями у owner-ролей, не у мигратора."""
    query = text(
        "SELECT pg_get_userbyid(c.relowner) FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relname = :view AND c.relkind = 'v'"
    )
    with admin_engine.connect() as connection:
        for schema, view, expected_owner in SLICE_VIEWS:
            owner = connection.execute(
                query, {"schema": schema, "view": view}
            ).scalar()
            assert owner == expected_owner, (schema, view)
            assert owner != MIGRATOR_ROLE, (schema, view)


def test_app_api_has_select_on_slice_views_and_no_dml(
    admin_engine: Engine, migrated: Engine
) -> None:
    """`app_api` читает представления и не может их менять."""
    with admin_engine.connect() as connection:
        for schema, view, _ in SLICE_VIEWS:
            qualified = schema + "." + view
            for privilege in DML_PRIVILEGES:
                granted = connection.execute(
                    text("SELECT has_table_privilege(:role, :table, :privilege)"),
                    {
                        "role": APP_API_ROLE,
                        "table": qualified,
                        "privilege": privilege,
                    },
                ).scalar()
                expected = privilege == "SELECT"
                assert granted is expected, (qualified, privilege)


def test_app_api_can_select_slice_views_but_not_base_tables(
    provisioned: dict[str, str],
    migrated: Engine,
    backup_settings: BackupSettings,
) -> None:
    """Реальное чтение: представления доступны, базовые таблицы — нет."""
    with connect_as(APP_API_ROLE, provisioned, backup_settings) as connection:
        for schema, view, _ in SLICE_VIEWS:
            statement = "SELECT * FROM " + schema + "." + view + " LIMIT 0"
            assert connection.execute(text(statement)).all() == []

    for table in ("core.catalog_items", "pricing.sale_prices", "audit.change_log"):
        with connect_as(APP_API_ROLE, provisioned, backup_settings) as connection:
            with pytest.raises(ProgrammingError):
                connection.execute(text("SELECT * FROM " + table + " LIMIT 0"))


def test_catalog_list_query_reads_view_as_app_api(
    provisioned: dict[str, str],
    admin_engine: Engine,
    migrated: Engine,
    backup_settings: BackupSettings,
) -> None:
    """Настоящий запрос списка идёт через представление под ролью `app_api`."""
    group_code = "view-test-group"
    cat = "CAT-VIEW-TEST"
    with admin_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM core.catalog_items WHERE cat = :cat"), {"cat": cat}
        )
        connection.execute(
            text("DELETE FROM core.item_groups WHERE code = :code"),
            {"code": group_code},
        )
        group_id = connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES (:code, 'Группа просмотра') RETURNING id"
            ),
            {"code": group_code},
        ).scalar_one()
        connection.execute(
            text(
                "INSERT INTO core.catalog_items "
                "(cat, name, group_id, unit, status, sellable) "
                "VALUES (:cat, 'Хлеб для просмотра', :group_id, 'шт', "
                "'legacy_imported', true)"
            ),
            {"cat": cat, "group_id": group_id},
        )
    try:
        with connect_as(APP_API_ROLE, provisioned, backup_settings) as connection:
            page = list_catalog(
                connection,
                search="просмотра",
                group_id=int(group_id),
                status="legacy_imported",
            )
            assert page.total == 1
            assert page.items[0].cat == cat
            assert page.items[0].group_name == "Группа просмотра"

            empty = list_catalog(connection, search="нет-такой-позиции")
            assert empty.total == 0
            assert empty.items == []
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM core.catalog_items WHERE cat = :cat"), {"cat": cat}
            )
            connection.execute(
                text("DELETE FROM core.item_groups WHERE code = :code"),
                {"code": group_code},
            )


def test_public_has_no_privileges_on_slice_views(
    admin_engine: Engine, migrated: Engine
) -> None:
    """`PUBLIC` не получает прав на представления."""
    query = text(
        "SELECT count(*) FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL "
        "aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) AS acl "
        "WHERE n.nspname = ANY(:schemas) AND c.relkind = 'v' "
        "AND acl.grantee = 0"
    )
    with admin_engine.connect() as connection:
        assert connection.execute(
            query, {"schemas": [schema for schema, _, _ in SLICE_VIEWS]}
        ).scalar() == 0


def test_public_has_no_schema_table_or_sequence_acls(
    admin_engine: Engine, migrated: Engine
) -> None:
    queries = {
        "schema": (
            "SELECT count(*) FROM pg_namespace AS n "
            "CROSS JOIN LATERAL "
            "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) AS acl "
            "WHERE n.nspname = ANY(:schemas) AND acl.grantee = 0"
        ),
        "table": (
            "SELECT count(*) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL "
            "aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) AS acl "
            "WHERE n.nspname = ANY(:schemas) AND c.relkind IN ('r', 'p') "
            "AND acl.grantee = 0"
        ),
        "sequence": (
            "SELECT count(*) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL "
            "aclexplode(coalesce(c.relacl, acldefault('S', c.relowner))) AS acl "
            "WHERE n.nspname = ANY(:schemas) AND c.relkind = 'S' "
            "AND acl.grantee = 0"
        ),
    }
    with admin_engine.connect() as connection:
        for name, query in queries.items():
            assert connection.execute(
                text(query), {"schemas": list(SLICE_SCHEMAS)}
            ).scalar() == 0, name


def test_provisioning_keeps_grants_on_views(
    provisioned: dict[str, str],
    admin_engine: Engine,
    migrated: Engine,
    backup_settings: BackupSettings,
) -> None:
    """Повторный провижининг не снимает SELECT с представлений app_api."""
    with migrated.begin() as connection:
        connection.execute(
            text("CREATE VIEW core.slice_placeholder_view AS SELECT 1 AS value")
        )
        connection.execute(
            text("GRANT SELECT ON core.slice_placeholder_view TO app_api")
        )
    try:
        provision_roles(admin_engine, provisioned)
        with connect_as(APP_API_ROLE, provisioned, backup_settings) as connection:
            assert connection.execute(
                text("SELECT value FROM core.slice_placeholder_view")
            ).scalar() == 1
    finally:
        with migrated.begin() as connection:
            connection.execute(text("DROP VIEW IF EXISTS core.slice_placeholder_view"))


def test_provisioning_is_idempotent(
    admin_engine: Engine, migrated: Engine
) -> None:
    passwords = load_passwords_from_environment()
    queries = {
        "roles": (
            "SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
            "rolreplication, rolbypassrls FROM pg_roles "
            "WHERE rolname::text = ANY(:names) ORDER BY rolname"
        ),
        "membership": (
            "SELECT r.rolname, am.inherit_option, am.set_option "
            "FROM pg_auth_members AS am "
            "JOIN pg_roles AS r ON r.oid = am.roleid "
            "JOIN pg_roles AS m ON m.oid = am.member "
            "WHERE m.rolname = :member ORDER BY r.rolname"
        ),
        "privileges": (
            "SELECT has_table_privilege('app_core_owner', 'core.catalog_items', 'UPDATE'), "
            "has_table_privilege('app_audit_owner', 'audit.change_log', 'UPDATE'), "
            "has_table_privilege('app_api', 'core.catalog_items', 'SELECT'), "
            "has_schema_privilege('app_api', 'pricing', 'USAGE')"
        ),
    }

    def snapshot() -> dict[str, list[tuple[object, ...]]]:
        with admin_engine.connect() as connection:
            return {
                name: [
                    tuple(row)
                    for row in connection.execute(
                        text(query),
                        (
                            {"names": list(ROLE_NAMES)}
                            if name == "roles"
                            else {"member": MIGRATOR_ROLE}
                            if name == "membership"
                            else {}
                        ),
                    )
                ]
                for name, query in queries.items()
            }

    provision_roles(admin_engine, passwords)
    first = snapshot()
    provision_roles(admin_engine, passwords)
    assert snapshot() == first

    roles = {row[0]: row[1] for row in first["roles"]}
    assert roles[MIGRATOR_ROLE] is True
    for owner in OWNER_ROLE_SCHEMAS:
        assert roles[owner] is False
    assert first["membership"]
    assert all(row[1] is False and row[2] is False for row in first["membership"])
    assert first["privileges"] == [(True, False, False, True)]


def test_app_api_is_not_in_the_legacy_schema_roles() -> None:
    assert APP_API_ROLE not in APP_ROLE_SCHEMAS
