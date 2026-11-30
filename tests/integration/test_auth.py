"""Вход, сессии, роли и CSRF на живой тестовой базе (Task 8).

Проверяется правило R0: `POST /login` освобождён от CSRF; `POST /logout`
и последующие записи под сессией требуют действующий токен. В базе хранится
только хеш токена сессии, пароль — только хешем Argon2id.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, text

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.create_user import create_user
from chitabrita_erp.auth.create_user import main as create_user_main
from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.auth.sessions import (
    authenticate,
    create_session,
    hash_session_token,
    user_has_role,
)
from chitabrita_erp.config import AppSettings, MigrationSettings
from chitabrita_erp.db import AppEngines, build_app_engines, create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# HTTPS в тестовом клиенте: безопасная cookie должна отправляться обратно.
BASE_URL = "https://testserver"

CRUD_TABLES: tuple[str, ...] = ("users", "sessions", "login_attempts", "user_roles")
READ_WRITE_TABLES: tuple[str, ...] = ("roles",)


@dataclass(frozen=True)
class UserRecord:
    """Пользователь, созданный на время одного теста."""

    id: int
    name: str
    password: str


class LoggedInClient:
    """Клиент с действующей сессией и готовым CSRF-токеном."""

    def __init__(self, client: TestClient, csrf_token: str) -> None:
        self.client = client
        self.csrf = csrf_token

    def get(self, url: str, **kwargs: object) -> Response:
        return self.client.get(url, **kwargs)  # type: ignore[arg-type]

    def post(self, url: str, **kwargs: object) -> Response:
        return self.client.post(url, **kwargs)  # type: ignore[arg-type]


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Чистый цикл миграций до head.

    Повторный провижининг ролей после миграций не выполняется: миграция 0002
    сама выдаёт `app_access` права на схему, последовательности и таблицы.
    Так проверяется доступ на чистой базе, где роли созданы до схем.
    """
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
def user(engines: AppEngines) -> Iterator[UserRecord]:
    """Уникальный пользователь на тест; после теста удаляется вместе с сессиями."""
    name = f"test-{uuid4().hex[:12]}"
    password = secrets.token_urlsafe(18)
    with engines.access.begin() as connection:
        user_id = create_user(connection, name, password, role="tester")
    try:
        yield UserRecord(id=user_id, name=name, password=password)
    finally:
        with engines.access.begin() as connection:
            connection.execute(
                text("DELETE FROM access.login_attempts WHERE username = :name"),
                {"name": name},
            )
            connection.execute(
                text("DELETE FROM access.users WHERE id = :user_id"),
                {"user_id": user_id},
            )


@pytest.fixture
def logged_in(client: TestClient, user: UserRecord) -> LoggedInClient:
    response = client.post(
        "/login", data={"username": user.name, "password": user.password}
    )
    assert response.status_code == 303
    session_token = client.cookies["session"]
    return LoggedInClient(client, issue_csrf_token(session_token))


@contextmanager
def client_with_session(
    settings: AppSettings, engines: AppEngines, token: str
) -> Iterator[TestClient]:
    """Клиент с заранее заданной cookie сессии, открытый как контекстный менеджер."""
    app = create_app(settings, engines)
    with TestClient(
        app,
        base_url=BASE_URL,
        follow_redirects=False,
        cookies={"session": token},
    ) as test_client:
        yield test_client


def test_get_login_page(client: TestClient) -> None:
    response = client.get("/login")
    assert response.status_code == 200
    assert 'action="/login"' in response.text


def test_wrong_password_rejected(client: TestClient, user: UserRecord) -> None:
    response = client.post(
        "/login", data={"username": user.name, "password": "wrong-password"}
    )
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


def test_correct_password_sets_secure_cookies(
    settings: AppSettings, engines: AppEngines, user: UserRecord
) -> None:
    # CI задаёт COOKIE_SECURE=false; сценарий проверяет именно безопасную
    # cookie, поэтому клиент создаётся с явным cookie_secure=True, а не
    # зависит от окружения раннера.
    secure_settings = settings.model_copy(update={"cookie_secure": True})
    app = create_app(secure_settings, engines)
    with TestClient(
        app, base_url=BASE_URL, follow_redirects=False
    ) as secure_client:
        response = secure_client.post(
            "/login", data={"username": user.name, "password": user.password}
        )
    cookie = response.headers["set-cookie"]
    assert response.status_code == 303
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
    assert "Secure" in cookie


