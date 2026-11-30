"""Проверка синтетических демо-данных: без реального каталога."""

from demo.seed_demo import DEMO_GROUPS, DEMO_ITEMS, REAL_CATALOG_NAMES


def test_demo_items_are_unique_and_synthetic():
    names = [item.name for item in DEMO_ITEMS]
    assert len(names) == 12
    assert len(set(names)) == 12
    assert not (set(names) & REAL_CATALOG_NAMES)


def test_demo_groups_and_prices():
    assert len(DEMO_GROUPS) == 3
    assert {item.group_code for item in DEMO_ITEMS} <= {code for code, _ in DEMO_GROUPS}
    assert all(item.price > 0 and item.cost_price >= 0 for item in DEMO_ITEMS)
