"""Цикл worker R0-local: один экземпляр, проверка соединения и heartbeat.

В R0-local шаг ограничен проверкой соединения с базой приложения и отметкой
в `audit.worker_heartbeat`. Адаптеров Эвотора и записи `quantity` нет:
единственный писатель остатков — `/opt/evotor_stock_sync/` (D-50).

Блокировка берётся на движке `audit` лениво, при первом `run_once`, и
удерживается до `close()`: пока worker жив, второе подключение к тому же ключу
получает `False` и не выполняет шаг.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.db import AppEngines, check_connection
from chitabrita_erp.worker.heartbeat import (
    DEFAULT_STALE_THRESHOLD_SECONDS,
    record_worker_error,
    write_heartbeat,
)
from chitabrita_erp.worker.lock import WORKER_LOCK_KEY, acquire_worker_lock, release_worker_lock


@dataclass
class WorkerLoop:
    """Один экземпляр worker.

    `worker_name` — имя записи heartbeat; `lock_key` — постоянный ключ
    блокировки; `stale_threshold_seconds` описывает, какое опоздание считать
    зависанием при проверке состояния (Task 11).
    """

    engines: AppEngines
    worker_name: str
    lock_key: int = WORKER_LOCK_KEY
    stale_threshold_seconds: float = DEFAULT_STALE_THRESHOLD_SECONDS
    _lock_connection: Connection | None = field(default=None, init=False, repr=False)

    def _discard_connection(self, connection: Connection) -> None:
        """Забыть соединение: снять блокировку, насколько это возможно, и закрыть.

        Разорванное сервером соединение не считается держащим блокировку:
        сессия PostgreSQL уже завершена, и ключ свободен. После сброса
        следующий шаг возьмёт блокировку заново.
        """
        if self._lock_connection is connection:
            self._lock_connection = None
        if not connection.closed:
            try:
                connection.rollback()
            except SQLAlchemyError:
                pass
        release_worker_lock(connection, self.lock_key)
        if not connection.closed:
            connection.close()

    def _lock(self) -> Connection | None:
        """Вернуть удерживаемое соединение или взять блокировку; иначе `None`.

        Удерживаемое соединение проверяется запросом `SELECT 1`. `closed` у
        соединения остаётся `False`, если сервер разорвал сеанс: без проверки
        worker либо потерял бы блокировку молча, либо падал бы на следующем
        запросе. Непрошедшая проверка означает потерю блокировки — соединение
        сбрасывается и ключ захватывается заново на новом сеансе.
        """
        held = self._lock_connection
        if held is not None:
            if not held.closed and not held.invalidated:
                try:
                    held.execute(text("SELECT 1"))
                    return held
                except SQLAlchemyError:
                    pass
            self._discard_connection(held)
        connection = self.engines.audit.connect()
        if not acquire_worker_lock(connection, self.lock_key):
            connection.close()
            return None
        self._lock_connection = connection
        return connection

    def run_once(self) -> bool:
        """Выполнить один шаг: проверка соединения, затем heartbeat.

        Возвращает `True`, если блокировка получена и шаг выполнен либо
        ошибка шага записана; `False`, если блокировку держит другой
        экземпляр и шаг не выполнялся. Ошибка БД пробрасывается: после неё
        блокировка не считается удержанной, соединение сбрасывается, и
        следующий шаг перезахватывает ключ. Время последнего успеха при
        ошибке не меняется.
        """
        connection = self._lock()
        if connection is None:
            return False
        try:
            if check_connection(self.engines.access):
                write_heartbeat(connection, self.worker_name)
            else:
                record_worker_error(connection, self.worker_name)
            connection.commit()
        except SQLAlchemyError:
            self._discard_connection(connection)
            raise
        return True

    def close(self) -> None:
        """Снять блокировку и закрыть соединение worker."""
        connection = self._lock_connection
        if connection is None:
            return
        self._discard_connection(connection)
