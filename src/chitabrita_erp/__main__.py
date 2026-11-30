"""Точка входа приложения: `python -m chitabrita_erp`.

Журнал настраивается до создания приложения, чтобы сообщения сборки движков и
приложения уже проходили через фильтр секретов. Настройки читаются только из
окружения; при отсутствии обязательного значения приложение не стартует.
"""

from __future__ import annotations

import sys

from chitabrita_erp.app import create_app
from chitabrita_erp.config import load_api_settings, load_app_settings
from chitabrita_erp.db import build_app_engines, create_api_engine
from chitabrita_erp.logging_setup import configure_logging, configure_uvicorn_logging

# Адрес и порт прослушивания задаются настройками приложения. Значения по
# умолчанию — только петлевой адрес: наружу порт открывает отдельный прокси.


def run() -> None:
    """Настроить журнал, собрать приложение и запустить сервер.

    Настройки читаются `load_app_settings()`: при `APP_ENV=production`
    действуют строгие проверки, а административное и миграционное
    подключения приложению недоступны. `uvicorn` импортируется здесь, а не на
    уровне модуля: импорт пакета не требует серверной зависимости, а тест
    подменяет её через `sys.modules`.
    """
    import uvicorn

    configure_logging(sys.stdout)
    # Access-лог сервера содержит строку запроса: без фильтра он не выпускается.
    configure_uvicorn_logging(sys.stdout)
    settings = load_app_settings()
    engines = build_app_engines(settings)
    # Рабочее подключение `app_api` для чтения представлений первого среза.
    api_engine = create_api_engine(load_api_settings())
    app = create_app(settings, engines, api_engine)
    # `log_config=None`: uvicorn не пересобирает журналы своим `dictConfig`.
    # Иначе он сбросил бы отключение access-лога и снял бы наши фильтры,
    # и тогда fail-closed (отключение вместо незамаскированной записи) обходится.
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)


def main() -> None:
    """Точка входа командной строки."""
    run()


if __name__ == "__main__":
    main()
