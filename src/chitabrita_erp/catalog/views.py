"""Чтение каталога через представления роли `app_api`.

Представления принадлежат owner-ролям и выполняются с их правами: `app_api`
читает только представления и не имеет `SELECT` на базовые таблицы. Все
значения передаются в SQL связанными параметрами; пользовательский ввод не
попадает в текст запроса.

Поиск идёт по названию и CAT, фильтры — по группе и статусу. Пагинация
считается по общему числу строк; номер страницы вне диапазона приводится к
ближайшей допустимой, чтобы пустая страница не выглядела ошибкой.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import Connection, text

# Размер страницы по умолчанию и предел, который принимает сервис.
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

# Статусы карточки, по которым можно фильтровать список.
CATALOG_STATUSES: frozenset[str] = frozenset({"legacy_imported", "core_managed"})

CATALOG_COLUMNS = (
    "c.id, c.cat, c.name, c.type, c.group_id, c.group_name, c.unit, c.status, "
    "c.draft, c.sellable, c.stock_mode, c.tax, c.measure_name, c.version, "
    "c.created_at, c.updated_at"
)
CATALOG_SELECT = (
    "SELECT "
    + CATALOG_COLUMNS
    + ", (SELECT p.value FROM pricing.price_current p "
    "WHERE p.cat = c.cat AND p.channel = 'касса' "
    "ORDER BY p.point_id LIMIT 1) AS sale_price "
    "FROM core.catalog_list c"
)
CATALOG_COUNT = "SELECT count(*) FROM core.catalog_list c"
CATALOG_ORDER = " ORDER BY c.name ASC, c.cat ASC LIMIT :limit OFFSET :offset"

# Отдельное представление для формы редактирования: список `catalog_list`
# намеренно не отдаёт закупочную цену, а форме она нужна для заполнения.
EDIT_COLUMNS = (
    "cat, name, type, group_id, unit, status, draft, sellable, stock_mode, "
    "cost_price, tax, measure_name, version"
)
EDIT_SELECT = "SELECT " + EDIT_COLUMNS + " FROM core.catalog_edit"

PRICE_COLUMNS = "cat, point_id, channel, value, is_unusual"
PRICE_SELECT = "SELECT " + PRICE_COLUMNS + " FROM pricing.price_current"

GROUP_SELECT = (
    "SELECT id, code, name, parent_id, is_active "
    "FROM core.group_list ORDER BY name ASC, id ASC"
)
POINT_SELECT = (
    "SELECT id, code, name, is_active "
    "FROM core.point_list ORDER BY name ASC, id ASC"
)
POINT_FIRST_SELECT = (
    "SELECT id, code, name, is_active FROM core.point_list "
    "WHERE is_active ORDER BY id ASC LIMIT 1"
)


@dataclass(frozen=True)
class GroupRow:
    """Группа каталога для фильтра списка."""

    id: int
    code: str
    name: str
    parent_id: int | None
    is_active: bool


@dataclass(frozen=True)
class PointRow:
    """Точка продаж; нужна выбору точки в следующих задачах."""

    id: int
    code: str
    name: str
    is_active: bool


@dataclass(frozen=True)
class CatalogRow:
    """Строка списка каталога из представления `core.catalog_list`."""

    id: int
    cat: str
    name: str
    type: str
    group_id: int | None
    group_name: str | None
    unit: str
    status: str
    draft: bool
    sellable: bool
    stock_mode: str
    tax: str | None
    measure_name: str | None
    version: int
    created_at: datetime
    updated_at: datetime
    sale_price: Decimal | None = None


@dataclass(frozen=True)
class CatalogEditRow:
    """Строка формы редактирования из представления `core.catalog_edit`."""

    cat: str
    name: str
    type: str
    group_id: int | None
    unit: str
    status: str
    draft: bool
    sellable: bool
    stock_mode: str
    cost_price: Decimal | None
    tax: str | None
    measure_name: str | None
    version: int


@dataclass(frozen=True)
class CurrentPrice:
    """Действующая цена из представления `pricing.price_current`.

    `is_unusual` — вычисленный базой признак нулевой цены. Ноль допускается,
    продажа не запрещается; признак только показывается пользователю.
    """

    value: Decimal
    is_unusual: bool


@dataclass(frozen=True)
class CatalogPage:
    """Одна страница списка и общее число найденных строк."""

    items: list[CatalogRow]
    total: int
    page: int
    page_size: int

    @property
    def total_pages(self) -> int:
        """Число страниц; на пустом результате — одна пустая страница."""
        size = max(1, self.page_size)
        return max(1, (self.total + size - 1) // size)

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages


def _escape_like(value: str) -> str:
    """Экранировать символы шаблона `LIKE`, чтобы они искались буквально."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like_pattern(search: str) -> str:
    """Шаблон поиска по подстроке без управляющих символов `LIKE`."""
    return "%" + _escape_like(search) + "%"


def _catalog_row(row: Mapping[Any, Any]) -> CatalogRow:
    return CatalogRow(
        id=int(row["id"]),
        cat=str(row["cat"]),
        name=str(row["name"]),
        type=str(row["type"]),
        group_id=int(row["group_id"]) if row["group_id"] is not None else None,
        group_name=str(row["group_name"]) if row["group_name"] is not None else None,
        unit=str(row["unit"]),
        status=str(row["status"]),
        draft=bool(row["draft"]),
        sellable=bool(row["sellable"]),
        sale_price=(
            Decimal(str(row["sale_price"])) if row.get("sale_price") is not None else None
        ),
        stock_mode=str(row["stock_mode"]),
        tax=str(row["tax"]) if row["tax"] is not None else None,
        measure_name=str(row["measure_name"]) if row["measure_name"] is not None else None,
        version=int(row["version"]),
        created_at=cast(datetime, row["created_at"]),
        updated_at=cast(datetime, row["updated_at"]),
    )


