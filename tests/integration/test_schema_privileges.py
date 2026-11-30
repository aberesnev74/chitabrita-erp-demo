"""Минимальные права PostgreSQL: роли, схемы и пароли (Task 6).

Тесты идут на тестовой базе в контейнере. Основные пароли читаются из
окружения (те же переменные, что у провижининга); специальный пароль
генерируется на прогон и живёт только в памяти теста. В журнал, stdout и
stderr значения паролей не попадают.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from ops.scripts.provision_roles import (
    APP_API_ROLE,
    APP_ROLE_SCHEMAS,
    LOGIN_ROLES,
    MIGRATOR_ROLE,
    OWNER_ROLE_SCHEMAS,
    PASSWORD_ROLES,
    ROLE_NAMES,
    grant_table_privileges,
    load_passwords_from_environment,
    provision_roles,
)
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ProgrammingError

from chitabrita_erp.config import AppSettings, BackupSettings, MigrationSettings
from chitabrita_erp.db import build_app_engines, create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ROLES_TEMPLATE = PROJECT_ROOT / "ops" / "sql" / "roles.sql.template"


def _alembic_config(engine: Engine) -> Config:
    """Конфигурация Alembic с готовым движком, как в тестах Task 5."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Чистый цикл миграций: девять схем из Task 5 существуют."""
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
def admin_engine(backup_settings: BackupSettings) -> Iterator[Engine]:
    """Административное подключение из Task 4: только для выдачи прав."""
    engine = create_engine(backup_settings.backup_admin_database_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


def _new_special_passwords() -> dict[str, str]:
    """Пароль с кавычками, обратной косой чертой, процентами и пробелом."""
    marker = "p@ss'\"\\;%_-#$&! "
    return {role: f"{marker}{secrets.token_hex(8)}" for role in PASSWORD_ROLES}


@pytest.fixture
def provisioned(admin_engine: Engine, migrated: Engine) -> dict[str, str]:
    """Роли под паролями из окружения: они же используются в docker-compose."""
    passwords = load_passwords_from_environment()
    provision_roles(admin_engine, passwords)
    return passwords


@pytest.fixture
def provisioned_special(
    admin_engine: Engine, migrated: Engine
) -> Iterator[dict[str, str]]:
    """Специальный пароль только на один тест; затем возвращаются пароли среды."""
    passwords = _new_special_passwords()
    provision_roles(admin_engine, passwords)
    try:
        yield passwords
    finally:
        provision_roles(admin_engine, load_passwords_from_environment())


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
    """Подключиться к тестовой базе под рабочей ролью."""
    engine = create_engine(
        _role_url(role, passwords, backup_settings), pool_pre_ping=True
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def test_role_cannot_create_table_even_in_own_schema(
    provisioned: dict[str, str], backup_settings: BackupSettings
) -> None:
    with connect_as("app_inventory", provisioned, backup_settings) as connection:
        with pytest.raises(ProgrammingError):
            connection.execute(text("CREATE TABLE inventory.violation (id integer)"))


def test_role_cannot_write_foreign_schema(
    provisioned: dict[str, str], backup_settings: BackupSettings
) -> None:
    with connect_as("app_inventory", provisioned, backup_settings) as connection:
        with pytest.raises(ProgrammingError):
            connection.execute(text("CREATE TABLE sales.violation (id integer)"))


def test_role_can_insert_into_granted_table(
    provisioned: dict[str, str],
    admin_engine: Engine,
    backup_settings: BackupSettings,
) -> None:
    with admin_engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS inventory.probe"))
        connection.execute(text("CREATE TABLE inventory.probe (id integer)"))
    grant_table_privileges(
        admin_engine, "inventory", "probe", "app_inventory", ("SELECT", "INSERT")
    )
    with connect_as("app_inventory", provisioned, backup_settings) as connection:
        connection.execute(text("INSERT INTO inventory.probe (id) VALUES (1)"))
        assert connection.execute(text("SELECT count(*) FROM inventory.probe")).scalar() == 1


def test_password_with_special_characters_supported(
    provisioned_special: dict[str, str], backup_settings: BackupSettings
) -> None:
    with connect_as("app_access", provisioned_special, backup_settings) as connection:
        assert connection.execute(text("SELECT 1")).scalar() == 1


def test_app_role_has_usage_but_not_create_on_own_schema(
    provisioned: dict[str, str], admin_engine: Engine
) -> None:
    with admin_engine.connect() as connection:
        usage = connection.execute(
            text("SELECT has_schema_privilege('app_inventory', 'inventory', 'USAGE')")
        ).scalar()
        create = connection.execute(
            text("SELECT has_schema_privilege('app_inventory', 'inventory', 'CREATE')")
        ).scalar()
        foreign = connection.execute(
            text("SELECT has_schema_privilege('app_inventory', 'sales', 'USAGE')")
        ).scalar()
    assert usage is True
    assert create is False
    assert foreign is False


def test_public_cannot_create_in_public_schema(
    provisioned: dict[str, str], admin_engine: Engine
) -> None:
    query = text(
        "SELECT coalesce(bool_or(acl.privilege_type = 'CREATE'), false) "
        "FROM pg_namespace AS ns "
        "CROSS JOIN LATERAL "
        "aclexplode(coalesce(ns.nspacl, acldefault('n', ns.nspowner))) AS acl "
        "WHERE ns.nspname = 'public' AND acl.grantee = 0"
    )
    with admin_engine.connect() as connection:
        assert connection.execute(query).scalar() is False


def test_migrator_keeps_create_on_public(
    provisioned: dict[str, str], admin_engine: Engine
) -> None:
    """Перенос из Task 5: без CREATE на public не создастся alembic_version."""
    with admin_engine.connect() as connection:
        has_create = connection.execute(
            text("SELECT has_schema_privilege(:role, 'public', 'CREATE')"),
            {"role": MIGRATOR_ROLE},
        ).scalar()
        has_usage = connection.execute(
            text("SELECT has_schema_privilege(:role, 'public', 'USAGE')"),
            {"role": MIGRATOR_ROLE},
        ).scalar()
    assert has_create is True
    assert has_usage is True


def test_migrator_can_upgrade_over_existing_version_table(
    provisioned: dict[str, str],
    admin_engine: Engine,
    backup_settings: BackupSettings,
) -> None:
    """Миграции проходят поверх существующей таблицы версий, без её пересоздания.

    Фикстура `migrated` создаёт `public.alembic_version` под erp_migrator.
    Провижининг передаёт владение таблицей мигратору, поэтому `downgrade base`
    (DELETE строк версий) и `upgrade head` (INSERT) работают без DROP TABLE
    самой таблицы версий. Начиная с 0002 откат обязателен: таблицы доступа
    не создаются повторно и требуют чистого состояния.
    """
    with admin_engine.connect() as connection:
        existing = connection.execute(
            text("SELECT to_regclass('public.alembic_version')")
        ).scalar()
    assert existing == "alembic_version"

    engine = create_engine(
        _role_url(MIGRATOR_ROLE, provisioned, backup_settings), pool_pre_ping=True
    )
    try:
        config = _alembic_config(engine)
        # head берётся из каталога ревизий: новые миграции не ломают проверку.
        expected_head = ScriptDirectory.from_config(config).get_current_head()
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        with admin_engine.connect() as connection:
            version = connection.execute(
                text("SELECT version_num FROM public.alembic_version")
            ).scalar()
    finally:
        engine.dispose()
    assert version == expected_head


def test_app_engines_use_working_roles(
    provisioned: dict[str, str], settings: AppSettings
) -> None:
    """Строки подключения приложения ведут под рабочими ролями (C-04)."""
    engines = build_app_engines(settings)
    try:
        with engines.access.connect() as connection:
            assert connection.execute(text("SELECT current_user")).scalar() == "app_access"
            with pytest.raises(ProgrammingError):
                connection.execute(text("CREATE TABLE sales.violation (id integer)"))
        with engines.audit.connect() as connection:
            assert connection.execute(text("SELECT current_user")).scalar() == "app_audit"
    finally:
        engines.access.dispose()
        engines.audit.dispose()


def test_migration_engine_uses_migrator_role(
    provisioned: dict[str, str], migration_settings: MigrationSettings
) -> None:
    engine = create_migration_engine(migration_settings)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT current_user")).scalar() == MIGRATOR_ROLE
    finally:
        engine.dispose()


def test_app_role_cannot_create_temporary_table(
    provisioned: dict[str, str], backup_settings: BackupSettings
) -> None:
    """TEMPORARY отозван у PUBLIC: рабочая роль не создаёт временных таблиц."""
    with connect_as("app_inventory", provisioned, backup_settings) as connection:
        with pytest.raises(ProgrammingError):
            connection.execute(text("CREATE TEMP TABLE temp_violation (id integer)"))


def test_provisioning_does_not_log_or_print_passwords(
    admin_engine: Engine,
    migrated: Engine,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    passwords = _new_special_passwords()
    try:
        with caplog.at_level(logging.DEBUG):
            provision_roles(admin_engine, passwords)
        captured = capsys.readouterr()
        output = caplog.text + captured.out + captured.err
        for password in passwords.values():
            assert password not in output
    finally:
        # Вернуть пароли среды: следующие тесты и docker-compose ждут их.
        provision_roles(admin_engine, load_passwords_from_environment())


def test_roles_template_lists_all_roles_without_password_text() -> None:
    template = ROLES_TEMPLATE.read_text(encoding="utf-8")
    login = set(re.findall(r"CREATE ROLE (\w+) LOGIN;", template))
    nologin = set(re.findall(r"CREATE ROLE (\w+) NOLOGIN;", template))
    assert login == set(LOGIN_ROLES)
    assert nologin == set(OWNER_ROLE_SCHEMAS)
    assert "PASSWORD" not in template.upper()


def test_provision_requires_password_for_every_role(
    admin_engine: Engine, migrated: Engine
) -> None:
    with pytest.raises(ValueError):
        provision_roles(admin_engine, {PASSWORD_ROLES[0]: "only-one-role"})


def test_grant_rejects_unknown_privilege(admin_engine: Engine) -> None:
    with pytest.raises(ValueError):
        grant_table_privileges(
            admin_engine,
            "inventory",
            "probe",
            "app_inventory",
            ("SELECT; DROP TABLE inventory.probe",),
        )


def test_app_roles_and_migrator_are_the_expected_set() -> None:
    assert set(ROLE_NAMES) == {
        MIGRATOR_ROLE,
        *APP_ROLE_SCHEMAS,
        APP_API_ROLE,
        *OWNER_ROLE_SCHEMAS,
    }
    assert len(APP_ROLE_SCHEMAS) == 9
    assert len(OWNER_ROLE_SCHEMAS) == 4


def test_login_roles_have_login_and_owners_do_not(
    provisioned: dict[str, str], admin_engine: Engine
) -> None:
    with admin_engine.connect() as connection:
        rows = connection.execute(
            text("SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname::text = ANY(:names)"),
            {"names": list(ROLE_NAMES)},
        ).all()
    login = {row[0] for row in rows if row[1]}
    assert login == set(LOGIN_ROLES)
    assert {row[0] for row in rows} - login == set(OWNER_ROLE_SCHEMAS)
