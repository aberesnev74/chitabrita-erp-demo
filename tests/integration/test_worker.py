"""Worker R0-local: единственный экземпляр, heartbeat и устаревание (Task 9).

Проверки идут на живой тестовой базе: блокировка — сессионная advisory-
блокировка PostgreSQL, heartbeat живёт в `audit.worker_heartbeat`, права
выданы `app_audit` миграцией 0003. Роли создаются до миграций фикстурой
`provisioned_roles` из `tests/integration/conftest.py`.

Часы подменяются фикстурой `clock`: `write_heartbeat` и
`heartbeat_age_seconds` читают время через `worker.heartbeat.utcnow`, поэтому
сдвиг не требует изменения системного времени или времени базы.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.pool import NullPool

from chitabrita_erp.config import AppSettings, MigrationSettings
from chitabrita_erp.db import (
    AppEngines,
    build_app_engines,
    create_migration_engine,
)
from chitabrita_erp.worker import (
    WORKER_LOCK_KEY,
    WorkerLoop,
    acquire_worker_lock,
    heartbeat_age_seconds,
    is_stale,
    release_all_worker_locks,
    release_worker_lock,
    write_heartbeat,
)
from chitabrita_erp.worker import heartbeat as heartbeat_module

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Локальная недоступная база: проверка шага должна вернуть False, не зависая.
BROKEN_ACCESS_URL = "postgresql+psycopg://nobody:nobody@127.0.0.1:1/none"


class FakeClock:
    """Сдвигаемые часы: `now()` двигается вместе с `advance`."""

    def __init__(self) -> None:
        self._offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(UTC) + self._offset

    def advance(self, seconds: float) -> None:
        self._offset += timedelta(seconds=seconds)


def _advisory_lock_pid(connection: Connection, lock_key: int) -> int | None:
    """PID сессии PostgreSQL, держащей advisory-блокировку `lock_key`."""
    return connection.execute(
        text(
            "SELECT pid FROM pg_locks "
            "WHERE locktype = 'advisory' AND granted "
            "AND classid = :classid AND objid = :objid AND objsubid = 1"
        ),
        {"classid": lock_key >> 32, "objid": lock_key & 0xFFFFFFFF},
    ).scalar()


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Чистый цикл миграций до head; откат возвращает базу к base."""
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
        release_all_worker_locks()
        app_engines.access.dispose()
        app_engines.audit.dispose()


@pytest.fixture(autouse=True)
def clean_worker_locks() -> Iterator[None]:
    """Ни одна блокировка не переходит из теста в тест."""
    release_all_worker_locks()
    yield
    release_all_worker_locks()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(heartbeat_module, "utcnow", fake.now)
    return fake


@pytest.fixture
def worker_name() -> str:
    """Уникальное имя worker: строки разных тестов не пересекаются."""
    return f"worker-{uuid.uuid4().hex[:12]}"


def test_second_worker_does_not_run(engines: AppEngines) -> None:
    first = engines.audit.connect()
    second = engines.audit.connect()
    try:
        assert acquire_worker_lock(first, WORKER_LOCK_KEY) is True
        assert acquire_worker_lock(second, WORKER_LOCK_KEY) is False
    finally:
        second.close()
        first.close()


def test_lock_released_on_restart(engines: AppEngines, settings: AppSettings) -> None:
    first = engines.audit.connect()
    try:
        assert acquire_worker_lock(first, WORKER_LOCK_KEY) is True
    finally:
        first.close()

    # Новая сессия без пула: повторный захват в той же сессии PostgreSQL дал бы
    # True и без освобождения, поэтому проверяется именно отдельная сессия.
    checker = create_engine(settings.database_url_app_audit, poolclass=NullPool)
    try:
        with checker.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT pg_try_advisory_lock(:lock_key)"),
                    {"lock_key": WORKER_LOCK_KEY},
                ).scalar()
                is True
            )
            connection.execute(
                text("SELECT pg_advisory_unlock(:lock_key)"),
                {"lock_key": WORKER_LOCK_KEY},
            )
    finally:
        checker.dispose()


def test_release_worker_lock_frees_key(engines: AppEngines) -> None:
    first = engines.audit.connect()
    second = engines.audit.connect()
    try:
        assert acquire_worker_lock(first, WORKER_LOCK_KEY) is True
        release_worker_lock(first, WORKER_LOCK_KEY)
        assert acquire_worker_lock(second, WORKER_LOCK_KEY) is True
        release_worker_lock(second, WORKER_LOCK_KEY)
    finally:
        second.close()
        first.close()


