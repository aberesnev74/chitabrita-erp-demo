"""Синтетические демо-данные для локального контура.

Никаких реальных каталогов, рецептур и финансов: только вымышленные позиции.
Скрипт идемпотентен: повторный запуск не создаёт дубли карточек и цен.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Engine, create_engine, text

from chitabrita_erp.auth.passwords import hash_password
from chitabrita_erp.catalog.service import CatalogDraft, create_catalog_item
from chitabrita_erp.config import load_api_settings, load_backup_settings
from chitabrita_erp.db import create_api_engine
from chitabrita_erp.pricing.service import append_price

DEMO_USER = "demo"
DEMO_PASSWORD = "DemoPass123!"
DEMO_POINT_CODE = "demo-point"
DEMO_POINT_NAME = "Демонстрационная точка"

# Имена намеренно вымышленные и не совпадают с рабочим каталогом.
REAL_CATALOG_NAMES: frozenset[str] = frozenset()

DEMO_GROUPS: tuple[tuple[str, str], ...] = (
    ("demo-bread", "Демо-хлеб"),
    ("demo-pastry", "Демо-сдоба"),
    ("demo-drinks", "Демо-напитки"),
)


@dataclass(frozen=True)
class DemoItem:
    name: str
    group_code: str
    price: Decimal
    cost_price: Decimal


DEMO_ITEMS: tuple[DemoItem, ...] = (
    DemoItem("Демо-хлеб 01", "demo-bread", Decimal("120.00"), Decimal("60.00")),
    DemoItem("Демо-хлеб 02", "demo-bread", Decimal("135.00"), Decimal("68.00")),
    DemoItem("Демо-хлеб 03", "demo-bread", Decimal("150.00"), Decimal("75.00")),
    DemoItem("Демо-хлеб 04", "demo-bread", Decimal("165.00"), Decimal("82.00")),
    DemoItem("Демо-сдоба 05", "demo-pastry", Decimal("90.00"), Decimal("45.00")),
    DemoItem("Демо-сдоба 06", "demo-pastry", Decimal("95.00"), Decimal("47.00")),
    DemoItem("Демо-сдоба 07", "demo-pastry", Decimal("110.00"), Decimal("55.00")),
    DemoItem("Демо-сдоба 08", "demo-pastry", Decimal("125.00"), Decimal("62.00")),
    DemoItem("Демо-сдоба 09", "demo-pastry", Decimal("140.00"), Decimal("70.00")),
    DemoItem("Демо-сдоба 10", "demo-pastry", Decimal("155.00"), Decimal("77.00")),
    DemoItem("Демо-напиток 11", "demo-drinks", Decimal("80.00"), Decimal("40.00")),
    DemoItem("Демо-напиток 12", "demo-drinks", Decimal("100.00"), Decimal("50.00")),
)


def _point_id(connection) -> int:
    return int(
        connection.execute(
            text(
                "INSERT INTO core.points (code, name) VALUES (:code, :name) "
                "ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name "
                "RETURNING id"
            ),
            {"code": DEMO_POINT_CODE, "name": DEMO_POINT_NAME},
        ).scalar_one()
    )


def _group_ids(connection) -> dict[str, int]:
    result: dict[str, int] = {}
    for code, name in DEMO_GROUPS:
        result[code] = int(
            connection.execute(
                text(
                    "INSERT INTO core.item_groups (code, name) VALUES (:code, :name) "
                    "ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name "
                    "RETURNING id"
                ),
                {"code": code, "name": name},
            ).scalar_one()
        )
    return result


def _user_id(connection) -> int:
    return int(
        connection.execute(
            text(
                "INSERT INTO access.users (name, password_hash) "
                "VALUES (:name, :password_hash) "
                "ON CONFLICT (name) DO UPDATE SET password_hash = EXCLUDED.password_hash "
                "RETURNING id"
            ),
            {"name": DEMO_USER, "password_hash": hash_password(DEMO_PASSWORD)},
        ).scalar_one()
    )


def _grant_manager(connection, user_id: int) -> None:
    connection.execute(
        text("INSERT INTO access.roles (name) VALUES ('manager') ON CONFLICT DO NOTHING")
    )
    connection.execute(
        text(
            "INSERT INTO access.user_roles (user_id, role) VALUES (:user_id, 'manager') "
            "ON CONFLICT DO NOTHING"
        ),
        {"user_id": user_id},
    )


def seed(admin_engine: Engine, api_engine: Engine) -> dict[str, int]:
    """Создать точку, группы, пользователя, карточки и историю цен."""
    with admin_engine.begin() as connection:
        point_id = _point_id(connection)
        groups = _group_ids(connection)
        user_id = _user_id(connection)
        _grant_manager(connection, user_id)

    cats: list[str] = []
    for index, item in enumerate(DEMO_ITEMS, start=1):
        cats.append(
            create_catalog_item(
                api_engine,
                CatalogDraft(
                    name=item.name,
                    group_id=groups[item.group_code],
                    unit="шт",
                    price=item.price,
                    cost_price=item.cost_price,
                    sellable=True,
                    type="resale",
                    tax="NONE",
                    measure_name="шт",
                ),
                user_id,
                form_key=f"demo-seed-{index:02d}",
            )
        )

    # История цены для двух карточек: новая цена закрывает прежнюю датой.
    append_price(
        api_engine,
        cats[0],
        point_id,
        "касса",
        Decimal("130.00"),
        user_id,
        form_key="demo-price-01",
    )
    append_price(
        api_engine,
        cats[1],
        point_id,
        "касса",
        Decimal("145.00"),
        user_id,
        form_key="demo-price-02",
    )

    with admin_engine.connect() as connection:
        counts = {
            "cards": int(
                connection.execute(text("SELECT count(*) FROM core.catalog_items")).scalar_one()
            ),
            "prices": int(
                connection.execute(text("SELECT count(*) FROM pricing.sale_prices")).scalar_one()
            ),
            "audit": int(
                connection.execute(text("SELECT count(*) FROM audit.change_log")).scalar_one()
            ),
            "outbox": int(
                connection.execute(text("SELECT count(*) FROM integration.outbox")).scalar_one()
            ),
        }
    return counts


def main() -> int:
    admin_engine = create_engine(
        load_backup_settings().backup_admin_database_url, pool_pre_ping=True
    )
    api_engine = create_api_engine(load_api_settings())
    try:
        counts = seed(admin_engine, api_engine)
    finally:
        api_engine.dispose()
        admin_engine.dispose()
    print(
        "DEMO_SEED_OK "
        f"cards={counts['cards']} prices={counts['prices']} "
        f"audit={counts['audit']} outbox={counts['outbox']}"
    )
    print(f"Вход: {DEMO_USER} / {DEMO_PASSWORD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
