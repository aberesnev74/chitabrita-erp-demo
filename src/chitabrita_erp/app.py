"""Сборка FastAPI-приложения ChitaBrita ERP.

Фабрика получает готовые настройки и движки: приложение не читает окружение
и не подключается к базе при импорте. Документация API в R0 отключена:
`/docs`, `/redoc` и `/openapi.json` не публикуются.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.auth.routes import current_session
from chitabrita_erp.auth.routes import router as auth_router
from chitabrita_erp.catalog.routes import router as catalog_router
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines
from chitabrita_erp.health import router as health_router
from chitabrita_erp.pricing.routes import router as pricing_router
from chitabrita_erp.status import router as status_router

# Шаблоны лежат рядом с кодом пакета: путь не зависит от рабочего каталога.
TEMPLATES_DIRECTORY = Path(__file__).resolve().parent / "templates"

LOGGER = logging.getLogger(__name__)


def create_app(
    settings: AppSettings,
    engines: AppEngines,
    api_engine: Engine | None = None,
) -> FastAPI:
    """Создать приложение с настройками и движками, переданными вызывающим.

    Принимаются только настройки приложения: административного и
    миграционного подключений у них нет. `api_engine` — рабочее подключение
    роли `app_api` для чтения представлений первого среза; без него страницы
    среза отвечают «Сервис временно недоступен».
    """
    app = FastAPI(
        title="ChitaBrita ERP",
        # В R0 схема API наружу не публикуется: лишняя поверхность не нужна.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.engines = engines
    app.state.api_engine = api_engine
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIRECTORY))

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(status_router)
    app.include_router(catalog_router)
    app.include_router(pricing_router)

    # Маршрут для проверки маскирования ошибок существует только в тестовой
    # сборке: в рабочей он не регистрируется вовсе, а не отключается проверкой.
    if settings.testing is True:

        @app.get("/__test__/boom", include_in_schema=False)
        def test_fault() -> Response:
            """Намеренная ошибка с секретом в тексте: ответ и журнал без секрета."""
            message = (
                "test fault: "
                f"SESSION_SECRET={settings.session_secret} "
                "postgresql://app:S3cr3t@db:5432/chitabrita_test"
            )
            # Запись идёт через настроенный журнал: тест проверяет, что секрет
            # не попал ни в тело ответа, ни в перехваченный лог.
            LOGGER.error("test fault: %s", message)
            raise RuntimeError(message)

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        """Главная: без действующей сессии — на вход."""
        session = current_session(request)
        if session is None:
            return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
        session_token, record = session
        return request.app.state.templates.TemplateResponse(
            request,
            "index.html",
            {
                "username": record.username,
                "csrf_token": issue_csrf_token(session_token),
            },
        )

    return app