def _where_clause(
    search: str, group_id: int | None, status: str | None
) -> tuple[str, dict[str, object]]:
    """Собрать постоянные фрагменты `WHERE` и связанные значения.

    Текст условия состоит только из констант модуля; пользовательские
    значения попадают исключительно в словарь параметров.
    """
    clauses: list[str] = []
    params: dict[str, object] = {}

    if search:
        clauses.append(
            "(name ILIKE :search ESCAPE '\\' OR cat ILIKE :search ESCAPE '\\')"
        )
        params["search"] = _like_pattern(search)

    if group_id is not None:
        clauses.append("group_id = :group_id")
        params["group_id"] = group_id

    if status is not None:
        clauses.append("status = :status")
        params["status"] = status

    if not clauses:
        return "", params
    return " WHERE " + " AND ".join(clauses), params


def norm_page(value: int) -> int:
    """Номер страницы не может быть меньше первой."""
    return value if value >= 1 else 1


def norm_page_size(value: int) -> int:
    """Размер страницы ограничен сверху, чтобы запрос не читал всю таблицу."""
    if value < 1:
        return DEFAULT_PAGE_SIZE
    return min(value, MAX_PAGE_SIZE)


def list_catalog(
    connection: Connection,
    *,
    search: str = "",
    group_id: int | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> CatalogPage:
    """Страница списка каталога с поиском, фильтрами и пагинацией."""
    search = search.strip()
    if status is not None and status not in CATALOG_STATUSES:
        status = None
    page = norm_page(page)
    page_size = norm_page_size(page_size)

    where, params = _where_clause(search, group_id, status)

    total = int(
        connection.execute(text(CATALOG_COUNT + where), params).scalar_one()
    )
    if total == 0:
        return CatalogPage(items=[], total=0, page=1, page_size=page_size)

    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    page_params = dict(params)
    page_params["limit"] = page_size
    page_params["offset"] = (page - 1) * page_size

    rows = connection.execute(
        text(CATALOG_SELECT + where + CATALOG_ORDER), page_params
    ).mappings()
    return CatalogPage(
        items=[_catalog_row(row) for row in rows.all()],
        total=total,
        page=page,
        page_size=page_size,
    )


def list_groups(connection: Connection) -> list[GroupRow]:
    """Все группы каталога для фильтра."""
    rows = connection.execute(text(GROUP_SELECT)).mappings().all()
    return [
        GroupRow(
            id=int(row["id"]),
            code=str(row["code"]),
            name=str(row["name"]),
            parent_id=int(row["parent_id"]) if row["parent_id"] is not None else None,
            is_active=bool(row["is_active"]),
        )
        for row in rows
    ]


def list_points(connection: Connection) -> list[PointRow]:
    """Все точки продаж из представления `core.point_list`."""
    rows = connection.execute(text(POINT_SELECT)).mappings().all()
    return [
        PointRow(
            id=int(row["id"]),
            code=str(row["code"]),
            name=str(row["name"]),
            is_active=bool(row["is_active"]),
        )
        for row in rows
    ]


def first_active_point(connection: Connection) -> PointRow | None:
    """Первая активная точка: точка по умолчанию для новой карточки."""
    row = connection.execute(text(POINT_FIRST_SELECT)).mappings().first()
    if row is None:
        return None
    return PointRow(
        id=int(row["id"]),
        code=str(row["code"]),
        name=str(row["name"]),
        is_active=bool(row["is_active"]),
    )


def get_catalog_edit_item(connection: Connection, cat: str) -> CatalogEditRow | None:
    """Карточка для формы редактирования; `None`, если CAT не найден."""
    row = connection.execute(
        text(EDIT_SELECT + " WHERE cat = :cat"), {"cat": cat}
    ).mappings().first()
    if row is None:
        return None
    return CatalogEditRow(
        cat=str(row["cat"]),
        name=str(row["name"]),
        type=str(row["type"]),
        group_id=int(row["group_id"]) if row["group_id"] is not None else None,
        unit=str(row["unit"]),
        status=str(row["status"]),
        draft=bool(row["draft"]),
        sellable=bool(row["sellable"]),
        stock_mode=str(row["stock_mode"]),
        cost_price=(
            Decimal(str(row["cost_price"])) if row["cost_price"] is not None else None
        ),
        tax=str(row["tax"]) if row["tax"] is not None else None,
        measure_name=(
            str(row["measure_name"]) if row["measure_name"] is not None else None
        ),
        version=int(row["version"]),
    )


def get_current_price(
    connection: Connection, *, cat: str, point_id: int, channel: str
) -> CurrentPrice | None:
    """Действующая цена карточки на точке и канале; `None`, если цены нет.

    Признак `is_unusual` читается из представления, а не пересчитывается в
    приложении: источник — вычисленный столбец `pricing.sale_prices`.
    """
    row = connection.execute(
        text(
            PRICE_SELECT
            + " WHERE cat = :cat AND point_id = :point_id "
            "AND channel = CAST(:channel AS pricing.price_channel)"
        ),
        {"cat": cat, "point_id": point_id, "channel": channel},
    ).mappings().first()
    if row is None:
        return None
    return CurrentPrice(
        value=Decimal(str(row["value"])),
        is_unusual=bool(row["is_unusual"]),
    )


__all__ = [
    "CATALOG_STATUSES",
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "CatalogEditRow",
    "CatalogPage",
    "CatalogRow",
    "CurrentPrice",
    "GroupRow",
    "PointRow",
    "first_active_point",
    "get_catalog_edit_item",
    "get_current_price",
    "list_catalog",
    "list_groups",
    "list_points",
]
