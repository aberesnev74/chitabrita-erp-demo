"""Точка входа `python -m chitabrita_erp` (Task 11).

Импорт модуля не запускает сервер: запуск возможен только через `run()` или
`python -m`. Журнал настраивается раньше создания приложения, чтобы ошибки
сборки движков уже маскировались. Сам `uvicorn` подменяется модулем в
`sys.modules`: проверяется порядок вызовов, а не работа сервера.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import types
from collections.abc import Iterator

import pytest

from chitabrita_erp import __main__ as entrypoint


@pytest.fixture
def fake_uvicorn(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[tuple[str, int, object]]]:
    """Подменить `uvicorn` модулем, записывающим адрес, порт и параметры."""
    served: list[tuple[str, int, object]] = []

    def fake_run(app: object, host: str, port: int, **kwargs: object) -> None:
        served.append((host, port, kwargs.get("log_config")))

    module = types.ModuleType("uvicorn")
    module.run = fake_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", module)
    yield served


@pytest.fixture
def uvicorn_loggers() -> Iterator[None]:
    """Вернуть глобальные логгеры `uvicorn` в исходное состояние после теста."""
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


def test_import_does_not_start_server() -> None:
    """Импорт модуля завершается сразу: сервер не поднимается."""
    result = subprocess.run(
        [sys.executable, "-c", "import chitabrita_erp.__main__"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0
    assert "Uvicorn running" not in result.stdout + result.stderr


def test_run_configures_logging_before_creating_app(
    monkeypatch: pytest.MonkeyPatch,
    fake_uvicorn: list[tuple[str, int, object]],
    uvicorn_loggers: None,
) -> None:
    """Порядок запуска: журнал, настройки, движки, приложение, сервер."""
    events: list[object] = []

    def fake_configure_logging(stream: object) -> None:
        events.append(("logging", stream))

    def fake_load_app_settings() -> types.SimpleNamespace:
        events.append("settings")
        return types.SimpleNamespace(host="127.0.0.1", port=8000)

    def fake_build_engines(settings: object) -> object:
        events.append("engines")
        return object()

    def fake_load_api_settings() -> object:
        events.append("api_settings")
        return object()

    def fake_create_api_engine(settings: object) -> object:
        events.append("api_engine")
        return object()

    def fake_create_app(
        settings: object, engines: object, api_engine: object = None
    ) -> object:
        events.append(("app", api_engine is not None))
        return object()

    monkeypatch.setattr(entrypoint, "configure_logging", fake_configure_logging)
    monkeypatch.setattr(entrypoint, "load_app_settings", fake_load_app_settings)
    monkeypatch.setattr(entrypoint, "build_app_engines", fake_build_engines)
    monkeypatch.setattr(entrypoint, "load_api_settings", fake_load_api_settings)
    monkeypatch.setattr(entrypoint, "create_api_engine", fake_create_api_engine)
    monkeypatch.setattr(entrypoint, "create_app", fake_create_app)

    entrypoint.run()

    assert events == [
        ("logging", sys.stdout),
        "settings",
        "engines",
        "api_settings",
        "api_engine",
        ("app", True),
    ]
    assert fake_uvicorn == [("127.0.0.1", 8000, None)]


def test_main_uses_default_run_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`main()` не обходит настройку журнала: вызывает `run`."""
    calls: list[str] = []
    monkeypatch.setattr(entrypoint, "run", lambda: calls.append("run"))

    entrypoint.main()

    assert calls == ["run"]


def test_run_uses_host_and_port_from_settings(
    monkeypatch: pytest.MonkeyPatch,
    fake_uvicorn: list[tuple[str, int, object]],
    uvicorn_loggers: None,
) -> None:
    """Адрес и порт берутся из настроек приложения, а не из аргументов."""
    monkeypatch.setattr(entrypoint, "configure_logging", lambda stream: None)
    monkeypatch.setattr(
        entrypoint,
        "load_app_settings",
        lambda: types.SimpleNamespace(host="127.0.0.1", port=9000),
    )
    monkeypatch.setattr(entrypoint, "build_app_engines", lambda settings: object())
    monkeypatch.setattr(entrypoint, "load_api_settings", lambda: object())
    monkeypatch.setattr(entrypoint, "create_api_engine", lambda settings: object())
    monkeypatch.setattr(
        entrypoint, "create_app", lambda settings, engines, api_engine=None: object()
    )

    entrypoint.run()

    assert fake_uvicorn == [("127.0.0.1", 9000, None)]
