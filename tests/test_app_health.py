"""Проверки приложения без базы: живость, недоступная база и главная.

Тест готовности при доступной базе лежит в `tests/integration/test_app_health.py`:
ему нужны рабочие роли PostgreSQL, которые готовит фикстура интеграционных тестов.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from chitabrita_erp.app import create_app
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
    """Движки, которые не могут подключиться: проверка отказа базы."""
    engine = create_engine(
        UNREACHABLE_DATABASE_URL,
        connect_args={"connect_timeout": 1},
    )
    try:
        yield AppEngines(access=engine, audit=engine)
    finally:
        engine.dispose()


def make_client(settings: AppSettings, engines: AppEngines) -> TestClient:
    return TestClient(create_app(settings, engines))


def test_live_works_without_db(settings: AppSettings, broken_engines: AppEngines) -> None:
    with make_client(settings, broken_engines) as client:
        response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_fails_without_db(settings: AppSettings, broken_engines: AppEngines) -> None:
    with make_client(settings, broken_engines) as client:
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_index_requires_login(settings: AppSettings, broken_engines: AppEngines) -> None:
    with make_client(settings, broken_engines) as client:
        response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"


def test_templates_have_mobile_layout(
    settings: AppSettings, broken_engines: AppEngines
) -> None:
    app = create_app(settings, broken_engines)
    html = app.state.templates.get_template("index.html").render()
    assert 'name="viewport"' in html
    assert "width=device-width" in html
    assert 'class="button"' in html
