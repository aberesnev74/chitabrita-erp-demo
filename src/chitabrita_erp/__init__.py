"""ChitaBrita ERP application package."""

import logging

# Библиотечный логгер не печатает сам: обработчик появляется в
# `configure_logging`. Без заглушки запись уровня WARNING ушла бы
# в последний обработчик logging и попала в stderr.
logging.getLogger(__name__).addHandler(logging.NullHandler())

__version__: str = "0.1.0"
