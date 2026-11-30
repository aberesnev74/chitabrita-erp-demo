"""Настройки API первого среза: ровно одно подключение роли `app_api`.

Роль `app_api` не имеет прямого DML на таблицы: она вызывает оркестрирующую
команду и читает представления. Поэтому процессу нужно одно рабочее
подключение, а строка с паролем не должна попадать в представление.
"""

from __future__ import annotations

import pytest
from sqlalchemy.engine import URL

from chitabrita_erp import db
from chitabrita_erp.config import ApiSettings
from chitabrita_erp.db import CONNECT_TIMEOUT_SECONDS, create_api_engine

API_URL = "postgresql+psycopg://app_api:pw@127.0.0.1:5432/chitabrita"


def make_api_settings() -> ApiSettings:
    """Собрать настройки API без чтения окружения."""
    return ApiSettings(database_url_app_api=API_URL)


def test_api_settings_have_only_api_url() -> None:
    """У процесса нет секрета сессии, аудита, миграций и административной строки."""
    settings = make_api_settings()

    assert set(ApiSettings.model_fields) == {"database_url_app_api"}
    assert settings.database_url_app_api == API_URL


def test_api_settings_repr_hides_url() -> None:
    """Строка подключения с паролем не печатается в представлении."""
    settings = make_api_settings()

    text = repr(settings)

    assert API_URL not in text
    assert "pw" not in text


def test_create_api_engine_uses_connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Движок строится из строки `app_api` с тайм-аутом подключения."""
    captured: dict[str, object] = {}

    def fake_create_engine(url: str | URL, **kwargs: object) -> object:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(db, "create_engine", fake_create_engine)

    create_api_engine(make_api_settings())

    assert captured["url"] == API_URL
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["connect_args"] == {"connect_timeout": CONNECT_TIMEOUT_SECONDS}
    assert kwargs["pool_pre_ping"] is True
    assert kwargs["echo"] is False
