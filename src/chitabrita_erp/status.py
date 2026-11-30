"""Страница состояния: связь с базой, heartbeat worker и последняя копия.

Доступ к `/status` есть только у пользователя с ролью `manager`: проверка идёт
через `user_has_role`. Данные читаются движками приложения — `access` для
роли, `audit` для heartbeat. Административное подключение странице не нужно.

Время и статус последней копии берутся из файла `var/backups/last_backup.json`,
который пишет `ops/scripts/backup_check.sh` после проверки восстановления.
Если файла нет, показывается самый свежий файл копии, но его статус —
«не подтверждена»: без записи проверки считать копию успешной нельзя.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.auth.routes import current_session
from chitabrita_erp.auth.sessions import user_has_role
from chitabrita_erp.db import AppEngines, check_connection
from chitabrita_erp.worker.heartbeat import (
    DEFAULT_STALE_THRESHOLD_SECONDS,
    heartbeat_age_seconds,
    is_stale,
)

router = APIRouter()

# Единственная роль, которой открыта страница состояния.
STATUS_ROLE = "manager"

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKUP_DIRECTORY = PROJECT_ROOT / "var" / "backups"
BACKUP_STATUS_FILE = BACKUP_DIRECTORY / "last_backup.json"

# Статус успешной проверки копии в файле состояния.
VERIFIED_STATUS = "RESTORE_OK"
VERIFIED_LABEL = "подтверждена"
UNVERIFIED_LABEL = "не подтверждена"


@dataclass(frozen=True)
class HeartbeatState:
    """Heartbeat одного worker: возраст и признак устаревания."""

    worker_name: str
    age_seconds: float | None
    stale: bool


@dataclass(frozen=True)
class BackupState:
    """Последняя известная копия: время, статус и имя файла."""

    occurred_at: datetime | None
    label: str
    dump_name: str | None = None


def collect_heartbeats(connection: Connection) -> list[HeartbeatState]:
    """Прочитать heartbeat всех worker и оценить устаревание.

    Возраст считается тем же `heartbeat_age_seconds`, что и в worker: тестовые
    часы, подменяющие `worker.heartbeat.utcnow`, действуют и здесь.
    """
    names = (
        connection.execute(
            text("SELECT worker_name FROM audit.worker_heartbeat ORDER BY worker_name")
        )
        .scalars()
        .all()
    )
    states: list[HeartbeatState] = []
    for name in names:
        age_seconds = heartbeat_age_seconds(connection, str(name))
        states.append(
            HeartbeatState(
                worker_name=str(name),
                age_seconds=age_seconds,
                stale=is_stale(age_seconds, DEFAULT_STALE_THRESHOLD_SECONDS),
            )
        )
    return states


def _parse_timestamp(value: object) -> datetime | None:
    """Разобрать время из файла состояния; без зоны считается UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _newest_dump(directory: Path) -> tuple[Path, float] | None:
    """Самый свежий файл копии и его время; ошибки чтения не ломают страницу.

    Файл может исчезнуть между перечислением и `stat()`: такая гонка не должна
    давать 500 на странице состояния, поэтому ошибки по отдельным файлам
    пропускаются.
    """
    try:
        dumps = [path for path in directory.glob("*.dump") if path.is_file()]
    except OSError:
        return None

    newest: tuple[Path, float] | None = None
    for path in dumps:
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or modified > newest[1]:
            newest = (path, modified)
    return newest


def read_backup_state(
    status_file: Path | None = None, directory: Path | None = None
) -> BackupState:
    """Время и статус последней копии.

    Файл состояния пишет проверка восстановления. Если его нет, копия
    считается неподтверждённой: наличие файла само по себе не доказывает,
    что восстановление прошло.
    """
    status_path = status_file or BACKUP_STATUS_FILE
    backup_directory = directory or BACKUP_DIRECTORY

    if status_path.is_file():
        try:
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            status_value = payload.get("status")
            label = VERIFIED_LABEL if status_value == VERIFIED_STATUS else UNVERIFIED_LABEL
            occurred_at = _parse_timestamp(payload.get("created_at")) or _parse_timestamp(
                payload.get("checked_at")
            )
            dump_name = payload.get("dump")
            return BackupState(
                occurred_at=occurred_at,
                label=label,
                dump_name=dump_name if isinstance(dump_name, str) else None,
            )

    newest = _newest_dump(backup_directory)
    if newest is not None:
        newest_path, newest_mtime = newest
        return BackupState(
            occurred_at=datetime.fromtimestamp(newest_mtime, UTC),
            label=UNVERIFIED_LABEL,
            dump_name=newest_path.name,
        )
    return BackupState(occurred_at=None, label=UNVERIFIED_LABEL)


def format_timestamp(value: datetime | None) -> str:
    """Время для страницы или «нет данных»."""
    if value is None:
        return "нет данных"
    return value.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")


@router.get("/status", include_in_schema=False)
def status_page(request: Request) -> Response:
    """Состояние приложения; только для роли `manager`."""
    session = current_session(request)
    if session is None:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    _, record = session

    engines: AppEngines = request.app.state.engines
    try:
        with engines.access.connect() as connection:
            permitted = user_has_role(connection, record.user_id, STATUS_ROLE)
    except SQLAlchemyError:
        return PlainTextResponse(
            "Сервис временно недоступен.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if not permitted:
        return PlainTextResponse("Forbidden", status_code=status.HTTP_403_FORBIDDEN)

    database_available = check_connection(engines.access)
    heartbeats: list[HeartbeatState] = []
    heartbeat_available = False
    if database_available:
        try:
            with engines.audit.connect() as connection:
                heartbeats = collect_heartbeats(connection)
            heartbeat_available = True
        except SQLAlchemyError:
            heartbeat_available = False

    backup = read_backup_state()
    return request.app.state.templates.TemplateResponse(
        request,
        "status.html",
        {
            "username": record.username,
            "database_available": database_available,
            "heartbeat_available": heartbeat_available,
            "heartbeats": heartbeats,
            "backup": backup,
            "backup_time": format_timestamp(backup.occurred_at),
        },
    )


__all__ = [
    "BACKUP_DIRECTORY",
    "BACKUP_STATUS_FILE",
    "BackupState",
    "HeartbeatState",
    "STATUS_ROLE",
    "collect_heartbeats",
    "format_timestamp",
    "read_backup_state",
    "router",
]
