"""Локальная копия базы PostgreSQL и проверка восстановления (R0-local).

Копия снимается `pg_dump --format=custom`, восстановление идёт `pg_restore`
в отдельную базу `chitabrita_restore`. Проверки разделены на два момента.

- До восстановления `restore_database` читает список объектов копии
  (`pg_restore --list`) и убеждается, что файл читается, в нём есть все
  девять схем и обязательные таблицы, включая `audit.backup_control`.
  Повреждённый или неполный файл отклоняется до любых изменений целевой
  базы: восстановление не начинается.
- После восстановления `verify_restore` сравнивает наборы схем и таблиц,
  число строк по таблицам, хеш канонического содержимого каждой таблицы и
  контрольную запись `audit.backup_control`: значение должно совпадать с
  `CONTROL_MARKER`. Отсутствие строки, другое значение или расхождение хеша
  — `BackupVerificationError`, в протоколе это `RESTORE_FAILED`, а не
  успешное восстановление.
- Канонизация содержимого таблицы не зависит от физического порядка строк.
  Каждая строка сериализуется `row_to_json` при фиксированных настройках
  сессии (`TimeZone`, `DateStyle`, `IntervalStyle`, `extra_float_digits`,
  `bytea_output`), получает SHA-256, строки сортируются по этому хешу и
  склеиваются, после чего хешируется результат. Сортировка только по
  шестнадцатеричным строкам одинаковой длины, поэтому хеш не зависит от
  locale, плана запроса и порядка хранения строк.

Пароль не передаётся аргументом командной строки: утилиты получают его
через переменную окружения `PGPASSWORD` своего процесса. Текст ошибки
содержит только код возврата и последнюю строку stderr, без строки
подключения.

Целевая база при повторе пересоздаётся (`DROP DATABASE IF EXISTS` →
`CREATE DATABASE`), поэтому повторный прогон не даёт ложного сбоя.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from psycopg import sql
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.config import BackupSettings
from chitabrita_erp.db import RESTORE_DATABASE_NAME, create_backup_admin_engine

# Девять схем доменов: те же, что создаёт миграция 0001.
REQUIRED_SCHEMAS: tuple[str, ...] = (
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

# Обязательные таблицы копии: созданы миграциями 0002–0004. Версия Alembic
# входит в набор: без неё восстановленная база не знает свою ревизию.
REQUIRED_TABLES: tuple[tuple[str, str], ...] = (
    ("public", "alembic_version"),
    ("access", "users"),
    ("access", "sessions"),
    ("access", "login_attempts"),
    ("access", "roles"),
    ("access", "user_roles"),
    ("audit", "worker_heartbeat"),
    ("audit", "backup_control"),
)

# Контрольная запись: постоянное значение строки audit.backup_control.
CONTROL_MARKER = "r0-local-control"
CONTROL_SCHEMA = "audit"
CONTROL_TABLE = "backup_control"

# Канонические настройки сессии: от них зависит текстовое представление
# значений в `row_to_json`. Источник и копия проверяются на одном сервере,
# но настройки задаются явно и одинаково, чтобы хеш не зависел от сессии.
_CANONICAL_SESSION_SETTINGS: tuple[str, ...] = (
    "SET TIME ZONE 'UTC'",
    "SET datestyle TO 'ISO, YMD'",
    "SET intervalstyle TO 'postgres'",
    "SET extra_float_digits TO 3",
    "SET bytea_output TO 'hex'",
)

# Хеш содержимого таблицы. Строка -> row_to_json -> SHA-256 (hex); строки
# сортируются по хешу (hex-строки одинаковой длины, COLLATE "C"), склеиваются
# без разделителя и хешируются ещё раз. Пустая таблица даёт хеш пустой строки.
_TABLE_HASH_QUERY = """
SELECT encode(
    sha256(
        convert_to(
            coalesce(
                string_agg(row_hash, '' ORDER BY (row_hash COLLATE "C")),
                ''
            ),
            'UTF8'
        )
    ),
    'hex'
)
FROM (
    SELECT encode(sha256(convert_to(row_to_json(t)::text, 'UTF8')), 'hex') AS row_hash
    FROM {relation} AS t
) AS rows
"""

# Копия и восстановление локальной тестовой базы: минуты, не часы.
COMMAND_TIMEOUT_SECONDS = 600

# Строки списка объектов pg_restore: `dumpId; catalogOid objectOid TYPE ...`.
# `TABLE DATA` не должна попадать в набор таблиц: у неё на месте схемы слово DATA.
_TABLE_ENTRY = re.compile(
    r"^\d+;\s+\d+\s+\d+\s+TABLE\s+(?!DATA\s)"
    r"(?P<schema>\S+)\s+(?P<table>\S+)\s+\S+\s*$"
)
_SCHEMA_ENTRY = re.compile(r"^\d+;\s+\d+\s+\d+\s+SCHEMA\s+-\s+(?P<schema>\S+)\s+\S+\s*$")

# Имя целевой базы — простой идентификатор; подставляется через Identifier.
_SAFE_DATABASE_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


class BackupError(RuntimeError):
    """Ошибка копирования или восстановления без строки подключения."""


class BackupVerificationError(BackupError):
    """Копия неполная, повреждённая или восстановление не прошло проверку."""


@dataclass(frozen=True)
class RestoreReport:
    """Результат сверки исходной и восстановленной базы."""

    schemas_equal: bool
    tables_equal: bool
    row_counts_equal: bool
    content_hashes_equal: bool
    control_record_equal: bool

    @property
    def ok(self) -> bool:
        """Все проверки пройдены."""
        return (
            self.schemas_equal
            and self.tables_equal
            and self.row_counts_equal
            and self.content_hashes_equal
            and self.control_record_equal
        )


def _require_tool(name: str) -> str:
    """Путь к утилите PostgreSQL из PATH; отсутствие — явная ошибка."""
    path = shutil.which(name)
    if path is None:
        raise BackupError(f"{name} is not available in PATH")
    return path


def _connection_environment(url: URL) -> dict[str, str]:
    """Окружение процесса утилиты: только необходимые переменные.

    Всё окружение процесса не передаётся: в нём `SESSION_SECRET` и пароли
    ролей. Утилите нужны параметры подключения и минимум для запуска.
    """
    environment = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C",
        "PGHOST": url.host or "localhost",
        "PGPORT": str(url.port or 5432),
        "PGUSER": url.username or "",
        "PGDATABASE": url.database or "",
        # Локальный контур без TLS: у сервера db нет сертификата.
        "PGSSLMODE": "disable",
    }
    if url.password is not None:
        environment["PGPASSWORD"] = url.password
    return environment


def _run(
    command: list[str],
    environment: dict[str, str],
    *,
    action: str,
    error: type[BackupError],
) -> subprocess.CompletedProcess[str]:
    """Запустить утилиту и вернуть результат; текст ошибки без секретов."""
    try:
        result = subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except OSError as exc:
        raise error(f"{action} failed: {exc.__class__.__name__}") from None
    except subprocess.TimeoutExpired:
        raise error(f"{action} failed: timeout") from None
    if result.returncode != 0:
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        detail = lines[-1] if lines else "no details"
        raise error(f"{action} failed with code {result.returncode}: {detail}")
    return result


def dump_database(settings: BackupSettings, target: Path) -> Path:
    """Снять копию базы в формате custom; вернуть путь к файлу.

    Каталог назначения создаётся при необходимости. Существующий файл
    перезаписывается `pg_dump`: имя с отметкой времени задаёт вызывающий.
    """
    destination = Path(target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    url = make_url(settings.backup_admin_database_url)
    environment = _connection_environment(url)
    # PGDATABASE/PGHOST/... из окружения: --dbname не нужен, пароль не в argv.
    command = [
        _require_tool("pg_dump"),
        "--format=custom",
        "--no-password",
        f"--file={destination}",
    ]
    _run(command, environment, action="pg_dump", error=BackupError)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise BackupError("pg_dump did not create a dump file")
    # Копия содержит данные: читать её может только владелец.
    destination.chmod(0o600)
    return destination


def _archive_catalog(listing: str) -> tuple[set[str], set[tuple[str, str]]]:
    """Схемы и таблицы из вывода `pg_restore --list`."""
    schemas: set[str] = set()
    tables: set[tuple[str, str]] = set()
    for line in listing.splitlines():
        schema_match = _SCHEMA_ENTRY.match(line)
        if schema_match:
            schemas.add(schema_match.group("schema"))
            continue
        table_match = _TABLE_ENTRY.match(line)
        if table_match:
            tables.add((table_match.group("schema"), table_match.group("table")))
    return schemas, tables


def _check_dump_complete(dump_file: Path, environment: dict[str, str]) -> None:
    """До восстановления: файл читается, в нём все схемы и обязательные таблицы."""
    if not dump_file.is_file():
        raise BackupVerificationError("dump file does not exist")
    if dump_file.stat().st_size == 0:
        raise BackupVerificationError("dump file is empty")

    listing = _run(
        [_require_tool("pg_restore"), "--list", "--no-password", str(dump_file)],
        environment,
        action="pg_restore --list",
        error=BackupVerificationError,
    ).stdout
    schemas, tables = _archive_catalog(listing)

    missing_schemas = sorted(set(REQUIRED_SCHEMAS) - schemas)
    missing_tables = sorted(set(REQUIRED_TABLES) - tables)
    if missing_schemas or missing_tables:
        details: list[str] = []
        if missing_schemas:
            details.append("schemas: " + ", ".join(missing_schemas))
        if missing_tables:
            details.append(
                "tables: " + ", ".join(f"{schema}.{table}" for schema, table in missing_tables)
            )
        raise BackupVerificationError("dump is incomplete (" + "; ".join(details) + ")")


def _validate_database_name(target_db: str, source_db: str | None) -> None:
    """Разрешена ровно одна целевая база — `chitabrita_restore`.

    Восстановление выполняется под административной ролью с terminate → DROP →
    CREATE, поэтому произвольное имя уничтожило бы чужую базу (`postgres`,
    `template1`, исходную). Исходная база должна быть определена в строке
    подключения: без неё проверку «не поверх исходной» выполнить нельзя.
    """
    if source_db is None:
        raise BackupError("source database name is not defined in the admin connection URL")
    if target_db != RESTORE_DATABASE_NAME:
        raise BackupError(f"target database must be {RESTORE_DATABASE_NAME}, not {target_db}")
    if target_db == source_db:
        raise BackupError("target database must differ from the source database")
    # Остаётся проверка формы: имя приходит и из кода, и от вызывающего.
    if not _SAFE_DATABASE_NAME.match(target_db):
        raise BackupError("target database name must be a simple identifier")


def _recreate_database(settings: BackupSettings, target_db: str) -> None:
    """Пересоздать целевую базу: снять соединения, DROP IF EXISTS, CREATE."""
    # Административный движок из Task 4: наследует connect_timeout, поэтому
    # недоступная база даёт ошибку за секунды. DROP/CREATE базы нельзя
    # выполнить в транзакции: соединение переводится в AUTOCOMMIT.
    engine = create_backup_admin_engine(settings)
    try:
        with engine.connect() as raw_connection:
            connection = raw_connection.execution_options(isolation_level="AUTOCOMMIT")
            # Повторный прогон не должен падать из-за открытых соединений.
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": target_db},
            ).all()
            driver_connection = connection.connection.driver_connection
            if driver_connection is None:
                raise BackupError("database connection is not available")
            with driver_connection.cursor() as cursor:
                # Идентификатор подставляется безопасно: имя проверено выше.
                cursor.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(target_db))
                )
                cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
    finally:
        engine.dispose()


def _conninfo(url: URL, database: str) -> str:
    """Строка подключения libpq без пароля: пароль приходит из PGPASSWORD."""
    values = {
        "host": url.host or "localhost",
        "port": str(url.port or 5432),
        "user": url.username or "",
        "dbname": database,
    }
    return " ".join(f"{key}={_conninfo_value(value)}" for key, value in values.items() if value)


def _conninfo_value(value: str) -> str:
    """Значение в кавычках libpq: обратная косая черта и кавычка экранируются."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return "'" + escaped + "'"