def test_session_table_stores_only_token_hash(
    client: TestClient, user: UserRecord, engines: AppEngines
) -> None:
    response = client.post(
        "/login", data={"username": user.name, "password": user.password}
    )
    assert response.status_code == 303
    session_token = client.cookies["session"]
    with engines.access.connect() as connection:
        stored = connection.execute(
            text("SELECT token_hash FROM access.sessions WHERE token_hash = :hash"),
            {"hash": hash_session_token(session_token)},
        ).scalar()
        raw_rows = connection.execute(
            text("SELECT count(*) FROM access.sessions WHERE token_hash = :token"),
            {"token": session_token},
        ).scalar()
    assert stored == hash_session_token(session_token)
    assert session_token not in str(stored)
    assert raw_rows == 0


def test_expired_session_rejected(
    user: UserRecord, engines: AppEngines, settings: AppSettings
) -> None:
    with engines.access.begin() as connection:
        expired_token = create_session(connection, user.id, ttl_minutes=-1)
    with client_with_session(settings, engines, expired_token) as expired_client:
        response = expired_client.get("/")
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"


def test_tampered_cookie_rejected(
    settings: AppSettings, engines: AppEngines
) -> None:
    with client_with_session(settings, engines, "tampered-session-token") as other:
        response = other.get("/")
    assert response.status_code in (302, 303)
    assert response.headers["location"] == "/login"


def test_cookie_after_logout_rejected(logged_in: LoggedInClient) -> None:
    response = logged_in.post("/logout", data={"csrf_token": logged_in.csrf})
    assert response.status_code == 303
    assert logged_in.get("/").status_code in (302, 303)


def test_logout_revokes_session_server_side(
    logged_in: LoggedInClient, settings: AppSettings, engines: AppEngines
) -> None:
    session_token = logged_in.client.cookies["session"]
    response = logged_in.post("/logout", data={"csrf_token": logged_in.csrf})
    assert response.status_code == 303
    with client_with_session(settings, engines, session_token) as replay_client:
        assert replay_client.get("/").status_code in (302, 303)


def test_logout_requires_csrf(logged_in: LoggedInClient) -> None:
    assert logged_in.post("/logout").status_code == 403
    assert logged_in.post("/logout", data={"csrf_token": "not-a-token"}).status_code == 403


def test_logout_with_non_ascii_csrf_rejected(logged_in: LoggedInClient) -> None:
    """Не-ASCII токен даёт 403, а не 500."""
    response = logged_in.post("/logout", data={"csrf_token": "абв"})
    assert response.status_code == 403


def test_unknown_user_and_wrong_password_give_same_response(
    client: TestClient, user: UserRecord
) -> None:
    unknown = client.post(
        "/login",
        data={"username": f"missing-{uuid4().hex}", "password": "some-password"},
    )
    wrong = client.post(
        "/login", data={"username": user.name, "password": "some-password"}
    )
    assert unknown.status_code == 401
    assert wrong.status_code == 401
    assert unknown.headers["content-type"] == wrong.headers["content-type"]
    assert "Неверное имя или пароль." in unknown.text
    assert "Неверное имя или пароль." in wrong.text


