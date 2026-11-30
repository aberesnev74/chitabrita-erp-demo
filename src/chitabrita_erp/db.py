"""Подключения к PostgreSQL: раздельные движки по назначению.

Приложению доступны ровно два движка — `access` и `audit`. Административное
подключение и подключение миграций в `AppEngines` не попадают и создаются
только по месту: миграциями, копированием и восстановлением.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.config import (
    ApiSettings,
    AppSettings,
    BackupSettings,
    MigrationSettings,
    WorkerSettings,
)

# Имя базы восстановления из плана R0-local.
RESTORE_DATABASE_NAME = "chitabrita_restore"

# Тайм-аут подключения: недоступная база даёт ошибку за секунды, а не за минуты.
CONNECT_TIMEOUT_SECONDS = 5

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class AppEngines:
    """Движки, доступные приложению. Административного подключения здесь нет."""

    access: Engine
    audit: Engine


def _create_engine(database_url: str | URL) -> Engine:
    """Создать движок без вывода строки подключения и без немедленного соединения."""
    connect_args: dict[str, object] = {}
    if isinstance(database_url, str):
        driver = make_url(database_url).get_backend_name()
    else:
        driver = database_url.get_backend_name()
    if driver == "postgresql":
        connect_args["connect_timeout"] = CONNECT_TIMEOUT_SECONDS
    return create_engine(database_url, echo=False, pool_pre_ping=True, connect_args=connect_args)


def build_app_engines(settings: AppSettings | WorkerSettings) -> AppEngines:
    """Создать ровно два рабочих движка: вход и аудит.

    Подходят настройки приложения и worker: у обоих есть только эти два
    подключения. Административной и миграционной строк здесь нет.
    """
    return AppEngines(
        access=_create_engine(settings.database_url_app_access),
        audit=_create_engine(settings.database_url_app_audit),
    )


def create_api_engine(settings: ApiSettings) -> Engine:
    """Движок роли `app_api` для бизнес-среза.

    Одно рабочее подключение без секретов сессии и административных прав.
    """
    return _create_engine(settings.database_url_app_api)


def create_migration_engine(settings: MigrationSettings) -> Engine:
    """Движок для миграций Alembic.

    Хватает одного миграционного подключения: секрет сессии миграциям не нужен.
    """
    return _create_engine(settings.migration_database_url)


def create_backup_admin_engine(settings: BackupSettings) -> Engine:
    """Административный движок для копирования базы."""
    return _create_engine(settings.backup_admin_database_url)


def create_restore_engine(settings: BackupSettings) -> Engine:
    """Движок для базы восстановления `chitabrita_restore`."""
    restore_url = make_url(settings.backup_admin_database_url).set(database=RESTORE_DATABASE_NAME)
    return _create_engine(restore_url)


def check_connection(engine: Engine) -> bool:
    """Проверить соединение запросом `SELECT 1`.

    Возвращает `False` при любой ошибке подключения. Сама строка подключения
    не печатается; текст ошибки проходит через общий фильтр журнала, и пароль
    внутри URL заменяется на `***`.
    """
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        # Текст ошибки проходит через общий фильтр журнала: пароль внутри
        # строки подключения заменяется на `***` (Task 11).
        LOGGER.warning("database connection check failed: %s", error)
        return False
    return True
