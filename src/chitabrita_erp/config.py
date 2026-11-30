"""Настройки процессов: читаются только из переменных окружения.

Значения секретов и строк подключения в коде и в репозитории не хранятся.
Каждый процесс получает только свои поля: приложение — рабочие подключения и
секрет сессии, worker — два рабочих подключения, миграции — подключение
`erp_migrator`, копирование — административное подключение. Общих полей у
классов нет, поэтому административная или миграционная строка не попадает в
приложение даже случайно.

Имена переменных перечислены в `ops/deploy/env/*.env.example` и `.env.example`.
"""

from __future__ import annotations

import os
from typing import Self

from pydantic import Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Минимальная длина секрета сессии: пустое и короткое значение недопустимы.
SESSION_SECRET_MIN_LENGTH = 32

# Допустимые значения `APP_ENV`. Неизвестное значение не считается локальным:
# опечатка в имени среды не должна отключать production-проверки молча.
APP_ENV_DEVELOPMENT = "development"
APP_ENV_TEST = "test"
APP_ENV_PRODUCTION = "production"
ALLOWED_APP_ENVS = frozenset({APP_ENV_DEVELOPMENT, APP_ENV_TEST, APP_ENV_PRODUCTION})

# Единственный допустимый адрес backend в production: наружу — только nginx.
PRODUCTION_HOST = "127.0.0.1"

# Значения переменной-флага, которые считаются включёнными.
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _app_env() -> str:
    """Имя среды из `APP_ENV`; пустое значение означает разработку."""
    return os.environ.get("APP_ENV", "").strip().lower() or APP_ENV_DEVELOPMENT


def _validated_app_env() -> str:
    """Проверить `APP_ENV` по списку допустимых значений."""
    environment = _app_env()
    if environment not in ALLOWED_APP_ENVS:
        allowed = ", ".join(sorted(ALLOWED_APP_ENVS))
        raise ValueError(f"APP_ENV must be one of: {allowed}")
    return environment


def _env_flag(name: str) -> bool:
    """Прочитать булеву переменную окружения без участия полей настроек."""
    return os.environ.get(name, "").strip().lower() in _TRUE_VALUES


class _ProcessSettings(BaseSettings):
    """Общая конфигурация чтения: лишние переменные не мешают процессу.

    `extra="ignore"` намеренно: env-файл процесса содержит только его имена,
    а чужое значение не должно попадать в поля. `hide_input_in_errors` не
    даёт отклонённому значению попасть в текст ошибки.
    """

    model_config = SettingsConfigDict(
        extra="ignore", case_sensitive=False, hide_input_in_errors=True
    )


class AppSettings(_ProcessSettings):
    """Настройки backend: рабочие подключения, сессия и адрес прослушивания.

    Административного и миграционного подключений здесь нет: приложение их
    не получает.
    """

    # repr=False: строки содержат пароль и не должны попадать в отчёты и логи.
    database_url_app_access: str = Field(repr=False)
    database_url_app_audit: str = Field(repr=False)
    session_secret: str = Field(repr=False, min_length=SESSION_SECRET_MIN_LENGTH)

    # Безопасные значения по умолчанию; среда переопределяет их переменными.
    cookie_secure: bool = True
    session_ttl_minutes: int = 480
    login_max_attempts: int = 5
    login_lock_minutes: int = 15
    host: str = PRODUCTION_HOST
    port: int = 8000

    # Признак production фиксируется при сборке настроек и не меняется.
    _production: bool = PrivateAttr(default=False)

    def model_post_init(self, __context: object) -> None:
        """Запомнить среду: строгие проверки уже прошли в валидаторе."""
        self._production = _app_env() == APP_ENV_PRODUCTION

    @model_validator(mode="after")
    def _validate_production(self) -> Self:
        """При `APP_ENV=production` запретить небезопасные значения.

        Тестовый режим в production недопустим: маршрут намеренной ошибки не
        должен существовать в боевой сборке. Cookie без `Secure`, короткий
        секрет и прослушивание не петлевого адреса тоже отклоняются.
        """
        if _validated_app_env() != APP_ENV_PRODUCTION:
            return self
        if _env_flag("TESTING"):
            raise ValueError("TESTING must be disabled when APP_ENV=production")
        if self.cookie_secure is not True:
            raise ValueError("COOKIE_SECURE must be true when APP_ENV=production")
        if len(self.session_secret) < SESSION_SECRET_MIN_LENGTH:
            raise ValueError(
                "SESSION_SECRET must be at least "
                f"{SESSION_SECRET_MIN_LENGTH} characters when APP_ENV=production"
            )
        if self.host != PRODUCTION_HOST:
            raise ValueError(f"HOST must be {PRODUCTION_HOST} when APP_ENV=production")
        return self

    @property
    def production(self) -> bool:
        """Настройки собраны для боевого контура."""
        return self._production

    @property
    def testing(self) -> bool:
        """Тестовый режим: только вне production и только по `TESTING`."""
        return not self._production and _env_flag("TESTING")


class WorkerSettings(_ProcessSettings):
    """Настройки worker: оба рабочих подключения, без секретов и миграций.

    Worker берёт блокировку и пишет heartbeat под `app_audit`, а соединение
    с базой проверяет под `app_access`. Секрет сессии, миграционное и
    административное подключения процессу не нужны.
    """

    database_url_app_access: str = Field(repr=False)
    database_url_app_audit: str = Field(repr=False)


class ApiSettings(_ProcessSettings):
    """Настройки API первого среза: только подключение роли `app_api`.

    Роль `app_api` не имеет прямого DML на таблицы: она вызывает
    оркестрирующую команду и читает представления. Процессу нужно одно
    рабочее подключение; секрет сессии, аудит, миграции и административная
    строка сюда не попадают.
    """

    database_url_app_api: str = Field(repr=False)


class MigrationSettings(_ProcessSettings):
    """Настройки миграций Alembic: только подключение `erp_migrator`."""

    migration_database_url: str = Field(repr=False)


class BackupSettings(_ProcessSettings):
    """Настройки копирования и восстановления: только административное подключение."""

    backup_admin_database_url: str = Field(repr=False)


def load_app_settings() -> AppSettings:
    """Собрать настройки backend; отсутствие обязательного значения — ошибка."""
    return AppSettings()


def load_api_settings() -> ApiSettings:
    """Собрать настройки API первого среза; нужно подключение `app_api`."""
    return ApiSettings()


def load_worker_settings() -> WorkerSettings:
    """Собрать настройки worker; секрет сессии не требуется."""
    return WorkerSettings()


def load_migration_settings() -> MigrationSettings:
    """Собрать настройки миграций; остальные подключения не читаются."""
    return MigrationSettings()


def load_backup_settings() -> BackupSettings:
    """Собрать настройки копирования; секрет сессии и рабочие роли не нужны."""
    return BackupSettings()
