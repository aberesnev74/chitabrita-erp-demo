"""Access-логи `uvicorn` без секретов (Task 1 плана R0-deploy).

Проверяется, что строка запроса и заголовки не раскрывают секрет, что фильтр
стоит на `uvicorn.access` и `uvicorn.error`, и что при невозможности
подключить фильтр access-лог отключается, а не пишется без маскирования.
"""

from __future__ import annotations

import io
import logging
import socket
import sys
import threading
import time
import types
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from chitabrita_erp import __main__ as entrypoint
from chitabrita_erp.logging_setup import (
    AccessLogRedactionFilter,
    configure_uvicorn_logging,
)

# Секрет сессии для тестов: значение случайное и длинное.
SESSION_SECRET = "session-secret-" + "u" * 32


@pytest.fixture
def uvicorn_loggers() -> Iterator[None]:
    """Сохранить и вернуть состояние логгеров `uvicorn` после теста."""
    names = ("uvicorn.access", "uvicorn.error")
    saved: dict[str, tuple[list[logging.Handler], list[logging.Filter], int, bool, bool]] = {}
    for name in names:
        logger = logging.getLogger(name)
        saved[name] = (
            list(logger.handlers),
            list(logger.filters),
            logger.level,
            logger.propagate,
            logger.disabled,
        )
    try:
        yield
    finally:
        for name, state in saved.items():
            logger = logging.getLogger(name)
            handlers, filters, level, propagate, disabled = state
            logger.handlers[:] = handlers
            logger.filters[:] = filters
            logger.setLevel(level)
            logger.propagate = propagate
            logger.disabled = disabled


def make_access_record(message: str) -> logging.LogRecord:
    """Запись access-лога `uvicorn` с готовым сообщением."""
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        message,
        None,
        None,
    )


def make_test_app() -> FastAPI:
    """Минимальное приложение для настоящего запуска `uvicorn`."""
    app = FastAPI()

    @app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


def free_port() -> int:
    """Свободный порт на петлевом адресе."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def serve_request(stream: io.StringIO) -> tuple[int, str]:
    """Запустить настоящий `uvicorn` с нашим конфигом и запросить `?token=`."""
    configure_uvicorn_logging(stream)
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            make_test_app(),
            host="127.0.0.1",
            port=port,
            log_config=None,
            access_log=True,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise AssertionError("uvicorn не запустился")
            time.sleep(0.02)
        response = httpx.get(
            f"http://127.0.0.1:{port}/ping?token=S3cr3t",
            timeout=5,
            trust_env=False,
        )
        status_code = response.status_code
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    return status_code, stream.getvalue()


def test_access_log_hides_query_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Query-параметры `token`, `key`, `password` в строке запроса маскируются."""
    monkeypatch.setenv("SESSION_SECRET", SESSION_SECRET)
    record = make_access_record(
        '127.0.0.1:5000 - "GET /callback?token=tok-123&key=key-456'
        '&password=pw-789&page=2 HTTP/1.1" 200 -'
    )

    AccessLogRedactionFilter().filter(record)
    message = record.getMessage()

    for secret in ("tok-123", "key-456", "pw-789"):
        assert secret not in message
    assert "token=***" in message
    assert "key=***" in message
    assert "password=***" in message
    assert "page=2" in message


def test_access_log_hides_authorization_and_cookie() -> None:
    """Заголовки `Authorization` и `Cookie` маскируются, остальные остаются."""
    record = make_access_record(
        '127.0.0.1:5000 - "GET / HTTP/1.1" 200 - '
        "headers={'accept': 'text/html', "
        "'authorization': 'Bearer auth-secret', "
        "'cookie': 'sid=cookie-secret'}"
    )

    AccessLogRedactionFilter().filter(record)
    message = record.getMessage()

    assert "auth-secret" not in message
    assert "cookie-secret" not in message
    assert "'authorization': '***'" in message
    assert "'cookie': '***'" in message
    assert "'accept': 'text/html'" in message


def test_access_log_masks_traceback() -> None:
    """Строка запроса и заголовки в тексте исключения тоже маскируются."""
    try:
        raise RuntimeError("GET /callback?token=S3cr3t failed; Cookie: sid=cookie-secret")
    except RuntimeError:
        record = logging.LogRecord(
            "uvicorn.access",
            logging.ERROR,
            __file__,
            1,
            "request failed",
            None,
            sys.exc_info(),
        )

    AccessLogRedactionFilter().filter(record)

    assert record.exc_text is not None
    assert "S3cr3t" not in record.exc_text
    assert "cookie-secret" not in record.exc_text


