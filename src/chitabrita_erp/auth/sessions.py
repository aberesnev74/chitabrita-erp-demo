"""Сессии и роли: в базе хранится только SHA-256 хеш токена сессии.

Токен создаётся криптографическим генератором, браузеру отдаётся открытое
значение cookie, а в `access.sessions` попадает только его хеш. Поиск сессии
идёт по хешу, поэтому утечка таблицы не даёт готовых cookie.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from sqlalchemy import Connection, text

from chitabrita_erp.auth.passwords import hash_password, verify_password

# Длина токена сессии в байтах до кодирования base64url.
SESSION_TOKEN_BYTES = 32


@dataclass(frozen=True)
class SessionRecord:
    """Действующая сессия: пользователь и срок действия."""

    user_id: int
    username: str
    expires_at: datetime


def hash_session_token(token: str) -> str:
    """SHA-256 хеш токена в hex: только он попадает в базу."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(connection: Connection, user_id: int, ttl_minutes: int) -> str:
    """Создать сессию и вернуть открытый токен для cookie.

    В базу записывается хеш и срок действия, рассчитанный по часам базы.
    Отрицательный `ttl_minutes` создаёт уже истёкшую сессию: это нужно тестам.
    """
    token = secrets.token_urlsafe(SESSION_TOKEN_BYTES)
    connection.execute(
        text(
            "INSERT INTO access.sessions (token_hash, user_id, created_at, expires_at) "
            "VALUES (:token_hash, :user_id, now(), now() + make_interval(mins => :ttl))"
        ),
        {
            "token_hash": hash_session_token(token),
            "user_id": user_id,
            "ttl": ttl_minutes,
        },
    )
    return token


def load_session(connection: Connection, token: str) -> SessionRecord | None:
    """Найти действующую сессию по открытому токену.

    Просроченные и отозванные сессии, а также сессии неактивных пользователей
    не возвращаются.
    """
    if not token:
        return None
    row = connection.execute(
        text(
            "SELECT sessions.user_id, users.name, sessions.expires_at "
            "FROM access.sessions AS sessions "
            "JOIN access.users AS users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = :token_hash "
            "AND sessions.revoked_at IS NULL "
            "AND sessions.expires_at > now() "
            "AND users.is_active"
        ),
        {"token_hash": hash_session_token(token)},
    ).first()
    if row is None:
        return None
    return SessionRecord(user_id=int(row[0]), username=str(row[1]), expires_at=row[2])


def revoke_session(connection: Connection, token: str) -> None:
    """Пометить сессию отозванной; повторный отзыв безопасен."""
    if not token:
        return
    connection.execute(
        text(
            "UPDATE access.sessions SET revoked_at = now() "
            "WHERE token_hash = :token_hash AND revoked_at IS NULL"
        ),
        {"token_hash": hash_session_token(token)},
    )


def user_has_role(connection: Connection, user_id: int, role: str) -> bool:
    """Есть ли у пользователя указанная роль."""
    found = connection.execute(
        text(
            "SELECT EXISTS ("
            "SELECT 1 FROM access.user_roles "
            "WHERE user_id = :user_id AND role = :role"
            ")"
        ),
        {"user_id": user_id, "role": role},
    ).scalar()
    return bool(found)


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    """Хеш-заглушка для несуществующего имени.

    Argon2 считается один раз за процесс. Благодаря проверке по заглушке
    время ответа не выдаёт, существует ли имя: оба пути выполняют одну
    и ту же работу.
    """
    return hash_password(secrets.token_urlsafe(16))


def authenticate(
    connection: Connection, username: str, password: str
) -> tuple[int, str] | None:
    """Проверить имя и пароль; вернуть идентификатор и имя активного пользователя."""
    if not username:
        return None
    row = connection.execute(
        text(
            "SELECT id, name, password_hash FROM access.users "
            "WHERE name = :name AND is_active"
        ),
        {"name": username},
    ).first()
    if row is None:
        # То же вычисление, что и для существующего имени: без раннего выхода.
        verify_password(password, _dummy_password_hash())
        return None
    if not verify_password(password, str(row[2])):
        return None
    return int(row[0]), str(row[1])


def record_login_attempt(connection: Connection, username: str, *, succeeded: bool) -> None:
    """Записать попытку входа: успешную или неуспешную."""
    connection.execute(
        text(
            "INSERT INTO access.login_attempts (username, attempted_at, succeeded) "
            "VALUES (:username, now(), :succeeded)"
        ),
        {"username": username, "succeeded": succeeded},
    )


def recent_failed_attempts(connection: Connection, username: str, window_minutes: int) -> int:
    """Число неуспешных попыток за окно блокировки."""
    count = connection.execute(
        text(
            "SELECT count(*) FROM access.login_attempts "
            "WHERE username = :username AND NOT succeeded "
            "AND attempted_at > now() - make_interval(mins => :window)"
        ),
        {"username": username, "window": window_minutes},
    ).scalar()
    return int(count or 0)
