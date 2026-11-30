"""Локальная копия и восстановление (Task 10).

Проверяется полный цикл на тестовой базе: копия, восстановление в отдельную
базу `chitabrita_restore` и сверка. Повреждённый и неполный файлы
отклоняются до изменения целевой базы. Повторный прогон не даёт ложного
сбоя: целевая база пересоздаётся.

Копии кладутся во временный каталог pytest и после теста не нужны.
Строки подключения берутся из окружения контейнера `dev`.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL, make_url

from chitabrita_erp.backup import (
    CONTROL_MARKER,
    REQUIRED_SCHEMAS,
    REQUIRED_TABLES,
    BackupError,
    BackupVerificationError,
    RestoreReport,
    dump_database,
    restore_database,
    verify_restore,
)
from chitabrita_erp.config import BackupSettings, MigrationSettings
from chitabrita_erp.db import (
    RESTORE_DATABASE_NAME,
    create_backup_admin_engine,
    create_migration_engine,
    create_restore_engine,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKUP_CHECK_SCRIPT = PROJECT_ROOT / "ops" / "scripts" / "backup_check.sh"


def _alembic_config(engine: Engine) -> Config:
    """Конфигурация Alembic с готовым миграционным движком."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Чистый цикл миграций: схемы, таблицы и контрольная запись на месте."""
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")
        engine.dispose()


def _pg_environment(url: URL) -> dict[str, str]:
    """Окружение pg_dump в тесте: параметры подключения без пароля в argv."""
    environment = dict(os.environ)
    environment["PGHOST"] = url.host or "localhost"
    environment["PGPORT"] = str(url.port or 5432)
    environment["PGUSER"] = url.username or ""
    environment["PGPASSWORD"] = url.password or ""
    environment["PGDATABASE"] = url.database or ""
    environment["PGSSLMODE"] = "disable"
    return environment


def make_partial_dump(backup_settings: BackupSettings, target: Path) -> Path:
    """Копия только схемы core: остальных схем и таблиц в ней нет."""
    url = make_url(backup_settings.backup_admin_database_url)
    subprocess.run(
        [
            "pg_dump",
            "--format=custom",
            "--no-password",
            "--schema=core",
            f"--file={target}",
        ],
        env=_pg_environment(url),
        check=True,
        capture_output=True,
        text=True,
    )
    return target


def _verify(
    migration_settings: MigrationSettings, backup_settings: BackupSettings
) -> RestoreReport:
    source = create_migration_engine(migration_settings)
    restored = create_restore_engine(backup_settings)
    try:
        return verify_restore(source, restored)
    finally:
        source.dispose()
        restored.dispose()


def test_required_sets_are_the_expected_nine_schemas_and_tables() -> None:
    assert len(REQUIRED_SCHEMAS) == 9
    assert ("audit", "backup_control") in REQUIRED_TABLES
    assert ("public", "alembic_version") in REQUIRED_TABLES


def test_migration_creates_control_record(migrated: Engine) -> None:
    with migrated.connect() as connection:
        markers = (
            connection.execute(text("SELECT marker FROM audit.backup_control")).scalars().all()
        )
    assert markers == [CONTROL_MARKER]


def test_restore_round_trip(
    backup_settings: BackupSettings,
    migration_settings: MigrationSettings,
    migrated: Engine,
    tmp_path: Path,
) -> None:
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    assert dump.is_file() and dump.stat().st_size > 0

    restore_database(backup_settings, dump, RESTORE_DATABASE_NAME)
    report = _verify(migration_settings, backup_settings)

    assert report.schemas_equal
    assert report.tables_equal
    assert report.row_counts_equal
    assert report.content_hashes_equal
    assert report.control_record_equal
    assert report.ok


def test_restore_detects_changed_content_with_same_row_count(
    backup_settings: BackupSettings,
    migration_settings: MigrationSettings,
    migrated: Engine,
    tmp_path: Path,
) -> None:
    """Изменённое значение при том же числе строк — отказ с именем таблицы."""
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    restore_database(backup_settings, dump, RESTORE_DATABASE_NAME)

    restored = create_restore_engine(backup_settings)
    try:
        with restored.begin() as connection:
            before = connection.execute(
                text("SELECT count(*) FROM integration.evotor_mappings")
            ).scalar_one()
            updated = connection.execute(
                text(
                    "UPDATE integration.evotor_mappings "
                    "SET external_value = :value "
                    "WHERE kind = 'type' AND internal_value = 'resale'"
                ),
                {"value": "CHANGED"},
            )
            after = connection.execute(
                text("SELECT count(*) FROM integration.evotor_mappings")
            ).scalar_one()
    finally:
        restored.dispose()

    assert updated.rowcount == 1
    assert before == after

    with pytest.raises(BackupVerificationError) as excinfo:
        _verify(migration_settings, backup_settings)

    message = str(excinfo.value)
    assert "integration.evotor_mappings" in message
    assert "CHANGED" not in message