def test_configure_uvicorn_logging_attaches_filter(
    uvicorn_loggers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Фильтр стоит на обоих логгерах, access-запись выходит уже без секрета."""
    monkeypatch.setenv("SESSION_SECRET", SESSION_SECRET)
    stream = io.StringIO()

    configure_uvicorn_logging(stream)

    for name in ("uvicorn.access", "uvicorn.error"):
        filters = logging.getLogger(name).filters
        assert any(isinstance(item, AccessLogRedactionFilter) for item in filters)

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:5000",
        "GET",
        "/callback?token=query-secret&page=2",
        "1.1",
        200,
    )

    output = stream.getvalue()
    assert "query-secret" not in output
    assert "page=2" in output


def test_access_logs_disabled_when_redaction_impossible(
    uvicorn_loggers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Если фильтр подключить нельзя, access-логгер отключается целиком."""
    original_add_filter = logging.Logger.addFilter

    def failing_add_filter(self: logging.Logger, filter: logging.Filter) -> None:
        if self.name == "uvicorn.access":
            raise RuntimeError("filter cannot be attached")
        original_add_filter(self, filter)

    monkeypatch.setattr(logging.Logger, "addFilter", failing_add_filter)

    configure_uvicorn_logging(io.StringIO())

    assert logging.getLogger("uvicorn.access").disabled is True


def test_real_uvicorn_access_log_is_masked(uvicorn_loggers: None) -> None:
    """Настоящий uvicorn 0.54 с `log_config=None` пишет access-лог без секрета."""
    status_code, output = serve_request(io.StringIO())

    assert status_code == 200
    assert "S3cr3t" not in output
    assert "/ping?token=***" in output
    assert '"event": "uvicorn.access"' in output
    # `uvicorn.error` не теряет сообщения без своего `dictConfig`.
    assert '"event": "uvicorn.error"' in output


def test_real_uvicorn_keeps_access_disabled_when_filter_impossible(
    uvicorn_loggers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed переживает запуск: отключённый access-лог молчит."""
    original_add_filter = logging.Logger.addFilter

    def failing_add_filter(self: logging.Logger, filter: logging.Filter) -> None:
        if self.name == "uvicorn.access":
            raise RuntimeError("filter cannot be attached")
        original_add_filter(self, filter)

    monkeypatch.setattr(logging.Logger, "addFilter", failing_add_filter)

    status_code, output = serve_request(io.StringIO())

    assert status_code == 200
    assert "GET /ping" not in output
    assert "S3cr3t" not in output
    assert '"event": "uvicorn.error"' in output


def test_run_configures_uvicorn_logging_before_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run()` настраивает журнал `uvicorn` до запуска сервера."""
    events: list[object] = []
    served: list[tuple[str, int]] = []
    run_kwargs: list[dict[str, object]] = []

    def fake_run(app: object, host: str, port: int, **kwargs: object) -> None:
        served.append((host, port))
        run_kwargs.append(kwargs)

    module = types.ModuleType("uvicorn")
    module.run = fake_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", module)

    monkeypatch.setattr(
        entrypoint, "configure_logging", lambda stream: events.append(("app", stream))
    )
    monkeypatch.setattr(
        entrypoint,
        "configure_uvicorn_logging",
        lambda stream: events.append(("uvicorn", stream)),
    )
    monkeypatch.setattr(
        entrypoint,
        "load_app_settings",
        lambda: types.SimpleNamespace(host="127.0.0.1", port=8000),
    )
    monkeypatch.setattr(entrypoint, "build_app_engines", lambda settings: object())
    monkeypatch.setattr(entrypoint, "load_api_settings", lambda: object())
    monkeypatch.setattr(entrypoint, "create_api_engine", lambda settings: object())
    monkeypatch.setattr(
        entrypoint, "create_app", lambda settings, engines, api_engine=None: object()
    )

    entrypoint.run()

    assert events == [("app", sys.stdout), ("uvicorn", sys.stdout)]
    assert served == [("127.0.0.1", 8000)]
    # Свой `dictConfig` uvicorn отключён: иначе он сбросит fail-closed.
    assert run_kwargs == [{"log_config": None}]
