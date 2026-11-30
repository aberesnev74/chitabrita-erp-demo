"""Проверки входа без базы: пароли, CSRF и закрытая документация API.

Проверки маршрутов входа с живой базой лежат в `tests/integration/test_auth.py`:
им нужны рабочие роли PostgreSQL и таблицы доступа из миграции 0002.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.csrf import issue_csrf_token, validate_csrf_token
from chitabrita_erp.auth.passwords import hash_password, verify_password
from chitabrita_erp.config import AppSettings, load_app_settings
from chitabrita_erp.db import AppEngines

# Заведомо недоступная база: соединение отклоняется сразу.
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://dev:dev@127.0.0.1:1/none"


@pytest.fixture(scope="module")
def settings() -> AppSettings:
    """Настройки приложения из окружения; секрет сессии создаётся только для тестов."""
    os.environ.setdefault("SESSION_SECRET", secrets.token_urlsafe(32))
    os.environ.setdefault("TESTING", "true")
    return load_app_settings()


@pytest.fixture
def broken_engines() -> Iterator[AppEngines]:
    """Движки без подключения: проверка поведения при недоступной базе."""
    engine = create_engine(
        UNREACHABLE_DATABASE_URL,
        connect_args={"connect_timeout": 1},
    )
    try:
        yield AppEngines(access=engine, audit=engine)
    finally:
        engine.dispose()


def test_hash_password_is_argon2id_and_salted() -> None:
    first = hash_password("correct horse battery staple")
    second = hash_password("correct horse battery staple")
    assert first.startswith("$argon2id$")
    assert first != second
    assert "correct horse battery staple" not in first
    assert verify_password("correct horse battery staple", first) is True


def test_verify_password_rejects_wrong_and_broken_hash() -> None:
    stored = hash_password("secret-value")
    assert verify_password("other-value", stored) is False
    assert verify_password("secret-value", "not-a-hash") is False
    assert verify_password("secret-value", "") is False


def test_csrf_token_is_bound_to_session() -> None:
    first = issue_csrf_token("session-one")
    assert first == issue_csrf_token("session-one")
    assert first != issue_csrf_token("session-two")
    assert validate_csrf_token("session-one", first) is True
    assert validate_csrf_token("session-two", first) is False
    assert validate_csrf_token("session-one", "") is False
    assert validate_csrf_token("", first) is False


def test_csrf_rejects_non_ascii_oversized_and_modified_tokens() -> None:
    """Не-ASCII, слишком длинный и изменённый токен отклоняются без исключения."""
    token = issue_csrf_token("session-one")
    assert validate_csrf_token("session-one", "абв") is False
    assert validate_csrf_token("session-one", "\ud800") is False
    assert validate_csrf_token("session-one", "x" * 4096) is False
    assert validate_csrf_token("session-one", token.upper()) is False


def test_api_documentation_disabled(
    settings: AppSettings, broken_engines: AppEngines
) -> None:
    """В R0 `/docs`, `/redoc` и `/openapi.json` не публикуются."""
    app = create_app(settings, broken_engines)
    with TestClient(app) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404


def test_index_redirects_to_login_without_db(
    settings: AppSettings, broken_engines: AppEngines
) -> None:
    app = create_app(settings, broken_engines)
    with TestClient(app) as client:
        response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"
