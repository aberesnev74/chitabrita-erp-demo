"""Маршруты входа и выхода.

Правило CSRF в R0: `POST /login` освобождён от токена, потому что сессии ещё
нет; `POST /logout` и любые последующие записи под сессией требуют действующий
токен, привязанный к cookie `session`.

Формы читаются как `application/x-www-form-urlencoded` встроенным разбором:
`python-multipart` в зависимостях нет, а для двух полей он не нужен.
"""

from __future__ import annotations

from urllib.parse import parse_qs

from fastapi import APIRouter, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.auth.csrf import issue_csrf_token, validate_csrf_token
from chitabrita_erp.auth.sessions import (
    SessionRecord,
    authenticate,
    create_session,
    load_session,
    recent_failed_attempts,
    record_login_attempt,
    revoke_session,
)
from chitabrita_erp.db import AppEngines

router = APIRouter()

SESSION_COOKIE_NAME = "session"


def current_session(request: Request) -> tuple[str, SessionRecord] | None:
    """Вернуть открытый токен и запись сессии из cookie.

    Недоступная база и отсутствие сессии дают `None`: вызывающий код
    перенаправляет на вход.
    """
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    engines: AppEngines = request.app.state.engines
    try:
        with engines.access.connect() as connection:
            record = load_session(connection, token)
    except SQLAlchemyError:
        return None
    if record is None:
        return None
    return token, record


def request_csrf_is_valid(request: Request, token: str) -> bool:
    """Действующий CSRF-токен для сессии из cookie этого запроса."""
    session = current_session(request)
    if session is None:
        return False
    session_token, _ = session
    return validate_csrf_token(session_token, token)


async def _form_fields(request: Request) -> dict[str, str]:
    """Поля urlencoded-формы без `python-multipart`."""
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("application/x-www-form-urlencoded"):
        return {}
    body = await request.body()
    if not body:
        return {}
    decoded = body.decode("utf-8", errors="replace")
    return {key: values[0] for key, values in parse_qs(decoded, keep_blank_values=True).items()}


def _login_page(
    request: Request,
    *,
    status_code: int = status.HTTP_200_OK,
    error: str | None = None,
    username: str = "",
) -> Response:
    """Отдать форму входа с сообщением об ошибке при необходимости."""
    return request.app.state.templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "username": username},
        status_code=status_code,
    )


@router.get("/login")
def login_form(request: Request) -> Response:
    """Форма входа; действующая сессия сразу ведёт на главную."""
    if current_session(request) is not None:
        return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    return _login_page(request)


@router.post("/login")
async def login(request: Request) -> Response:
    """Проверить пароль, создать сессию и поставить безопасную cookie."""
    settings = request.app.state.settings
    engines: AppEngines = request.app.state.engines
    fields = await _form_fields(request)
    username = fields.get("username", "").strip()
    password = fields.get("password", "")

    try:
        with engines.access.begin() as connection:
            failed = recent_failed_attempts(
                connection, username, settings.login_lock_minutes
            )
            if failed >= settings.login_max_attempts:
                return _login_page(
                    request,
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    error="Слишком много попыток входа. Повторите позже.",
                    username=username,
                )
            user = authenticate(connection, username, password)
            if user is None:
                if username:
                    record_login_attempt(connection, username, succeeded=False)
                return _login_page(
                    request,
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    error="Неверное имя или пароль.",
                    username=username,
                )
            user_id, _ = user
            record_login_attempt(connection, username, succeeded=True)
            session_token = create_session(connection, user_id, settings.session_ttl_minutes)
    except SQLAlchemyError:
        return PlainTextResponse(
            "Сервис временно недоступен.", status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=settings.session_ttl_minutes * 60,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        # Заголовок должен быть ровно `SameSite=Lax`: значение регистрозависимо
        # в тексте cookie, хотя проверка Starlette принимает любой регистр.
        samesite="Lax",  # type: ignore[arg-type]
    )
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    """Выйти: проверить CSRF, отозвать сессию и удалить cookie."""
    settings = request.app.state.settings
    engines: AppEngines = request.app.state.engines
    fields = await _form_fields(request)
    csrf_token = fields.get("csrf_token", "")
    session_token = request.cookies.get(SESSION_COOKIE_NAME)

    if not session_token or not validate_csrf_token(session_token, csrf_token):
        return PlainTextResponse("Forbidden", status_code=status.HTTP_403_FORBIDDEN)

    try:
        with engines.access.begin() as connection:
            revoke_session(connection, session_token)
    except SQLAlchemyError:
        return PlainTextResponse(
            "Сервис временно недоступен.", status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        secure=settings.cookie_secure,
        httponly=True,
        samesite="Lax",  # type: ignore[arg-type]
    )
    return response


__all__ = [
    "SESSION_COOKIE_NAME",
    "current_session",
    "issue_csrf_token",
    "request_csrf_is_valid",
    "router",
]