def _restore_dump(settings: BackupSettings, dump_file: Path, target_db: str) -> None:
    """Восстановить копию в целевую базу.

    `pg_restore` требует `--dbname` явно (в отличие от `pg_dump`, переменной
    PGDATABASE ему мало). Строка подключения передаётся без пароля: пароль
    остаётся в PGPASSWORD процесса.

    Владение и права не восстанавливаются (`--no-owner`, `--no-privileges`):
    база нужна только для сверки, а роли-владельцы в локальном кластере те же.
    """
    restore_url = make_url(settings.backup_admin_database_url)
    environment = _connection_environment(restore_url.set(database=target_db))
    command = [
        _require_tool("pg_restore"),
        "--no-owner",
        "--no-privileges",
        "--no-password",
        "--exit-on-error",
        f"--dbname={_conninfo(restore_url, target_db)}",
        str(dump_file),
    ]
    _run(command, environment, action="pg_restore", error=BackupVerificationError)


def restore_database(settings: BackupSettings, dump_file: Path, target_db: str) -> None:
    """Проверить копию и восстановить её в отдельную базу.

    Проверка полноты идёт до пересоздания базы: неполный файл не меняет
    целевую базу. Повторный вызов пересоздаёт базу и не даёт ложного сбоя.
    """
    source = make_url(settings.backup_admin_database_url)
    _validate_database_name(target_db, source.database)
    _check_dump_complete(Path(dump_file), _connection_environment(source))
    _recreate_database(settings, target_db)
    _restore_dump(settings, Path(dump_file), target_db)


