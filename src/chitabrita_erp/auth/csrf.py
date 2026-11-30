"""Токен CSRF, привязанный к токену сессии.

Токен вычисляется как HMAC-SHA256 с ключом из токена сессии. Отдельного
хранилища не нужно, а подделать токен без знания cookie `session` нельзя:
сам токен сессии доступен только браузеру (`HttpOnly`). Токен действует
ровно столько, сколько действует сессия.
"""

from __future__ import annotations

import hashlib
import hmac

# Контекст разделяет назначение HMAC, чтобы токен нельзя было переиспользовать.
CSRF_CONTEXT = b"chitabrita-erp-csrf-v1"


def issue_csrf_token(session_token: str) -> str:
    """Выдать токен CSRF для действующей сессии."""
    digest = hmac.new(session_token.encode("utf-8"), CSRF_CONTEXT, hashlib.sha256)
    return digest.hexdigest()


def validate_csrf_token(session_token: str, token: str) -> bool:
    """Сравнить присланный токен с ожидаемым за постоянное время.

    Сравниваются байты: `hmac.compare_digest` для строк падает с `TypeError`
    на не-ASCII значении, а присланный токен может быть любым. Непечатаемые
    или не кодируемые в UTF-8 значения просто отклоняются.
    """
    if not session_token or not token:
        return False
    expected = issue_csrf_token(session_token)
    try:
        provided = token.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(expected.encode("ascii"), provided)
