"""Страница состояния: роль manager, heartbeat и последняя копия (Task 11).

Тесты идут на живой тестовой базе: проверка роли читает `access.user_roles`,
heartbeat — `audit.worker_heartbeat`. Часы подменяются фикстурой `clock`:
`heartbeat_age_seconds` читает время через `worker.heartbeat.utcnow`, поэтому
устаревание проверяется без изменения системного времени.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from chitabrita_erp import status as status_module
from chitabrita_erp.app import create_app
from chitabrita_erp.auth.create_user import create_user
from chitabrita_erp.config import AppSettings, MigrationSettings
from chitabrita_erp.db import AppEngines, build_app_engines, create_migration_engine
from chitabrita_erp.worker import heartbeat as heartbeat_module
from chitabrita_erp.worker import write_heartbeat

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# HTTPS в тестовом клиенте: безопасная cookie должна отправляться обратно.
BASE_URL = "https://testserver"


@dataclass(frozen=True)
class UserRecord:
    """Пользователь на время одного теста и клиент, под которым он входит."""

    id: int
    name: str
    password: str
    client: TestClient

    def login(self) -> None:
        """Войти под этим пользователем, заменив cookie сессии в клиенте."""
        response = self.client.post(
            "/login", data={"username": self.name, "password": self.password}
        )
        assert response.status_code == 303


class FakeClock:
    """Сдвигаемые часы для проверки устаревания heartbeat."""

    def __init__(self) -> None:
        self._offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self._offset

    def advance(self, seconds: float) -> None:
        self._offset += timedelta(seconds=seconds)


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Чистый цикл миграций до head."""
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")
        engine.dispose()


@pytest.fixture(scope="module")
def engines(settings: AppSettings, migrated: Engine) -> Iterator[AppEngines]:
    app_engines = build_app_engines(settings)
    try:
        yield app_engines
    finally:
        app_engines.access.dispose()
        app_engines.audit.dispose()


@pytest.fixture
def client(settings: AppSettings, engines: AppEngines) -> Iterator[TestClient]:
    """Клиент без перехода по редиректам: видны коды 303 и 403."""
    app = create_app(settings, engines)
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
def make_user(client: TestClient, engines: AppEngines) -> Iterator[Callable[[str], UserRecord]]:
    """Фабрика пользователей с ролью; после теста пользователи удаляются."""
    created: list[str] = []

    def factory(role: str) -> UserRecord:
        name = f"status-{uuid4().hex[:12]}"
        password = secrets.token_urlsafe(18)
        with engines.access.begin() as connection:
            user_id = create_user(connection, name, password, role=role)
        created.append(name)
        return UserRecord(id=user_id, name=name, password=password, client=client)

    try:
        yield factory
    finally:
        with engines.access.begin() as connection:
            for name in created:
                connection.execute(
                    text("DELETE FROM access.login_attempts WHERE username = :name"),
                    {"name": name},
                )
                # Сессии и роли пользователя удаляются каскадом.
                connection.execute(
                    text("DELETE FROM access.users WHERE name = :name"),
                    {"name": name},
                )


@pytest.fixture
def manager(make_user: Callable[[str], UserRecord]) -> UserRecord:
    """Пользователь с ролью manager, уже вошедший в клиент."""
    user = make_user("manager")
    user.login()
    return user


@pytest.fixture
def worker_user(make_user: Callable[[str], UserRecord]) -> UserRecord:
    """Пользователь без роли manager: вход выполняется внутри теста."""
    return make_user("worker")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(heartbeat_module, "utcnow", fake.now)
    return fake


@pytest.fixture
def worker_name() -> str:
    return f"worker-{uuid4().hex[:12]}"


def test_status_redirects_to_login_without_session(settings: AppSettings, engines: AppEngines) -> None:
    app = create_app(settings, engines)
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as anonymous:
        response = anonymous.get("/status")
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"


def test_status_requires_manager_role(
    client: TestClient, manager: UserRecord, worker_user: UserRecord
) -> None:
    """Manager видит страницу, пользователь без роли manager получает 403."""
    assert client.get("/status").status_code == 200

    worker_user.login()
    assert client.get("/status").status_code == 403


def test_status_shows_database_connection(client: TestClient, manager: UserRecord) -> None:
    response = client.get("/status")
    assert response.status_code == 200
    assert "доступна" in response.text


def test_status_shows_stale_heartbeat(
    client: TestClient,
    manager: UserRecord,
    clock: FakeClock,
    engines: AppEngines,
    worker_name: str,
) -> None:
    with engines.audit.begin() as connection:
        write_heartbeat(connection, worker_name)
    clock.advance(600)

    response = client.get("/status")
    assert response.status_code == 200
    assert worker_name in response.text
    assert "устарел" in response.text


def test_status_shows_fresh_heartbeat(
    client: TestClient,
    manager: UserRecord,
    clock: FakeClock,
    engines: AppEngines,
    worker_name: str,
) -> None:
    with engines.audit.begin() as connection:
        write_heartbeat(connection, worker_name)
    clock.advance(10)

    response = client.get("/status")
    assert response.status_code == 200
    assert "свежий" in response.text


def test_status_shows_unconfirmed_backup(
    client: TestClient,
    manager: UserRecord,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Проверка копии не подтверждена: статус и время видны на странице."""
    status_file = tmp_path / "last_backup.json"
    status_file.write_text(
        json.dumps(
            {
                "status": "RESTORE_FAILED",
                "checked_at": "2026-11-18T12:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(status_module, "BACKUP_STATUS_FILE", status_file)
    monkeypatch.setattr(status_module, "BACKUP_DIRECTORY", tmp_path)

    response = client.get("/status")
    assert response.status_code == 200
    assert "не подтверждена" in response.text
    assert "18.11.2026 12:00" in response.text


def test_status_shows_confirmed_backup(
    client: TestClient,
    manager: UserRecord,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    status_file = tmp_path / "last_backup.json"
    status_file.write_text(
        json.dumps(
            {
                "status": "RESTORE_OK",
                "dump": "chitabrita_test_example.dump",
                "created_at": "2026-11-18T13:30:00+00:00",
                "checked_at": "2026-11-18T13:31:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(status_module, "BACKUP_STATUS_FILE", status_file)
    monkeypatch.setattr(status_module, "BACKUP_DIRECTORY", tmp_path)

    response = client.get("/status")
    assert response.status_code == 200
    assert "подтверждена" in response.text
    assert "18.11.2026 13:30" in response.text


def test_status_marks_dump_without_check_as_unconfirmed(
    client: TestClient,
    manager: UserRecord,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Файл копии без записи проверки не считается успешной копией."""
    (tmp_path / "chitabrita_test_example.dump").write_bytes(b"dump")
    monkeypatch.setattr(status_module, "BACKUP_STATUS_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(status_module, "BACKUP_DIRECTORY", tmp_path)

    response = client.get("/status")
    assert response.status_code == 200
    assert "не подтверждена" in response.text
    assert "chitabrita_test_example.dump" in response.text
