"""Защита worker от второго экземпляра: сессионная advisory-блокировка.

Блокировка берётся `pg_try_advisory_lock` на постоянном ключе. Она сессионная:
держится, пока открыто соединение PostgreSQL, и снимается автоматически при
завершении процесса. Второй экземпляр получает `False` и не работает.

Соединение, на котором взята блокировка, удерживается модулем: без этого
SQLAlchemy вернуло бы его в пул, и блокировка потерялась бы вместе с сессией
или, наоборот, осталась бы в переиспользованном соединении. При явном
`close()` соединения слушатель `checkin` снимает блокировку на той же сессии:
следующий запуск видит свободный ключ, а не повторный захват той же сессией
(advisory-блокировки допускают повторный захват внутри сессии).

`release_all_worker_locks` закрывает удержанные соединения; это нужно при
остановке процесса и в тестах, чтобы блокировка не переходила в следующий
тест.
"""

from __future__ import annotations

import weakref
from typing import Any

import psycopg
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.exc import SQLAlchemyError

# Постоянный ключ R0-local: 0x43424552 — «CBER». Значение не меняется между
# запусками, иначе два экземпляра возьмут разные блокировки.
WORKER_LOCK_KEY = 0x43424552

# Удержанные соединения по ключу блокировки. Сильная ссылка намеренная:
# сессия с блокировкой должна жить, пока worker работает.
_held_locks: dict[int, Connection] = {}

# Какие ключи взяты на конкретном соединении драйвера: по ним снимается
# блокировка при возврате соединения в пул.
_held_keys_by_dbapi: dict[int, set[int]] = {}

# Движки, на которые уже подписан слушатель возврата соединения.
_watched_engines: weakref.WeakSet[Engine] = weakref.WeakSet()


def _release_on_return(dbapi_connection: Any, connection_record: Any) -> None:
    """Снять блокировки при возврате соединения в пул или его закрытии.

    Вызов идёт на той же сессии PostgreSQL, поэтому `pg_advisory_unlock`
    действительно освобождает ключ, а не возвращает `False`. Ошибка драйвера
    при закрытии не должна маскировать исходную причину закрытия.
    """
    if dbapi_connection is None:
        return
    keys = _held_keys_by_dbapi.pop(id(dbapi_connection), set())
    if not keys:
        return
    try:
        with dbapi_connection.cursor() as cursor:
            for key in keys:
                cursor.execute("SELECT pg_advisory_unlock(%s)", (key,))
        # Слушатель `checkin` выполняется до сброса пула: после запроса
        # соединение осталось бы в транзакции, и следующий `pre_ping` упал бы
        # на смене autocommit. Явный откат возвращает сессию в IDLE.
        dbapi_connection.rollback()
    except psycopg.Error:
        return


def _watch_engine(engine: Engine) -> None:
    """Подписать движок на освобождение блокировок один раз."""
    if engine in _watched_engines:
        return
    event.listen(engine, "checkin", _release_on_return)
    event.listen(engine, "close", _release_on_return)
    _watched_engines.add(engine)


def acquire_worker_lock(conn: Connection, lock_key: int) -> bool:
    """Попробовать взять блокировку worker.

    `True` — блокировка у этого процесса; `False` — её держит другой экземпляр.
    Успешное соединение запоминается, чтобы сессия с блокировкой не закрылась
    вместе с локальной переменной вызывающего.

    Внутри одной сессии PostgreSQL повторный захват того же ключа тоже даёт
    `True`; поэтому второй экземпляр должен подключаться отдельным
    соединением, а не переиспользовать удерживаемое.
    """
    _watch_engine(conn.engine)
    acquired = bool(
        conn.execute(
            text("SELECT pg_try_advisory_lock(:lock_key)"),
            {"lock_key": lock_key},
        ).scalar()
    )
    if not acquired:
        return False

    dbapi_connection = conn.connection.dbapi_connection
    if dbapi_connection is not None:
        _held_keys_by_dbapi.setdefault(id(dbapi_connection), set()).add(lock_key)
    _held_locks[lock_key] = conn
    return True


def release_worker_lock(conn: Connection, lock_key: int) -> None:
    """Снять блокировку на переданном соединении и убрать его из удержанных.

    На соединении, разорванном сервером, запрос не выполняется: сессия уже
    мертва, блокировка снята вместе с ней. Учётная запись убирается всегда, но
    только если в ней лежит именно это соединение: ключ мог быть перехвачен
    новым соединением worker после переподключения.
    """
    if not conn.closed and not conn.invalidated:
        try:
            conn.execute(
                text("SELECT pg_advisory_unlock(:lock_key)"),
                {"lock_key": lock_key},
            )
        except SQLAlchemyError:
            pass
    if not conn.closed and not conn.invalidated:
        dbapi_connection = conn.connection.dbapi_connection
        if dbapi_connection is not None:
            keys = _held_keys_by_dbapi.get(id(dbapi_connection))
            if keys is not None:
                keys.discard(lock_key)
                if not keys:
                    _held_keys_by_dbapi.pop(id(dbapi_connection), None)
    if _held_locks.get(lock_key) is conn:
        _held_locks.pop(lock_key, None)


def release_all_worker_locks() -> None:
    """Закрыть все удержанные соединения worker.

    Закрытие возвращает соединение в пул, слушатель `checkin` снимает
    блокировки. Вызывается при остановке worker и в тестах.
    """
    for connection in list(_held_locks.values()):
        if not connection.closed:
            connection.close()
    _held_locks.clear()
    _held_keys_by_dbapi.clear()
