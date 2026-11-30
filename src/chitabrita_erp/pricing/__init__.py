"""Продажные цены первого среза: история и действующая цена.

Запись идёт одной транзакцией через `core.save_catalog_change` в режиме
`price_only`: приложение не пишет в `pricing.sale_prices` напрямую. Чтение
действующей цены — через представление `pricing.price_current`. Сервис —
`service.py`, форма смены цены — `routes.py`.
"""

from __future__ import annotations

__all__: list[str] = []
