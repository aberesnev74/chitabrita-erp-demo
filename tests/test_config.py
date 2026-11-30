"""Настройки: секрет сессии не может быть пустым или короче 32 символов."""

import secrets

import pytest
from pydantic import ValidationError

from chitabrita_erp.config import SESSION_SECRET_MIN_LENGTH, AppSettings

DATABASE_URL = "postgresql+psycopg://user:password@db:5432/chitabrita_test"


def make_settings(session_secret: str) -> AppSettings:
    """Собрать настройки приложения без чтения окружения.

    Административного и миграционного подключений у backend нет: у класса
    только рабочие строки, секрет сессии и параметры входа.
    """
    return AppSettings(
        database_url_app_access=DATABASE_URL,
        database_url_app_audit=DATABASE_URL,
        session_secret=session_secret,
    )


@pytest.mark.parametrize("short_secret", ["", "x", "x" * (SESSION_SECRET_MIN_LENGTH - 1)])
def test_session_secret_rejects_empty_and_short(short_secret: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(short_secret)


def test_session_secret_accepts_minimum_length() -> None:
    secret = secrets.token_urlsafe(32)
    assert len(secret) >= SESSION_SECRET_MIN_LENGTH
    assert make_settings(secret).session_secret == secret


def test_session_secret_boundary_is_exactly_32_characters() -> None:
    """Граница ровно 32 символа: 32 принимается, 31 отклоняется."""
    accepted = "x" * SESSION_SECRET_MIN_LENGTH
    assert len(accepted) == 32
    assert make_settings(accepted).session_secret == accepted

    rejected = "x" * (SESSION_SECRET_MIN_LENGTH - 1)
    assert len(rejected) == 31
    with pytest.raises(ValidationError):
        make_settings(rejected)


def test_rejected_secret_is_not_echoed() -> None:
    secret = "short-secret-value"
    with pytest.raises(ValidationError) as error:
        make_settings(secret)
    assert secret not in str(error.value)
