"""Каталог первого среза: список, поиск, создание и изменение карточек.

Чтение идёт только через представления `core.catalog_list`,
`core.catalog_edit`, `core.group_list`, `core.point_list` и
`pricing.price_current`: роль `app_api` не имеет прав на базовые таблицы.
Запись идёт одной транзакцией через `core.save_catalog_change`; прямого DML
у приложения нет. Создание и изменение — в `service.py`, формы — в
`routes.py`.
"""

from __future__ import annotations

__all__: list[str] = []
