"""Единая настройка журналов: JSON-строки и маскирование секретов.

Секрет сессии и пароль внутри строки подключения не должны попадать в журнал
ни при обычной записи, ни в тексте исключения. Фильтр `SecretRedactionFilter`
заменяет значение `SESSION_SECRET`, пароль в `password=...` и пароль внутри
URL вида `postgresql://user:пароль@host` на `***`.

Фильтр подключается к корневому логгеру и логгеру `sqlalchemy`, а также к
собственному обработчику. Фильтры логгера действуют только на записи,
созданные самим логгером, поэтому обработчик фильтрует и записи дочерних
логгеров, которые доходят до него через propagate.

Access-лог `uvicorn` содержит строку запроса и, при нестандартном формате,
заголовки. Дочерний фильтр `AccessLogRedactionFilter` дополнительно скрывает
заголовки `Authorization` и `Cookie`, а также значения query-параметров
`token`, `key` и `password`. Если фильтр к access-логгеру подключить нельзя,
access-лог отключается: незамаскированные строки в журнал не попадают.
"""

from __future__ import annotations

import json
import logging
import os
import re
import traceback
from datetime import UTC, datetime
from typing import IO

# Что подставляется вместо секрета и пароля.
REDACTED = "***"

# Имя переменной окружения с секретом сессии.
SESSION_SECRET_ENV = "SESSION_SECRET"

# Логгеры `uvicorn`, к которым подключается маскирование.
UVICORN_ACCESS_LOGGER = "uvicorn.access"
UVICORN_ERROR_LOGGER = "uvicorn.error"

# Уровень журнала приложения: обычные события, без отладочных подробностей.
LOG_LEVEL = logging.INFO

# URL со встроенными учётными данными: `scheme://user:password@host`.
# Логин может отсутствовать (`scheme://:password@host`), пароль тогда тоже
# маскируется: пустое имя не делает строку безопасной.
_URL_PASSWORD = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^:/@\s]*):(?P<password>[^@/\s]*)@"
)

# Пары «ключ — значение» с паролем в тексте ошибки, параметрах подключения
# и словарях: `password=...`, `password='...'`, `password: ...`,
# `{'password': '...'}`. Ключ может быть в кавычках, разделитель — `=` или
# `:`, значение — в кавычках или без них.
_PASSWORD_VALUE = re.compile(
    r"""(?ix)
    (?P<prefix>
        (?P<key_quote>['"]?)
        \b(?:password|passwd|pwd)\b
        (?P=key_quote)
        \s*(?:=|:)\s*
    )
    (?P<value_quote>['"]?)
    (?P<value>[^\s&;,'"}\]]+)
    (?P=value_quote)
    """
)


# Секретные query-параметры в строке запроса access-лога:
# `?token=...`, `&key=...`, `&password=...`. Значение заканчивается на `&`,
# пробеле, кавычке или угловой скобке.
_ACCESS_QUERY_SECRET = re.compile(
    r"""(?ix)
    (?P<prefix>[?&](?:token|key|password)=)
    (?P<value>[^&\s"'<>]+)
    """
)

# Заголовки авторизации и сессии: `Authorization: Bearer ...`,
# `'cookie': 'session=...'`, `authorization=...`. Значение в кавычках
# маскируется до закрывающей кавычки, без кавычек — до конца строки.
_ACCESS_HEADER_SECRET = re.compile(
    r"""(?ix)
    (?P<prefix>
        (?P<key_quote>['"]?)
        \b(?:authorization|proxy-authorization|cookie|set-cookie)\b
        (?P=key_quote)
        \s*(?:=|:)\s*
    )
    (?:
        (?P<value_quote>['"])(?P<quoted>[^'"]*)(?P=value_quote)
        |
        (?P<plain>[^\r\n]+)
    )
    """
)


def _mask_password(match: re.Match[str]) -> str:
    """Заменить значение пароля, сохранив кавычки и разделитель."""
    quote = match.group("value_quote")
    return f"{match.group('prefix')}{quote}{REDACTED}{quote}"


def _redact_text(text: str, secrets: tuple[str, ...]) -> str:
    """Заменить секреты и пароли в строке на `***`."""
    if not text:
        return text
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    text = _URL_PASSWORD.sub(lambda match: f"{match.group('prefix')}:{REDACTED}@", text)
    return _PASSWORD_VALUE.sub(_mask_password, text)


def _mask_header(match: re.Match[str]) -> str:
    """Заменить значение заголовка, сохранив кавычки и разделитель."""
    prefix = match.group("prefix")
    quote = match.group("value_quote")
    if quote:
        return f"{prefix}{quote}{REDACTED}{quote}"
    return f"{prefix}{REDACTED}"


def _redact_access_text(text: str, secrets: tuple[str, ...]) -> str:
    """Замаскировать в строке access-лога секреты, заголовки и query-параметры."""
    text = _redact_text(text, secrets)
    text = _ACCESS_QUERY_SECRET.sub(lambda match: f"{match.group('prefix')}{REDACTED}", text)
    return _ACCESS_HEADER_SECRET.sub(_mask_header, text)


