"""Логи без секретов: JSON-запись и маскирование (Task 11).

Проверяется обычная запись, запись с паролем внутри URL, реальная ошибка
подключения и HTTP-ошибка тестового маршрута. База для этих проверок не
нужна: подключение заведомо недоступно, а страница ошибки не обращается
к движкам.
"""

from __future__ import annotations

import io
import json
import logging
import secrets
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from chitabrita_erp.app import create_app
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines, check_connection
from chitabrita_erp.logging_setup import (
    SecretRedactionFilter,
    configure_logging,
)

# Заведомо недоступный порт: соединение отклоняется сразу, пароль остаётся
# в строке подключения и не должен появиться в журнале.
UNREACHABLE_URL = "postgresql+psycopg://app_audit:S3cr3t@127.0.0.1:1/chitabrita_test"


@pytest.fixture
def secret() -> str:
    """Секрет сессии для теста: длина больше минимума, значение случайное."""
    return "session-secret-" + secrets.token_urlsafe(24)


@pytest.fixture
def log_stream(monkeypatch: pytest.MonkeyPatch, secret: str) -> Iterator[io.StringIO]:
    """Настроенный JSON-журнал в строку; после теста свой обработчик снимается."""
    monkeypatch.setenv("SESSION_SECRET", secret)
    stream = io.StringIO()
    configure_logging(stream)
    try:
        yield stream
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "chitabrita_handler", False):
                root.removeHandler(handler)


@pytest.fixture
def broken_engines() -> Iterator[AppEngines]:
    """Движки недоступной базы: приложение создаётся, но соединений не будет."""
    engine = create_engine(UNREACHABLE_URL, connect_args={"connect_timeout": 1})
    try:
        yield AppEngines(access=engine, audit=engine)
    finally:
        engine.dispose()


def make_settings(session_secret: str) -> AppSettings:
    """Настройки приложения с явными значениями: секретов других процессов нет."""
    return AppSettings(
        database_url_app_access=UNREACHABLE_URL,
        database_url_app_audit=UNREACHABLE_URL,
        session_secret=session_secret,
    )


def test_secret_absent_from_plain_log(log_stream: io.StringIO, secret: str) -> None:
    """Секрет сессии не попадает в обычную запись журнала."""
    logging.getLogger("chitabrita_erp.test").error("login with secret=%s", secret)

    output = log_stream.getvalue()
    assert secret not in output
    assert "***" in output

    entry = json.loads(output.strip().splitlines()[-1])
    assert {"time", "level", "event", "message"} <= set(entry)
    assert entry["level"] == "ERROR"
    assert entry["event"] == "chitabrita_erp.test"


def test_filter_attached_to_root_and_sqlalchemy(log_stream: io.StringIO) -> None:
    """Фильтр стоит на корневом логгере и на логгере SQLAlchemy."""
    for logger_name in ("", "sqlalchemy"):
        filters = logging.getLogger(logger_name).filters
        assert any(isinstance(item, SecretRedactionFilter) for item in filters)


def test_url_password_masked_in_record() -> None:
    """Пароль внутри URL заменяется на `***` прямо в записи."""
    record = logging.LogRecord(
        "app",
        logging.ERROR,
        __file__,
        1,
        "connect postgresql://app:S3cr3t@db:5432/chitabrita_test",
        None,
        None,
    )
    SecretRedactionFilter().filter(record)

    message = record.getMessage()
    assert "S3cr3t" not in message
    assert "app:***@db:5432" in message


@pytest.mark.parametrize(
    "message",
    [
        "dsn password='S3cr3t' user=app",
        'dsn password="S3cr3t" user=app',
        "dsn password: S3cr3t user=app",
        "{'password': 'S3cr3t'}",
        "connect postgresql://:S3cr3t@db:5432/chitabrita_test",
    ],
)
def test_password_forms_masked(message: str) -> None:
    """Пароль маскируется при любом разделителе, кавычках и пустом логине URL."""
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, message, None, None)
    SecretRedactionFilter().filter(record)

    redacted = record.getMessage()
    assert "S3cr3t" not in redacted
    assert "***" in redacted


def test_plain_text_without_secret_is_unchanged() -> None:
    """Текст без пароля и секрета фильтр не меняет."""
    message = "worker heartbeat is fresh; database is available"
    record = logging.LogRecord("app", logging.INFO, __file__, 1, message, None, None)

    SecretRedactionFilter().filter(record)
    assert record.getMessage() == message


def test_real_connection_error_hides_password(log_stream: io.StringIO) -> None:
    """Реальная ошибка подключения записывается в журнал без пароля."""
    engine = create_engine(UNREACHABLE_URL, connect_args={"connect_timeout": 2})
    try:
        assert check_connection(engine) is False
    finally:
        engine.dispose()

    output = log_stream.getvalue()
    assert output, "ошибка подключения должна попасть в журнал"
    assert "S3cr3t" not in output


def test_secret_absent_from_http_error(
    secret: str,
    broken_engines: AppEngines,
    log_stream: io.StringIO,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ошибка тестового маршрута не раскрывает секрет ни в ответе, ни в журнале."""
    monkeypatch.setenv("TESTING", "true")
    app = create_app(make_settings(secret), broken_engines)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/__test__/boom")

    assert response.status_code == 500
    assert secret not in response.text
    assert "S3cr3t" not in response.text

    output = log_stream.getvalue()
    assert output, "ошибка тестового маршрута должна попасть в журнал"
    assert secret not in output
    assert "S3cr3t" not in output


def test_production_app_has_no_fault_route(
    secret: str, broken_engines: AppEngines, monkeypatch: pytest.MonkeyPatch
) -> None:
    """В рабочей сборке тестового маршрута нет: ответ 404."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("TESTING", raising=False)
    # CI задаёт COOKIE_SECURE=false глобально; production требует Secure.
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    monkeypatch.delenv("HOST", raising=False)
    app = create_app(make_settings(secret), broken_engines)
    with TestClient(app) as client:
        assert client.get("/__test__/boom").status_code == 404