def _wait_for_lock_release(
    connection: Connection, lock_key: int, old_pid: int, timeout: float = 5.0
) -> None:
    """Дождаться, пока серверная сессия старого worker исчезнет."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _advisory_lock_pid(connection, lock_key) != old_pid:
            return
        time.sleep(0.05)
    raise AssertionError("advisory lock of terminated worker was not released")


def test_lock_reacquired_after_server_disconnect(
    engines: AppEngines, clock: FakeClock, worker_name: str
) -> None:
    """Разрыв сеанса сервером не теряет защиту: worker берёт блокировку заново."""
    loop = WorkerLoop(engines, worker_name)
    observer = engines.audit.connect()
    try:
        loop.run_once()
        old_pid = _advisory_lock_pid(observer, WORKER_LOCK_KEY)
        assert old_pid is not None
        with engines.audit.connect() as killer:
            terminated = killer.execute(
                text("SELECT pg_terminate_backend(:pid)"), {"pid": old_pid}
            ).scalar()
        assert terminated is True
        _wait_for_lock_release(observer, WORKER_LOCK_KEY, old_pid)

        # Соединение worker разорвано, но `closed` у него ещё False: шаг должен
        # обнаружить это, сбросить соединение и перезахватить ключ.
        loop.run_once()
        new_pid = _advisory_lock_pid(observer, WORKER_LOCK_KEY)
        assert new_pid is not None
        assert new_pid != old_pid

        second = WorkerLoop(engines, f"{worker_name}-second")
        try:
            second.run_once()
        finally:
            second.close()
    finally:
        observer.close()
        loop.close()

    with engines.audit.connect() as connection:
        assert heartbeat_age_seconds(connection, worker_name) == pytest.approx(0, abs=5)
        assert heartbeat_age_seconds(connection, f"{worker_name}-second") is None


def test_stale_heartbeat_detected(
    engines: AppEngines, clock: FakeClock, worker_name: str
) -> None:
    with engines.audit.connect() as connection:
        write_heartbeat(connection, worker_name)
        clock.advance(300)
        age = heartbeat_age_seconds(connection, worker_name)
        assert age is not None
        assert age == pytest.approx(300, abs=5)
        assert is_stale(age, 120) is True


def test_fresh_heartbeat_is_not_stale(
    engines: AppEngines, clock: FakeClock, worker_name: str
) -> None:
    with engines.audit.connect() as connection:
        write_heartbeat(connection, worker_name)
        clock.advance(30)
        assert is_stale(heartbeat_age_seconds(connection, worker_name), 120) is False


def test_missing_heartbeat_is_stale(engines: AppEngines, worker_name: str) -> None:
    with engines.audit.connect() as connection:
        assert heartbeat_age_seconds(connection, worker_name) is None
    assert is_stale(None, 120) is True


def test_heartbeat_write_is_upsert(
    engines: AppEngines, clock: FakeClock, worker_name: str
) -> None:
    with engines.audit.connect() as connection:
        write_heartbeat(connection, worker_name)
        clock.advance(300)
        write_heartbeat(connection, worker_name)
        rows = connection.execute(
            text(
                "SELECT count(*) FROM audit.worker_heartbeat "
                "WHERE worker_name = :worker_name"
            ),
            {"worker_name": worker_name},
        ).scalar()
        assert rows == 1
        assert heartbeat_age_seconds(connection, worker_name) == pytest.approx(0, abs=5)


def test_run_once_writes_heartbeat(
    engines: AppEngines, clock: FakeClock, worker_name: str
) -> None:
    loop = WorkerLoop(engines, worker_name)
    try:
        loop.run_once()
    finally:
        loop.close()

    with engines.audit.connect() as connection:
        assert heartbeat_age_seconds(connection, worker_name) == pytest.approx(0, abs=5)


def test_second_loop_does_not_write_heartbeat(
    engines: AppEngines, worker_name: str
) -> None:
    first = WorkerLoop(engines, worker_name)
    second = WorkerLoop(engines, f"{worker_name}-second")
    try:
        first.run_once()
        second.run_once()
    finally:
        second.close()
        first.close()

    with engines.audit.connect() as connection:
        assert heartbeat_age_seconds(connection, worker_name) is not None
        assert heartbeat_age_seconds(connection, f"{worker_name}-second") is None


def test_run_once_records_error_without_success(
    engines: AppEngines, worker_name: str
) -> None:
    broken_access = create_engine(
        BROKEN_ACCESS_URL, connect_args={"connect_timeout": 2}
    )
    loop = WorkerLoop(
        AppEngines(access=broken_access, audit=engines.audit), worker_name
    )
    try:
        loop.run_once()
    finally:
        loop.close()
        broken_access.dispose()

    with engines.audit.connect() as connection:
        row = connection.execute(
            text(
                "SELECT last_success_at, last_error_at FROM audit.worker_heartbeat "
                "WHERE worker_name = :worker_name"
            ),
            {"worker_name": worker_name},
        ).one()
    assert row.last_success_at is None
    assert row.last_error_at is not None


def test_app_audit_has_worker_heartbeat_privileges(engines: AppEngines) -> None:
    with engines.audit.connect() as connection:
        assert (
            connection.execute(
                text("SELECT has_schema_privilege(current_user, 'audit', 'USAGE')")
            ).scalar()
            is True
        )
        for privilege in ("SELECT", "INSERT", "UPDATE"):
            assert (
                connection.execute(
                    text(
                        "SELECT has_table_privilege("
                        "current_user, 'audit.worker_heartbeat', :privilege)"
                    ),
                    {"privilege": privilege},
                ).scalar()
                is True
            )
        assert (
            connection.execute(
                text(
                    "SELECT has_table_privilege("
                    "current_user, 'audit.worker_heartbeat', 'DELETE')"
                )
            ).scalar()
            is False
        )
