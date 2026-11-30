"""Проверки приложения при живой тестовой базе.

Фикстура `settings` и провижининг ролей приходят из `tests/integration/conftest.py`:
без рабочих ролей PostgreSQL готовность приложения не проверить.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from chitabrita_erp.app import create_app
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines, build_app_engines


@pytest.fixture
def engines(settings: AppSettings) -> Iterator[AppEngines]:
    app_engines = build_app_engines(settings)
    try:
        yield app_engines
    finally:
        app_engines.access.dispose()
        app_engines.audit.dispose()


def test_ready_ok_with_db(settings: AppSettings, engines: AppEngines) -> None:
    with TestClient(create_app(settings, engines)) as client:
        response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_index_requires_login_with_live_db(settings: AppSettings, engines: AppEngines) -> None:
    with TestClient(create_app(settings, engines)) as client:
        response = client.get("/", follow_redirects=False)
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"