class SecretRedactionFilter(logging.Filter):
    """Скрыть секрет сессии и пароли в сообщении и тексте исключения."""

    def __init__(self, secret: str | None = None) -> None:
        super().__init__()
        # Явное значение удобно тестам; в приложении секрет читается из окружения.
        self._secret = secret

    def _secret_values(self) -> tuple[str, ...]:
        """Действующие секреты: явный и текущее значение `SESSION_SECRET`."""
        values: list[str] = []
        if self._secret:
            values.append(self._secret)
        environment_secret = os.environ.get(SESSION_SECRET_ENV)
        if environment_secret and environment_secret not in values:
            values.append(environment_secret)
        return tuple(values)

    def filter(self, record: logging.LogRecord) -> bool:
        """Отредактировать запись на месте; запись всегда пропускается дальше."""
        secrets = self._secret_values()
        message = record.getMessage()
        redacted_message = _redact_text(message, secrets)
        if redacted_message != message:
            # Готовое сообщение заменяет шаблон и аргументы: повторного
            # форматирования с прежними аргументами не будет.
            record.msg = redacted_message
            record.args = ()

        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text, secrets)
        elif record.exc_info and record.exc_info[0] is not None:
            exception_type, exception_value, exception_traceback = record.exc_info
            formatted = "".join(
                traceback.format_exception(exception_type, exception_value, exception_traceback)
            )
            record.exc_text = _redact_text(formatted, secrets)
        return True


class AccessLogRedactionFilter(SecretRedactionFilter):
    """Скрыть в access-логе секрет сессии, заголовки и query-параметры.

    Наследует маскирование секрета и паролей и дополнительно заменяет
    значения `Authorization`, `Cookie`, `Set-Cookie` и query-параметров
    `token`, `key`, `password` на `***`.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Отредактировать access-запись на месте; запись всегда пропускается."""
        super().filter(record)
        secrets = self._secret_values()
        message = record.getMessage()
        redacted_message = _redact_access_text(message, secrets)
        if redacted_message != message:
            record.msg = redacted_message
            record.args = ()
        # Трассировка обрабатывается тем же фильтром: в тексте исключения
        # тоже бывают строка запроса и заголовки.
        if record.exc_text:
            record.exc_text = _redact_access_text(record.exc_text, secrets)
        return True


class JsonLogFormatter(logging.Formatter):
    """JSON-строка журнала: время, уровень, событие, сообщение."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, str] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "event": record.name,
            "message": record.getMessage(),
        }
        if record.exc_text:
            payload["exception"] = record.exc_text
        elif record.exc_info and record.exc_info[0] is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class JsonStreamHandler(logging.StreamHandler[IO[str]]):
    """Потоковый обработчик приложения.

    Метка `chitabrita_handler` позволяет при повторной настройке заменить
    только собственный обработчик и не трогать чужие (например, pytest).
    """

    chitabrita_handler = True


def _replace_filter(logger: logging.Logger, redaction: logging.Filter) -> None:
    """Оставить ровно один фильтр маскирования: повторная настройка не копит их."""
    for existing in list(logger.filters):
        if isinstance(existing, SecretRedactionFilter):
            logger.removeFilter(existing)
    logger.addFilter(redaction)


def configure_logging(stream: IO[str]) -> None:
    """Настроить JSON-журнал приложения с маскированием секретов.

    Прежний обработчик приложения заменяется; посторонние обработчики
    корневого логгера остаются. Фильтр ставится на корневой логгер, логгер
    SQLAlchemy и обработчик.
    """
    redaction = SecretRedactionFilter()
    handler = JsonStreamHandler(stream)
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(redaction)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, "chitabrita_handler", False):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(LOG_LEVEL)
    _replace_filter(root, redaction)
    _replace_filter(logging.getLogger("sqlalchemy"), redaction)


def _attach_uvicorn_logger(
    logger: logging.Logger, redaction: logging.Filter, stream: IO[str]
) -> bool:
    """Подключить маскирование и обработчик к логгеру `uvicorn`.

    Возвращает `False`, если фильтр подключить не удалось: тогда вызывающий
    код решает, отключать ли логгер целиком. Частично добавленный обработчик
    снимается, чтобы не писать мимо фильтра.
    """
    handler = JsonStreamHandler(stream)
    try:
        handler.setFormatter(JsonLogFormatter())
        handler.addFilter(redaction)
        for existing in list(logger.handlers):
            if getattr(existing, "chitabrita_handler", False):
                logger.removeHandler(existing)
        logger.addHandler(handler)
        logger.setLevel(LOG_LEVEL)
        logger.propagate = False
        _replace_filter(logger, redaction)
    except Exception:  # noqa: BLE001 — любая ошибка подключения считается отказом
        logger.removeHandler(handler)
        return False
    return True


def configure_uvicorn_logging(stream: IO[str]) -> None:
    """Настроить журналы `uvicorn` с маскированием секретов.

    Фильтр ставится на `uvicorn.access` и `uvicorn.error`. Access-лог содержит
    строку запроса, поэтому без маскирования он не выпускается: если фильтр
    подключить не удалось, access-логгер отключается целиком.
    """
    redaction = AccessLogRedactionFilter()
    access = logging.getLogger(UVICORN_ACCESS_LOGGER)
    error = logging.getLogger(UVICORN_ERROR_LOGGER)

    if not _attach_uvicorn_logger(access, redaction, stream):
        # Безопасно замаскировать access-лог не получилось — лучше молчать.
        access.disabled = True
    _attach_uvicorn_logger(error, redaction, stream)
