"""Пароли пользователей: Argon2id, в базе только хеш.

Открытый пароль не хранится, не пишется в журнал и не возвращается
из функций. Проверка хеша идёт тем же объектом `PasswordHasher`, поэтому
параметры Argon2id совпадают при создании и проверке.
"""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from argon2.low_level import Type

# Argon2id — рекомендуемый вариант Argon2 для хранения паролей.
PASSWORD_HASHER = PasswordHasher(type=Type.ID)


def hash_password(password: str) -> str:
    """Вернуть хеш пароля Argon2id со случайной солью."""
    return PASSWORD_HASHER.hash(password)


def verify_password(password: str, stored: str) -> bool:
    """Проверить пароль против сохранённого хеша.

    Неверный пароль, повреждённый хеш и неизвестный формат дают `False`,
    а не исключение: вызывающий код обрабатывает отказ единообразно.
    """
    if not stored:
        return False
    try:
        return PASSWORD_HASHER.verify(stored, password)
    except (VerificationError, ValueError):
        return False
