"""Вход, сессии, роли и защита форм от CSRF (R0).

Пакет собирает обязательный минимум Task 8: хеширование паролей Argon2id,
сессии с хранением только хеша токена, роли пользователей и маршруты входа
и выхода. Пароли и токены сессий в открытом виде не хранятся.
"""

from chitabrita_erp.auth.csrf import issue_csrf_token, validate_csrf_token
from chitabrita_erp.auth.passwords import hash_password, verify_password
from chitabrita_erp.auth.sessions import (
    SessionRecord,
    create_session,
    load_session,
    revoke_session,
    user_has_role,
)

__all__ = [
    "SessionRecord",
    "create_session",
    "hash_password",
    "issue_csrf_token",
    "load_session",
    "revoke_session",
    "user_has_role",
    "validate_csrf_token",
    "verify_password",
]
