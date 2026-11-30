"""Точка входа worker: `python -m chitabrita_erp.worker` (Task 7 R0-deploy).

Процесс строит `AppEngines` из `WorkerSettings` (только два рабочих
подключения), крутит `WorkerLoop` с интервалом и завершается по SIGTERM или
SIGINT: цикл останавливается, `WorkerLoop.close()` вызывается в `finally`.
Если блокировку держит другой экземпляр, первый `run_once()` возвращает
`False`, и процесс завершается без второго шага.

Интервал задаётся необязательной переменной `WORKER_INTERVAL_SECONDS`
(по умолчанию 30 секунд); имя записи heartbeat — `WORKER_NAME` (по
умолчанию `worker`). Секретов эти переменные не содержат.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading

from chitabrita_erp.config import load_worker_settings
from chitabrita_erp.db import build_app_engines
from chitabrita_erp.worker.runner import WorkerLoop

DEFAULT_INTERVAL_SECONDS = 30.0
DEFAULT_WORKER_NAME = "worker"

LOGGER = logging.getLogger(__name__)


def interval_seconds(raw: str | None = None) -> float:
    """Интервал цикла из значения переменной; некорректное — по умолчанию."""
    value = raw if raw is not None else os.environ.get("WORKER_INTERVAL_SECONDS")
    if value is None or not value.strip():
        return DEFAULT_INTERVAL_SECONDS
    try:
        parsed = float(value)
    except ValueError:
        LOGGER.warning("WORKER_INTERVAL_SECONDS не число: используется значение по умолчанию")
        return DEFAULT_INTERVAL_SECONDS
    if parsed <= 0:
        LOGGER.warning("WORKER_INTERVAL_SECONDS не положителен: используется значение по умолчанию")
        return DEFAULT_INTERVAL_SECONDS
    return parsed


def worker_name() -> str:
    """Имя записи heartbeat; пустое значение заменяется именем по умолчанию."""
    return os.environ.get("WORKER_NAME", "").strip() or DEFAULT_WORKER_NAME


def run(stop: threading.Event, interval: float) -> int:
    """Крутить цикл до сигнала остановки; вернуть код выхода.

    `close()` вызывается всегда, в том числе при исключении шага: блокировка
    PostgreSQL не должна оставаться за завершившимся процессом.
    """
    settings = load_worker_settings()
    engines = build_app_engines(settings)
    loop = WorkerLoop(engines, worker_name())
    try:
        while not stop.is_set():
            if not loop.run_once():
                LOGGER.info("worker lock is held by another instance; exiting")
                return 0
            stop.wait(interval)
    finally:
        loop.close()
    return 0


def _install_signal_handlers(stop: threading.Event) -> None:
    """SIGTERM и SIGINT только выставляют флаг остановки."""

    def handle(signum: int, _frame: object) -> None:
        LOGGER.info("worker received signal %s; stopping", signum)
        stop.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, handle)


def main() -> int:
    """Запустить worker до сигнала остановки."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    stop = threading.Event()
    _install_signal_handlers(stop)
    return run(stop, interval_seconds())


if __name__ == "__main__":
    raise SystemExit(main())