def _schemas(engine: Engine) -> set[str]:
    """Пользовательские схемы базы, включая public, без системных."""
    query = text(
        "SELECT schema_name FROM information_schema.schemata "
        "WHERE schema_name <> 'information_schema' "
        "AND left(schema_name, 3) <> 'pg_'"
    )
    with engine.connect() as connection:
        return {row[0] for row in connection.execute(query)}


def _tables(engine: Engine) -> set[tuple[str, str]]:
    """Обычные таблицы пользовательских схем: пара (схема, таблица)."""
    query = text(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE table_schema <> 'information_schema' "
        "AND left(table_schema, 3) <> 'pg_' "
        "AND table_type = 'BASE TABLE'"
    )
    with engine.connect() as connection:
        return {(row[0], row[1]) for row in connection.execute(query)}


def _quote(identifier: str) -> str:
    """Идентификатор в двойных кавычках: имена берутся из каталога базы."""
    return '"' + identifier.replace('"', '""') + '"'


def _row_counts(engine: Engine, tables: set[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """Число строк по каждой таблице из набора."""
    counts: dict[tuple[str, str], int] = {}
    with engine.connect() as connection:
        for schema, table in sorted(tables):
            query = text(f"SELECT count(*) FROM {_quote(schema)}.{_quote(table)}")
            counts[(schema, table)] = int(connection.execute(query).scalar_one())
    return counts


def _apply_canonical_settings(connection: Connection) -> None:
    """Задать настройки сессии, от которых зависит текстовый вывод значений."""
    for statement in _CANONICAL_SESSION_SETTINGS:
        connection.execute(text(statement))


def _table_hashes(
    engine: Engine, tables: set[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """Хеш канонического содержимого каждой таблицы.

    Канонизация выполняется на сервере: одна и та же строка даёт один и тот же
    текст `row_to_json` при одинаковых настройках сессии. Порядок строк не
    влияет на результат: строки сортируются по собственному SHA-256, а не по
    физическому расположению. Имена таблиц берутся из каталога базы и
    подставляются в кавычках.
    """
    hashes: dict[tuple[str, str], str] = {}
    with engine.connect() as connection:
        _apply_canonical_settings(connection)
        for schema, table in sorted(tables):
            relation = f"{_quote(schema)}.{_quote(table)}"
            query = text(_TABLE_HASH_QUERY.format(relation=relation))
            hashes[(schema, table)] = str(connection.execute(query).scalar_one())
    return hashes


def _control_marker(engine: Engine) -> str | None:
    """Значение контрольной записи; None, если таблицы или строки нет."""
    query = text(f"SELECT marker FROM {_quote(CONTROL_SCHEMA)}.{_quote(CONTROL_TABLE)}")
    try:
        with engine.connect() as connection:
            rows = connection.execute(query).scalars().all()
    except SQLAlchemyError as exc:
        # Нет таблицы или нет прав: записи нет, проверка не пройдена.
        raise BackupVerificationError(
            f"control record is not readable: {exc.__class__.__name__}"
        ) from None
    if len(rows) != 1:
        return None
    return str(rows[0])


def verify_restore(source_engine: Engine, restored_engine: Engine) -> RestoreReport:
    """Сверить исходную и восстановленную базу.

    Наборы схем и таблиц, число строк и хеш канонического содержимого каждой
    таблицы дают поля отчёта. Контрольная запись обязательна: отсутствие
    строки, лишние строки или другое значение — `BackupVerificationError`,
    проверка не считается пройденной. Расхождение хеша таблицы тоже отказ:
    сообщение содержит имя таблицы, но не значения строк.
    """
    source_schemas = _schemas(source_engine)
    restored_schemas = _schemas(restored_engine)
    schemas_equal = source_schemas == restored_schemas

    source_tables = _tables(source_engine)
    restored_tables = _tables(restored_engine)
    tables_equal = source_tables == restored_tables

    row_counts_equal = tables_equal and (
        _row_counts(source_engine, source_tables) == _row_counts(restored_engine, restored_tables)
    )

    source_marker = _control_marker(source_engine)
    restored_marker = _control_marker(restored_engine)
    control_record_equal = source_marker == CONTROL_MARKER and restored_marker == CONTROL_MARKER
    if not control_record_equal:
        raise BackupVerificationError("control record is missing or differs from " + CONTROL_MARKER)

    source_hashes: dict[tuple[str, str], str] = {}
    restored_hashes: dict[tuple[str, str], str] = {}
    content_hashes_equal = False
    if tables_equal:
        source_hashes = _table_hashes(source_engine, source_tables)
        restored_hashes = _table_hashes(restored_engine, restored_tables)
        content_hashes_equal = source_hashes == restored_hashes
    if tables_equal and not content_hashes_equal:
        mismatched = sorted(
            f"{schema}.{table}"
            for (schema, table), source_hash in source_hashes.items()
            if restored_hashes[(schema, table)] != source_hash
        )
        raise BackupVerificationError(
            "content hash mismatch in table(s): " + ", ".join(mismatched)
        )

    return RestoreReport(
        schemas_equal=schemas_equal,
        tables_equal=tables_equal,
        row_counts_equal=row_counts_equal,
        content_hashes_equal=content_hashes_equal,
        control_record_equal=control_record_equal,
    )
