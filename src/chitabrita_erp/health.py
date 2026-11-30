"""Проверки состояния приложения для эксплуатации.

`/health/live` отвечает без обращения к базе: процесс жив.
`/health/ready` выполняет `SELECT 1` через движок доступа и отвечает 503,
если база недоступна.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from chitabrita_erp.db import AppEngines, check_connection

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live")
def liveness() -> dict[str, str]:
    """Живость процесса: база не проверяется."""
    return {"status": "ok"}


@router.get("/ready")
def readiness(request: Request) -> JSONResponse:
    """Готовность: реальный `SELECT 1` через подключение приложения."""
    engines: AppEngines = request.app.state.engines
    if check_connection(engines.access):
        return JSONResponse({"status": "ok"})
    return JSONResponse(
        {"status": "unavailable"},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    )