def test_unknown_user_runs_password_verification(
    user: UserRecord, engines: AppEngines, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Для несуществующего имени Argon2 всё равно считается: время не выдаёт имя."""
    calls: list[str] = []

    def fake_verify(password: str, stored: str) -> bool:
        calls.append(password)
        return False

    monkeypatch.setattr("chitabrita_erp.auth.sessions.verify_password", fake_verify)
    with engines.access.begin() as connection:
        unknown = authenticate(connection, f"missing-{uuid4().hex}", "some-password")
        wrong = authenticate(connection, user.name, "some-password")
    assert unknown is None
    assert wrong is None
    assert len(calls) == 2


def test_login_blocked_after_max_attempts(
    client: TestClient, user: UserRecord, settings: AppSettings
) -> None:
    for _ in range(settings.login_max_attempts):
        response = client.post(
            "/login", data={"username": user.name, "password": "wrong-password"}
        )
        assert response.status_code == 401
    blocked = client.post(
        "/login", data={"username": user.name, "password": user.password}
    )
    assert blocked.status_code == 429


def test_user_has_role(user: UserRecord, engines: AppEngines) -> None:
    with engines.access.connect() as connection:
        assert user_has_role(connection, user.id, "tester") is True
        assert user_has_role(connection, user.id, "admin") is False


def test_migration_grants_schema_usage_without_reprovisioning(
    engines: AppEngines,
) -> None:
    """USAGE на схему доступа выдаёт миграция, повторный провижининг не нужен."""
    with engines.access.connect() as connection:
        usage = connection.execute(
            text("SELECT has_schema_privilege('app_access', 'access', 'USAGE')")
        ).scalar()
        readable = connection.execute(text("SELECT count(*) FROM access.users")).scalar()
    assert usage is True
    assert readable is not None


def test_app_access_has_expected_table_privileges(engines: AppEngines) -> None:
    with engines.access.connect() as connection:
        for table in CRUD_TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                granted = connection.execute(
                    text("SELECT has_table_privilege('app_access', :table, :privilege)"),
                    {"table": f"access.{table}", "privilege": privilege},
                ).scalar()
                assert granted is True, f"{table}:{privilege}"
        for table in READ_WRITE_TABLES:
            for privilege in ("SELECT", "INSERT"):
                granted = connection.execute(
                    text("SELECT has_table_privilege('app_access', :table, :privilege)"),
                    {"table": f"access.{table}", "privilege": privilege},
                ).scalar()
                assert granted is True, f"{table}:{privilege}"


def test_create_user_hashes_password_and_assigns_role(
    user: UserRecord, engines: AppEngines
) -> None:
    with engines.access.connect() as connection:
        stored_hash = connection.execute(
            text("SELECT password_hash FROM access.users WHERE id = :user_id"),
            {"user_id": user.id},
        ).scalar()
    assert stored_hash is not None
    assert stored_hash.startswith("$argon2id$")
    assert user.password not in stored_hash


def test_create_user_cli_reads_password_hidden_and_never_prints_it(
    engines: AppEngines,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = f"cli-{uuid4().hex[:12]}"
    password = secrets.token_urlsafe(16)
    monkeypatch.setattr(
        "chitabrita_erp.auth.create_user.getpass.getpass",
        lambda prompt="": password,
    )
    try:
        exit_code = create_user_main(["--name", name, "--role", "tester"])
        captured = capsys.readouterr()
        assert exit_code == 0
        assert password not in captured.out
        assert password not in captured.err
        with engines.access.connect() as connection:
            user_id = connection.execute(
                text("SELECT id FROM access.users WHERE name = :name"),
                {"name": name},
            ).scalar()
            stored_hash = connection.execute(
                text("SELECT password_hash FROM access.users WHERE name = :name"),
                {"name": name},
            ).scalar()
            assert user_id is not None
            assert stored_hash is not None
            assert stored_hash.startswith("$argon2id$")
            assert user_has_role(connection, int(user_id), "tester") is True
    finally:
        with engines.access.begin() as connection:
            connection.execute(
                text("DELETE FROM access.users WHERE name = :name"), {"name": name}
            )


def test_create_user_cli_rejects_mismatched_confirmation(
    engines: AppEngines, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"cli-{uuid4().hex[:12]}"
    answers = iter(["first-value", "second-value"])
    monkeypatch.setattr(
        "chitabrita_erp.auth.create_user.getpass.getpass",
        lambda prompt="": next(answers),
    )
    assert create_user_main(["--name", name]) == 1
    with engines.access.connect() as connection:
        exists = connection.execute(
            text("SELECT count(*) FROM access.users WHERE name = :name"),
            {"name": name},
        ).scalar()
    assert exists == 0
