"""Безопасная выдача ролей PostgreSQL для R0-local (Task 6).

Рабочие роли создаются с ``LOGIN`` и без пароля в тексте: пароли приходят
аргументом, подставляются через ``psycopg.sql.Literal``, имена ролей и
объектов — через ``psycopg.sql.Identifier``. Строковая подстановка имён и
паролей не используется, SQL с паролем не печатается и не попадает в
сообщения об ошибках. Владельцы домена создаются без ``LOGIN``.

Права:

- ``erp_migrator`` — только миграции; получает ``USAGE`` и ``CREATE`` на
  ``public`` (иначе Alembic не создаст ``alembic_version``) и ``CREATE`` на
  базу, чтобы создавать схемы; если таблица версий и схемы уже созданы прежним
  владельцем, их владение передаётся мигратору, чтобы ``upgrade`` шёл поверх
  существующей ``alembic_version`` без пересоздания; журнал ключей действий
  читает только для сверки копии (``SELECT``);
- рабочие роли ``app_*`` — ``USAGE`` только на свою схему, без ``CREATE``
  даже в своей схеме; права на конкретные таблицы выдаёт отдельная функция
  ``grant_table_privileges``;
- ``app_api`` — ``USAGE`` только на схемы первого среза и без прав на таблицы
  и последовательности: запись идёт через ``SECURITY DEFINER``-команды,
  чтение — через представления;
- владельцы домена ``*_owner`` — ``NOLOGIN``, ``USAGE`` на четыре схемы среза
  и DML только в своей схеме; ``audit.change_log`` получает только ``SELECT``
  и ``INSERT``; ``integration.outbox_action_keys`` закрыт для
  ``app_integration_owner`` и ``app_integration``. Членство ``erp_migrator``
  в owner-ролях выдаётся ``INHERIT FALSE, SET FALSE``: передача владения
  функциями — отдельный шаг 0010;
- ``CREATE`` и ``TEMPORARY`` отзываются у ``PUBLIC``: эти права позволяли бы
  обходить разграничение через чужие или временные объекты.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

import psycopg
from psycopg import sql
from sqlalchemy import Connection, Engine, create_engine, text

MIGRATOR_ROLE = "erp_migrator"

# Рабочая роль первого среза: одно подключение без прямого DML на таблицы.
APP_API_ROLE = "app_api"

# Рабочая роль приложения -> её схема. Девять ролей, по одной на схему.
APP_ROLE_SCHEMAS: dict[str, str] = {
    "app_core": "core",
    "app_recipes": "recipes",
    "app_pricing": "pricing",
    "app_inventory": "inventory",
    "app_sales": "sales",
    "app_integration": "integration",
    "app_production": "production",
    "app_access": "access",
    "app_audit": "audit",
}

# Владелец домена без LOGIN -> его схема. Отвечает за таблицы и функции
# своего домена; DML на чужие схемы не получает, только USAGE.
OWNER_ROLE_SCHEMAS: dict[str, str] = {
    "app_core_owner": "core",
    "app_pricing_owner": "pricing",
    "app_integration_owner": "integration",
    "app_audit_owner": "audit",
}

# Схемы, которые читает API первого среза.
API_SCHEMAS: tuple[str, ...] = ("core", "pricing", "integration", "audit")

# Роли с LOGIN и паролем. Владельцы домена в этот набор не входят.
LOGIN_ROLES: tuple[str, ...] = (
    MIGRATOR_ROLE,
    *APP_ROLE_SCHEMAS,
    APP_API_ROLE,
)

# Полный набор ролей, включая владельцев домена без LOGIN.
ROLE_NAMES: tuple[str, ...] = (*LOGIN_ROLES, *OWNER_ROLE_SCHEMAS)

# Пароли нужны только ролям с LOGIN.
PASSWORD_ROLES: tuple[str, ...] = LOGIN_ROLES

# Полные права домена на таблицы. Исключение — audit.change_log: владельцу
# домена выдаётся только SELECT и INSERT.
TABLE_PRIVILEGES: tuple[str, ...] = ("SELECT", "INSERT", "UPDATE", "DELETE")
INSERT_ONLY_TABLES: frozenset[tuple[str, str]] = frozenset({("audit", "change_log")})

# Таблицы, закрытые для доменных ролей. Журнал ключей действий принадлежит
# `app_core_owner` и доступен только через оркестратор; `app_integration_owner`
# и `app_integration` не получают ни чтения, ни записи. `erp_migrator` читает
# журнал для сверки копии.
CLOSED_TABLES: frozenset[tuple[str, str]] = frozenset(
    {("integration", "outbox_action_keys")}
)

# Права на таблицы ограничены списком: имена привилегий — не идентификаторы,
# поэтому они проверяются и только затем вставляются в SQL.
ALLOWED_TABLE_PRIVILEGES = frozenset(
    {"SELECT", "INSERT", "UPDATE", "DELETE", "REFERENCES", "TRIGGER", "TRUNCATE"}
)

# Префикс переменных окружения для паролей при запуске из командной строки.
PASSWORD_ENV_PREFIX = "ERP_ROLE_PASSWORD_"


class RoleProvisioningError(RuntimeError):
    """Ошибка выдачи ролей без текста SQL и без пароля."""


def _server_message(exc: psycopg.Error) -> str:
    """Только сообщение сервера: текст запроса с паролем не возвращается."""
    primary = exc.diag.message_primary
    return primary or exc.__class__.__name__


def _apply_statements(
    target: Engine | Connection, statements: Iterable[sql.Composable]
) -> None:
    """Выполнить операторы через драйвер psycopg.

    ``psycopg.sql.Composable`` исполняется курсором psycopg напрямую:
    SQLAlchemy ``text()`` не принимает эти объекты.

    С ``Connection`` операторы идут в транзакции вызывающего и не коммитятся:
    так миграция выдаёт права на только что созданные таблицы до коммита.
    """
    if isinstance(target, Connection):
        driver_connection = target.connection.driver_connection
        try:
            with driver_connection.cursor() as cursor:
                for statement in statements:
                    cursor.execute(statement)
        except psycopg.Error as exc:
            raise RoleProvisioningError(
                f"role provisioning failed: {_server_message(exc)}"
            ) from None
        return

    raw_connection = target.raw_connection()
    try:
        driver_connection = raw_connection.driver_connection
        with driver_connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
        raw_connection.commit()
    except psycopg.Error as exc:
        raw_connection.rollback()
        raise RoleProvisioningError(
            f"role provisioning failed: {_server_message(exc)}"
        ) from None
    finally:
        raw_connection.close()


def _role_statement(
    role: str, password: str | None, *, exists: bool, login: bool
) -> sql.Composable:
    """CREATE или ALTER роли с минимальными атрибутами.

    Роли с ``LOGIN`` получают пароль через ``Literal``. Владельцы домена
    создаются ``NOLOGIN``; у существующей роли пароль очищается, чтобы
    прежнее значение не осталось рабочим.
    """
    attributes = (
        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
    )
    if login:
        if password is None:
            raise ValueError(f"password is required for login role {role}")
        template = (
            "ALTER ROLE {} WITH LOGIN PASSWORD {} " + attributes
            if exists
            else "CREATE ROLE {} WITH LOGIN PASSWORD {} " + attributes
        )
        return sql.SQL(template).format(sql.Identifier(role), sql.Literal(password))

    template = (
        "ALTER ROLE {} WITH NOLOGIN PASSWORD NULL " + attributes
        if exists
        else "CREATE ROLE {} WITH NOLOGIN " + attributes
    )
    return sql.SQL(template).format(sql.Identifier(role))


def _existing_names(admin_engine: Engine, query: str, names: list[str]) -> set[str]:
    """Имена из системного каталога; параметры передаются, не подставляются."""
    with admin_engine.connect() as connection:
        rows = connection.execute(text(query), {"names": names})
        return {row[0] for row in rows}


def _existing_tables(admin_engine: Engine, schemas: list[str]) -> set[tuple[str, str]]:
    """Существующие таблицы перечисленных схем."""
    with admin_engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT schemaname, tablename FROM pg_tables "
                "WHERE schemaname::text = ANY(:schemas)"
            ),
            {"schemas": schemas},
        )
        return {(row[0], row[1]) for row in rows}


def _version_table_exists(admin_engine: Engine) -> bool:
    """Есть ли уже таблица версий Alembic, созданная прежним владельцем."""
    with admin_engine.connect() as connection:
        return (
            connection.execute(text("SELECT to_regclass('public.alembic_version')")).scalar()
            is not None
        )


def _grant_table_statement(
    schema: str, table: str, role: str, privileges: tuple[str, ...]
) -> sql.Composable:
    """GRANT на таблицу с идентификаторами вместо строковой подстановки."""
    return sql.SQL("GRANT {} ON TABLE {}.{} TO {}").format(
        sql.SQL(", ").join(sql.SQL(privilege) for privilege in privileges),
        sql.Identifier(schema),
        sql.Identifier(table),
        sql.Identifier(role),
    )


def _revoke_table_statement(schema: str, table: str, role: str) -> sql.Composable:
    """REVOKE всех прав на базовую таблицу; представления не затрагиваются."""
    return sql.SQL("REVOKE ALL ON TABLE {}.{} FROM {}").format(
        sql.Identifier(schema),
        sql.Identifier(table),
        sql.Identifier(role),
    )


def provision_roles(target: Engine, passwords: dict[str, str]) -> None:
    """Создать или обновить роли и выдать минимальные права.

    ``passwords`` должен содержать пароль для каждой роли из
    ``PASSWORD_ROLES``; владельцы домена создаются без ``LOGIN`` и пароля.
    Функция идемпотентна: существующие роли получают актуальные атрибуты,
    права на схемы и таблицы выдаются повторно.
    """
    missing = [role for role in PASSWORD_ROLES if not passwords.get(role)]
    if missing:
        raise ValueError("missing passwords for roles: " + ", ".join(missing))

    database = target.url.database
    if not database:
        raise ValueError("admin engine URL has no database name")

    existing_roles = _existing_names(
        target,
        "SELECT rolname FROM pg_roles WHERE rolname::text = ANY(:names)",
        list(ROLE_NAMES),
    )
    all_schemas = sorted(
        set(APP_ROLE_SCHEMAS.values()) | set(OWNER_ROLE_SCHEMAS.values())
    )
    existing_schemas = _existing_names(
        target,
        "SELECT nspname FROM pg_namespace WHERE nspname::text = ANY(:names)",
        all_schemas,
    )
    existing_tables = _existing_tables(target, all_schemas)
    version_table_exists = _version_table_exists(target)

    statements: list[sql.Composable] = [
        _role_statement(
            role,
            passwords[role],
            exists=role in existing_roles,
            login=True,
        )
        for role in LOGIN_ROLES
    ]
    statements.extend(
        _role_statement(
            role,
            None,
            exists=role in existing_roles,
            login=False,
        )
        for role in OWNER_ROLE_SCHEMAS
    )

    # Обход через PUBLIC: создавать объекты в public и в схемах доменов нельзя.
    # Временные таблицы тоже отзываются: рабочей роли они не нужны.
    statements.extend(
        [
            sql.SQL("REVOKE CREATE ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(database)
            ),
            sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(database)
            ),
            sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"),
            sql.SQL("GRANT CONNECT, CREATE ON DATABASE {} TO {}").format(
                sql.Identifier(database), sql.Identifier(MIGRATOR_ROLE)
            ),
            # CREATE на public обязателен для alembic_version (перенос из Task 5).
            sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(
                sql.Identifier(MIGRATOR_ROLE)
            ),
        ]
    )

    if version_table_exists:
        # Таблица версий могла быть создана под прежним владельцем: мигратор
        # должен читать и менять её без пересоздания.
        statements.append(
            sql.SQL("ALTER TABLE {}.{} OWNER TO {}").format(
                sql.Identifier("public"),
                sql.Identifier("alembic_version"),
                sql.Identifier(MIGRATOR_ROLE),
            )
        )

    for app_role, schema in APP_ROLE_SCHEMAS.items():
        statements.extend(
            [
                sql.SQL("REVOKE CREATE ON DATABASE {} FROM {}").format(
                    sql.Identifier(database), sql.Identifier(app_role)
                ),
                sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(
                    sql.Identifier(app_role)
                ),
            ]
        )
        if schema not in existing_schemas:
            # Схем пока нет: USAGE на неё выдаёт миграция модуля
            # или повторный запуск провижининга после миграций.
            continue
        statements.extend(
            [
                # Схемы нужны мигратору для отката и повторного upgrade.
                sql.SQL("ALTER SCHEMA {} OWNER TO {}").format(
                    sql.Identifier(schema), sql.Identifier(MIGRATOR_ROLE)
                ),
                sql.SQL("REVOKE CREATE ON SCHEMA {} FROM PUBLIC").format(
                    sql.Identifier(schema)
                ),
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(app_role)
                ),
                # Даже в своей схеме рабочая роль не получает CREATE.
                sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                    sql.Identifier(schema), sql.Identifier(app_role)
                ),
                sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(MIGRATOR_ROLE)
                ),
            ]
        )

    # API первого среза: только USAGE на четыре схемы. Прямых прав на таблицы
    # и последовательности нет: запись идёт через SECURITY DEFINER-команды,
    # чтение — через представления.
    for schema in API_SCHEMAS:
        if schema not in existing_schemas:
            continue
        statements.extend(
            [
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(APP_API_ROLE)
                ),
                sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                    sql.Identifier(schema), sql.Identifier(APP_API_ROLE)
                ),
                sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM {}").format(
                    sql.Identifier(schema), sql.Identifier(APP_API_ROLE)
                ),
            ]
        )
        # `pg_tables` перечисляет только базовые и секционированные таблицы;
        # представления сюда не попадают и сохраняют выданный им SELECT.
        for table_schema, table in sorted(existing_tables):
            if table_schema == schema:
                statements.append(
                    _revoke_table_statement(schema, table, APP_API_ROLE)
                )

    # Владельцы домена: NOLOGIN, DML только в своей схеме. Членство мигратора
    # нужно для передачи владения функциями в 0010; постоянное членство
    # неактивно (INHERIT FALSE, SET FALSE), на время шага владения
    # поднимается до SET TRUE и возвращается обратно.
    for owner_role, schema in OWNER_ROLE_SCHEMAS.items():
        statements.extend(
            [
                sql.SQL("GRANT {} TO {} WITH INHERIT FALSE, SET FALSE").format(
                    sql.Identifier(owner_role), sql.Identifier(MIGRATOR_ROLE)
                ),
                sql.SQL("REVOKE CREATE ON DATABASE {} FROM {}").format(
                    sql.Identifier(database), sql.Identifier(owner_role)
                ),
                sql.SQL("REVOKE TEMPORARY ON DATABASE {} FROM {}").format(
                    sql.Identifier(database), sql.Identifier(owner_role)
                ),
                sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(
                    sql.Identifier(owner_role)
                ),
            ]
        )
        # `USAGE` на четыре схемы среза нужен владельцам для вызовов функций
        # и проверок роли человека. DML на чужие схемы не выдаётся, `CREATE`
        # отзывается: владельцы работают без него до отдельной ревизии 0010.
        for slice_schema in API_SCHEMAS:
            if slice_schema in existing_schemas:
                statements.extend(
                    [
                        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                            sql.Identifier(slice_schema),
                            sql.Identifier(owner_role),
                        ),
                        sql.SQL("REVOKE CREATE ON SCHEMA {} FROM {}").format(
                            sql.Identifier(slice_schema),
                            sql.Identifier(owner_role),
                        ),
                    ]
                )

        if schema in existing_schemas:
            statements.append(
                sql.SQL(
                    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}"
                ).format(
                    sql.Identifier(schema), sql.Identifier(owner_role)
                )
            )
            for table_schema, table in sorted(existing_tables):
                if table_schema != schema:
                    continue
                if (table_schema, table) in CLOSED_TABLES:
                    # Журнал закрыт для доменных ролей: права выдаёт только
                    # его владелец `app_core_owner` через оркестратор.
                    continue
                privileges = (
                    ("SELECT", "INSERT")
                    if (table_schema, table) in INSERT_ONLY_TABLES
                    else TABLE_PRIVILEGES
                )
                statements.append(
                    _grant_table_statement(schema, table, owner_role, privileges)
                )

        # Проверка роли человека: только чтение справочника ролей.
        if "access" in existing_schemas:
            statements.append(
                sql.SQL("GRANT USAGE ON SCHEMA access TO {}").format(
                    sql.Identifier(owner_role)
                )
            )
            for table in ("roles", "user_roles"):
                if ("access", table) in existing_tables:
                    statements.append(
                        _grant_table_statement(
                            "access", table, owner_role, ("SELECT",)
                        )
                    )

    # Закрытые таблицы: ни доменный владелец, ни рабочая роль не получают
    # доступа; мигратору остаётся только SELECT для сверки копии.
    owner_by_schema = {schema: role for role, schema in OWNER_ROLE_SCHEMAS.items()}
    app_role_by_schema = {schema: role for role, schema in APP_ROLE_SCHEMAS.items()}
    for table_schema, table in sorted(existing_tables):
        if (table_schema, table) not in CLOSED_TABLES:
            continue
        for role in {
            owner_by_schema.get(table_schema),
            app_role_by_schema.get(table_schema),
        }:
            if role is not None:
                statements.append(
                    _revoke_table_statement(table_schema, table, role)
                )
        statements.extend(
            [
                sql.SQL("REVOKE ALL ON TABLE {}.{} FROM PUBLIC").format(
                    sql.Identifier(table_schema), sql.Identifier(table)
                ),
                _revoke_table_statement(
                    table_schema, table, MIGRATOR_ROLE
                ),
                _grant_table_statement(
                    table_schema, table, MIGRATOR_ROLE, ("SELECT",)
                ),
            ]
        )

    _apply_statements(target, statements)


def grant_table_privileges(
    target: Engine | Connection,
    schema: str,
    table: str,
    role: str,
    privileges: tuple[str, ...],
) -> None:
    """Выдать конкретной роли права на конкретную таблицу.

    Схема, таблица и роль подставляются через ``Identifier``; привилегии
    проверяются по списку ``ALLOWED_TABLE_PRIVILEGES``. Выдача ``USAGE`` на
    схему и ``CREATE`` не выполняется: это отдельные решения. С ``Connection``
    права выдаются в текущей транзакции вызывающего, без коммита.
    """
    if not privileges:
        raise ValueError("at least one privilege is required")
    unknown = [privilege for privilege in privileges if privilege not in ALLOWED_TABLE_PRIVILEGES]
    if unknown:
        raise ValueError("unsupported table privileges: " + ", ".join(unknown))

    privilege_list = sql.SQL(", ").join(sql.SQL(privilege) for privilege in privileges)
    statement = sql.SQL("GRANT {} ON TABLE {}.{} TO {}").format(
        privilege_list,
        sql.Identifier(schema),
        sql.Identifier(table),
        sql.Identifier(role),
    )
    _apply_statements(target, [statement])


def revoke_table_privileges(
    target: Engine | Connection,
    schema: str,
    table: str,
    role: str,
) -> None:
    """Снять все права роли на таблицу; идентификаторы — через Identifier.

    `PUBLIC` — псевдороль, а не идентификатор: для неё подставляется ключевое
    слово без кавычек.
    """
    if role == "PUBLIC":
        statement = sql.SQL("REVOKE ALL ON TABLE {}.{} FROM PUBLIC").format(
            sql.Identifier(schema), sql.Identifier(table)
        )
    else:
        statement = _revoke_table_statement(schema, table, role)
    _apply_statements(target, [statement])


def _password_env_name(role: str) -> str:
    return PASSWORD_ENV_PREFIX + role.upper()


def load_passwords_from_environment() -> dict[str, str]:
    """Пароли ролей только из окружения: в коде и репозитории их нет."""
    passwords: dict[str, str] = {}
    missing: list[str] = []
    for role in PASSWORD_ROLES:
        name = _password_env_name(role)
        value = os.environ.get(name)
        if not value:
            missing.append(name)
        else:
            passwords[role] = value
    if missing:
        raise RoleProvisioningError(
            "missing environment variables: " + ", ".join(missing)
        )
    return passwords


def main() -> int:
    """Выдать роли по административному подключению из окружения."""
    url = os.environ.get("BACKUP_ADMIN_DATABASE_URL")
    if not url:
        raise RoleProvisioningError("BACKUP_ADMIN_DATABASE_URL is not set")
    engine = create_engine(url, pool_pre_ping=True)
    try:
        provision_roles(engine, load_passwords_from_environment())
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
