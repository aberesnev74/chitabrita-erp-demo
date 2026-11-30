"""Общие настройки интеграционных тестов.

Строки подключения приходят из окружения контейнера `dev`. Секрет сессии для
тестов задаётся здесь и только для тестов: это не боевое значение. Настройки
разделены по процессам: приложение, worker, миграции и копирование получают
только свои поля.
"""

import os
import secrets
from collections.abc import Iterator

import pytest
from ops.scripts.provision_roles import (
    load_passwords_from_environment,
    provision_roles,
)
from sqlalchemy import create_engine

from chitabrita_erp.config import (
    AppSettings,
    BackupSettings,
    MigrationSettings,
    WorkerSettings,
    load_app_settings,
    load_backup_settings,
    load_migration_settings,
    load_worker_settings,
)

# Секрет сессии для тестов генерируется на прогон: литерала в репозитории нет.
TEST_SESSION_SECRET = secrets.token_urlsafe(32)


@pytest.fixture(scope="session")
def settings() -> AppSettings:
    """Настройки backend: рабочие подключения и параметры входа."""
    os.environ.setdefault("SESSION_SECRET", TEST_SESSION_SECRET)
    os.environ.setdefault("TESTING", "true")
    return load_app_settings()


@pytest.fixture(scope="session")
def worker_settings() -> WorkerSettings:
    """Настройки worker: только два рабочих подключения."""
    return load_worker_settings()


@pytest.fixture(scope="session")
def migration_settings() -> MigrationSettings:
    """Настройки миграций: только подключение `erp_migrator`."""
    return load_migration_settings()


@pytest.fixture(scope="session")
def backup_settings() -> BackupSettings:
    """Настройки копирования: только административное подключение."""
    return load_backup_settings()


@pytest.fixture(scope="session", autouse=True)
def provisioned_roles(backup_settings: BackupSettings) -> Iterator[None]:
    """Создать роли до тестов: app/audit/migration подключаются под ними.

    Пароли читаются из окружения контейнера (те же переменные, что у
    ops/scripts/provision_roles.py); в репозитории значений нет.
    """
    engine = create_engine(backup_settings.backup_admin_database_url, pool_pre_ping=True)
    try:
        provision_roles(engine, load_passwords_from_environment())
    finally:
        engine.dispose()
    yield