def test_corrupted_dump_rejected(
    backup_settings: BackupSettings, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.dump"
    bad.write_bytes(b"not a dump")
    with pytest.raises(BackupVerificationError):
        restore_database(backup_settings, bad, RESTORE_DATABASE_NAME)


def test_incomplete_dump_rejected(
    backup_settings: BackupSettings, migrated: Engine, tmp_path: Path
) -> None:
    partial = make_partial_dump(backup_settings, tmp_path / "partial.dump")
    with pytest.raises(BackupVerificationError):
        restore_database(backup_settings, partial, RESTORE_DATABASE_NAME)


def test_restore_is_repeatable(
    backup_settings: BackupSettings,
    migration_settings: MigrationSettings,
    migrated: Engine,
    tmp_path: Path,
) -> None:
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    restore_database(backup_settings, dump, RESTORE_DATABASE_NAME)
    # Второй прогон пересоздаёт целевую базу: открытых соединений нет.
    restore_database(backup_settings, dump, RESTORE_DATABASE_NAME)
    report = _verify(migration_settings, backup_settings)
    assert report.ok


def test_restore_rejects_source_database(
    backup_settings: BackupSettings, tmp_path: Path
) -> None:
    """Восстановление поверх исходной базы запрещено даже при полной копии."""
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    source = make_url(backup_settings.backup_admin_database_url).database
    assert source is not None
    with pytest.raises(BackupError):
        restore_database(backup_settings, dump, source)


def test_restore_rejects_arbitrary_database_name(
    backup_settings: BackupSettings, tmp_path: Path
) -> None:
    """Разрешена ровно одна целевая база; чужая база не пересоздаётся.

    `postgres` существует в любом кластере. Отказ происходит до DDL, поэтому
    после вызова база на месте.
    """
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    with pytest.raises(BackupError):
        restore_database(backup_settings, dump, "postgres")

    admin = create_backup_admin_engine(backup_settings)
    try:
        with admin.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = 'postgres'")
            ).scalar()
    finally:
        admin.dispose()
    assert exists == 1


def test_restore_rejects_url_without_database(
    backup_settings: BackupSettings, tmp_path: Path
) -> None:
    """Без имени исходной базы проверить «не поверх исходной» нельзя."""
    no_database = backup_settings.model_copy(
        update={"backup_admin_database_url": "postgresql+psycopg://erp_dev@db:5432"}
    )
    dump = dump_database(backup_settings, tmp_path / "r0.dump")
    with pytest.raises(BackupError):
        restore_database(no_database, dump, RESTORE_DATABASE_NAME)


def _run_backup_check(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Запустить скрипт проверки в том же контейнере."""
    return subprocess.run(
        ["bash", str(BACKUP_CHECK_SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def test_script_prints_failed_when_database_unreachable() -> None:
    """Недоступная база: статус в stderr, без traceback."""
    environment = dict(os.environ)
    unreachable = "postgresql+psycopg://erp_dev:wrong@127.0.0.1:1/chitabrita_test"
    environment["MIGRATION_DATABASE_URL"] = unreachable
    environment["BACKUP_ADMIN_DATABASE_URL"] = unreachable
    result = _run_backup_check(environment)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "RESTORE_FAILED" in output
    assert "Traceback" not in output


def test_script_prints_failed_on_settings_error(
    backup_settings: BackupSettings,
) -> None:
    """Ошибка настроек: статус в stderr, без traceback и без строк подключения."""
    environment = dict(os.environ)
    # Копированию нужна только административная строка.
    environment.pop("BACKUP_ADMIN_DATABASE_URL", None)
    result = _run_backup_check(environment)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "RESTORE_FAILED" in output
    assert "Traceback" not in output
    assert backup_settings.backup_admin_database_url not in output
