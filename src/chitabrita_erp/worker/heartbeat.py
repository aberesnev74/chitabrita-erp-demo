"""Heartbeat worker: отметки успеха и ошибки в `audit.worker_heartbeat`.

Время пишется из Python, а не из `now()` базы: так момент можно подменить
в тестах и проверить устаревание. Значение хранится в `timestamptz`;
`utcnow` возвращает время с зоной UTC.

Функции работают на переданном соединении и не коммитят: транзакцией
управляет вызывающий (`WorkerLoop.run_once`). Это позволяет писать heartbeat
в той же транзакции, что и шаг worker, и не оставлять частичных изменений.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Connection, text

# Порог устаревания по умолчанию: три пропущенных минутных цикла.
DEFAULT_STALE_THRESHOLD_SECONDS = 180.0


def utcnow() -> datetime:
    """Текущее время UTC. Тесты подменяют функцию, чтобы двигать часы."""
    return datetime.now(UTC)


def write_heartbeat(conn: Connection, worker_name: str) -> None:
    """Отметить успешный шаг worker.

    Повторный вызов обновляет время: одна строка на worker, без накопления
    истории. Права `app_audit` — `SELECT`, `INSERT`, `UPDATE`.
    """
    conn.execute(
        text(
            """
            INSERT INTO audit.worker_heartbeat (worker_name, last_success_at)
            VALUES (:worker_name, :now)
            ON CONFLICT (worker_name)
            DO UPDATE SET last_success_at = EXCLUDED.last_success_at
            """
        ),
        {"worker_name": worker_name, "now": utcnow()},
    )


def record_worker_error(conn: Connection, worker_name: str) -> None:
    """Отметить неудачный шаг worker, не трогая время последнего успеха."""
    conn.execute(
        text(
            """
            INSERT INTO audit.worker_heartbeat (worker_name, last_error_at)
            VALUES (:worker_name, :now)
            ON CONFLICT (worker_name)
            DO UPDATE SET last_error_at = EXCLUDED.last_error_at
            """
        ),
        {"worker_name": worker_name, "now": utcnow()},
    )


def heartbeat_age_seconds(conn: Connection, worker_name: str) -> float | None:
    """Сколько секунд прошло с последнего успеха; `None`, если записи нет."""
    last_success_at = conn.execute(
        text(
            "SELECT last_success_at FROM audit.worker_heartbeat "
            "WHERE worker_name = :worker_name"
        ),
        {"worker_name": worker_name},
    ).scalar()
    if last_success_at is None:
        return None
    return (utcnow() - last_success_at).total_seconds()


def is_stale(age_seconds: float | None, threshold_seconds: float) -> bool:
    """Считать heartbeat устаревшим.

    Отсутствие записи — тоже устаревание: worker либо не запускался, либо
    не оставил успешного следа. Отрицательный порог — ошибка вызывающего.
    """
    if threshold_seconds < 0:
        raise ValueError("threshold_seconds must not be negative")
    if age_seconds is None:
        return True
    return age_seconds >= threshold_seconds
