"""Импорт снимка каталога первого среза.

Тесты используют синтетические CSV-файлы: утверждённый каталог и цены в
репозиторий не входят. Проверяются отчёт, идемпотентность, правило 999,
закрытие прежней цены, откат транзакции, защита целевой базы и неизменность
файлов-источников. Отдельный тест генерирует синтетический снимок из 113
строк с ожидаемыми 76/37/33.

База — тестовая в контуре. Импорт выполняется подключением мигратора: таблицы
среза принадлежат `erp_migrator`, команда `core.save_catalog_change` для
`legacy_imported` не используется.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from ops.scripts.import_slice_catalog import (
    AmbiguousImportError,
    CatalogRow,
    PriceRow,
    _enforce_test_target,
    _resolve_database_url,
    import_catalog,
    import_from_files,
    load_snapshot,
    main,
    summarize,
)
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

from chitabrita_erp.config import BackupSettings, MigrationSettings
from chitabrita_erp.db import create_migration_engine

PROJECT_ROOT = Path(__file__).resolve().parents[2]
POINT_CODE = "test-point"
POINT_NAME = "Тестовая точка"

CATALOG_HEADER = ("item_id", "code", "canonical_name", "group", "unit", "kind")
PRICE_HEADER = (
    "catalog_code",
    "canonical_name",
    "channel",
    "price",
    "sellable",
    "source",
    "status",
    "valid_from",
    "valid_to",
)


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def engine(migration_settings: MigrationSettings) -> Iterator[Engine]:
    """Пустая база, поднятая до head; после модуля — снова пустая."""
    created = create_migration_engine(migration_settings)
    config = _alembic_config(created)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield created
    finally:
        command.downgrade(config, "base")
        created.dispose()


@pytest.fixture(scope="module")
def admin_engine(backup_settings: BackupSettings) -> Iterator[Engine]:
    """Административное подключение: чистит журнал, закрытый для мигратора."""
    created = create_engine(
        backup_settings.backup_admin_database_url, pool_pre_ping=True
    )
    try:
        yield created
    finally:
        created.dispose()


def _clear_slice(engine: Engine, admin_engine: Engine) -> None:
    # Журнал принадлежит app_core_owner и закрыт для мигратора: чистим
    # административным подключением, остальное — миграционным.
    with admin_engine.begin() as connection:
        connection.execute(text("DELETE FROM integration.outbox_action_keys"))
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM integration.outbox"))
        connection.execute(text("DELETE FROM pricing.sale_prices"))
        connection.execute(text("DELETE FROM core.catalog_items"))
        connection.execute(text("DELETE FROM core.item_groups"))
        connection.execute(text("DELETE FROM core.points"))


@pytest.fixture(autouse=True)
def clean_slice(engine: Engine, admin_engine: Engine) -> Iterator[None]:
    _clear_slice(engine, admin_engine)
    yield
    _clear_slice(engine, admin_engine)


def _write_catalog(
    path: Path,
    rows: list[dict[str, str]],
    header: tuple[str, ...] = CATALOG_HEADER,
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def _write_prices(
    path: Path,
    rows: list[dict[str, str]],
    header: tuple[str, ...] = PRICE_HEADER,
) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)


def _catalog_row(cat: str, name: str, group: str, kind: str = "product") -> dict[str, str]:
    return {
        "item_id": cat,
        "code": cat,
        "canonical_name": name,
        "group": group,
        "unit": "шт",
        "kind": kind,
    }


def _price_row(
    cat: str,
    price: str,
    sellable: str = "1",
    valid_from: str = "2026-05-01",
    status: str = "active",
    name: str = "",
) -> dict[str, str]:
    return {
        "catalog_code": cat,
        "canonical_name": name or cat,
        "channel": "касса",
        "price": price,
        "sellable": sellable,
        "source": "actual",
        "status": status,
        "valid_from": valid_from,
        "valid_to": "",
    }


def _file_fingerprint(path: Path) -> tuple[int, str]:
    return path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def _catalog_status(engine: Engine, cat: str) -> tuple[str, bool, str]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT status, sellable, type FROM core.catalog_items "
                    "WHERE cat = :cat"
                ),
                {"cat": cat},
            ).one()
        )


def _open_prices(engine: Engine, cat: str) -> list[tuple[Decimal, datetime | None]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT value, valid_to FROM pricing.sale_prices "
                "WHERE cat = :cat ORDER BY valid_from"
            ),
            {"cat": cat},
        ).all()
    return [(row[0], row[1]) for row in rows]


def _price_periods(
    engine: Engine, cat: str
) -> list[tuple[Decimal, datetime, datetime | None]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT value, valid_from, valid_to FROM pricing.sale_prices "
                "WHERE cat = :cat ORDER BY valid_from"
            ),
            {"cat": cat},
        ).all()
    return [(row[0], row[1], row[2]) for row in rows]


def _generated_snapshot() -> tuple[list[CatalogRow], list[PriceRow]]:
    """113 синтетических строк: 76 продаваемых, 37 нет, 33 по 999."""
    rows: list[CatalogRow] = []
    prices: list[PriceRow] = []
    for index in range(113):
        cat = f"CAT-G-{index:04d}"
        rows.append(
            CatalogRow(
                cat,
                f"Позиция {index}",
                f"Группа {index % 5}",
                "шт",
                "product",
                line=index + 2,
            )
        )
        if index < 33:
            price = Decimal("999.00")
            sellable = False
        elif index < 109:
            price = Decimal("100.00") + index
            sellable = True
        else:
            price = Decimal("1000.00") + index
            sellable = False
        prices.append(
            PriceRow(
                cat,
                price,
                sellable,
                POINT_CODE,
                POINT_NAME,
                line=index + 2,
            )
        )
    return rows, prices


def test_imports_catalog_and_prices_with_999_not_sellable(engine: Engine) -> None:
    """999 сохраняется ценой, но карточка остаётся `sellable=false`."""
    rows = [
        CatalogRow("CAT-T-1", "Хлеб тестовый", "Хлеб", "шт", "product"),
        CatalogRow("CAT-T-2", "Сдоба тестовая", "Сдоба", "шт", "product"),
        CatalogRow("CAT-T-3", "Суп тестовый", "Готовая еда", "шт", "ready_food"),
        CatalogRow("CAT-T-4", "Услуга тестовая", "Услуги", "шт", "service"),
    ]
    prices = [
        PriceRow("CAT-T-1", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-T-2", Decimal("999.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-T-3", Decimal("250.00"), False, POINT_CODE, POINT_NAME),
        PriceRow("CAT-T-4", Decimal("50.00"), True, POINT_CODE, POINT_NAME),
    ]

    report = import_catalog(engine, rows, prices)

    assert (report.imported, report.skipped, report.ambiguous) == (4, 0, 0)
    assert report.prices_imported == 4
    assert report.points_created == 1

    assert _catalog_status(engine, "CAT-T-1") == ("legacy_imported", True, "resale")
    assert _catalog_status(engine, "CAT-T-2") == ("legacy_imported", False, "resale")
    assert _catalog_status(engine, "CAT-T-3") == ("legacy_imported", False, "resale")
    assert _catalog_status(engine, "CAT-T-4") == ("legacy_imported", True, "service")

    assert _open_prices(engine, "CAT-T-2") == [(Decimal("999.00"), None)]

    with engine.connect() as connection:
        groups = connection.execute(text("SELECT count(*) FROM core.item_groups")).scalar_one()
        points = connection.execute(text("SELECT count(*) FROM core.points")).scalar_one()
    assert groups == 4
    assert points == 1


def test_duplicate_code_stops_before_writing(engine: Engine) -> None:
    rows = [
        CatalogRow("CAT-DUP", "Первая", "Хлеб", "шт", "product", line=2),
        CatalogRow("CAT-DUP", "Вторая", "Сдоба", "шт", "product", line=3),
        CatalogRow("CAT-OK", "Обычная", "Хлеб", "шт", "product", line=4),
    ]
    prices = [
        PriceRow("CAT-DUP", Decimal("100.00"), True, POINT_CODE, POINT_NAME, line=2),
        PriceRow("CAT-OK", Decimal("120.00"), True, POINT_CODE, POINT_NAME, line=3),
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM core.catalog_items")).scalar_one() == 0

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)

    assert (report.imported, report.skipped, report.ambiguous) == (1, 0, 2)
    assert {row.cat for row in report.ambiguous_rows} == {"CAT-DUP"}
    assert {row.line for row in report.ambiguous_rows} == {2, 3}
    assert all(row.name for row in report.ambiguous_rows)
    assert report.price_ambiguous == 1

    with engine.connect() as connection:
        cats = connection.execute(text("SELECT cat FROM core.catalog_items")).scalars().all()
    assert cats == ["CAT-OK"]
    assert _open_prices(engine, "CAT-DUP") == []


def test_same_name_for_different_cats_stops_before_writing(engine: Engine) -> None:
    """Нормализованное имя не даёт выбрать карточку: обе строки неоднозначны."""
    rows = [
        CatalogRow("CAT-N-1", "Одинаковое имя", "Хлеб", "шт", "product", line=2),
        CatalogRow("CAT-N-2", "  одинаковое   имя ", "Сдоба", "шт", "product", line=3),
        CatalogRow("CAT-N-3", "Разное имя", "Хлеб", "шт", "product", line=4),
    ]
    prices = [
        PriceRow("CAT-N-1", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-N-2", Decimal("110.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-N-3", Decimal("120.00"), True, POINT_CODE, POINT_NAME),
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)

    assert (report.imported, report.skipped, report.ambiguous) == (1, 0, 2)
    assert {row.cat for row in report.ambiguous_rows} == {"CAT-N-1", "CAT-N-2"}


def test_unknown_kind_is_ambiguous(engine: Engine) -> None:
    rows = [CatalogRow("CAT-K", "Странный вид", "Прочее", "шт", "mystery", line=2)]
    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, [])
    report = import_catalog(engine, rows, [], allow_ambiguous=True)
    assert (report.imported, report.ambiguous) == (0, 1)
    assert report.ambiguous_rows[0].reason == "unknown kind"
    assert report.ambiguous_rows[0].line == 2


def test_repeated_run_is_idempotent(engine: Engine) -> None:
    rows = [
        CatalogRow("CAT-I-1", "Хлеб", "Хлеб", "шт", "product"),
        CatalogRow("CAT-I-2", "Сдоба", "Сдоба", "шт", "product"),
    ]
    prices = [
        PriceRow("CAT-I-1", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-I-2", Decimal("999.00"), False, POINT_CODE, POINT_NAME),
    ]

    first = import_catalog(engine, rows, prices)
    second = import_catalog(engine, rows, prices)

    assert (first.imported, first.skipped, first.ambiguous) == (2, 0, 0)
    assert first.points_created == 1
    assert (second.imported, second.skipped, second.ambiguous) == (0, 2, 0)
    assert second.points_created == 0
    assert second.prices_imported == 0
    assert second.prices_skipped == 2

    with engine.connect() as connection:
        catalog_count = connection.execute(
            text("SELECT count(*) FROM core.catalog_items")
        ).scalar_one()
        price_count = connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices")
        ).scalar_one()
        point_count = connection.execute(text("SELECT count(*) FROM core.points")).scalar_one()
    assert catalog_count == 2
    assert price_count == 2
    assert point_count == 1


def test_new_price_closes_previous_per_point_and_channel(engine: Engine) -> None:
    rows = [CatalogRow("CAT-P", "Цена", "Хлеб", "шт", "product")]
    first = PriceRow(
        "CAT-P",
        Decimal("100.00"),
        True,
        POINT_CODE,
        POINT_NAME,
        valid_from=datetime(2026, 5, 1, tzinfo=UTC),
    )
    second = PriceRow(
        "CAT-P",
        Decimal("120.00"),
        True,
        POINT_CODE,
        POINT_NAME,
        valid_from=datetime(2026, 6, 1, tzinfo=UTC),
    )

    import_catalog(engine, rows, [first])
    report = import_catalog(engine, rows, [second])

    assert report.skipped == 1
    assert report.prices_closed == 1
    assert report.prices_imported == 1

    stored = _open_prices(engine, "CAT-P")
    assert len(stored) == 2
    assert stored[0][0] == Decimal("100.00")
    assert stored[0][1] is not None
    assert stored[0][1].astimezone(UTC) == datetime(2026, 6, 1, tzinfo=UTC)
    assert stored[1] == (Decimal("120.00"), None)


def test_equal_valid_from_starts_after_close_without_overlap(engine: Engine) -> None:
    rows = [CatalogRow("CAT-EQ", "Цена", "Хлеб", "шт", "product")]
    start = datetime(2026, 5, 1, tzinfo=UTC)

    import_catalog(
        engine,
        rows,
        [PriceRow("CAT-EQ", Decimal("100.00"), True, POINT_CODE, POINT_NAME, valid_from=start)],
    )
    report = import_catalog(
        engine,
        rows,
        [PriceRow("CAT-EQ", Decimal("120.00"), True, POINT_CODE, POINT_NAME, valid_from=start)],
    )

    assert report.prices_closed == 1
    periods = _price_periods(engine, "CAT-EQ")
    assert len(periods) == 2
    _old_value, old_from, old_to = periods[0]
    _new_value, new_from, new_to = periods[1]
    assert old_to is not None
    assert new_from.astimezone(UTC) == old_to.astimezone(UTC) == start + timedelta(
        microseconds=1
    )
    assert new_to is None


def test_price_without_catalog_row_stops_and_reports(engine: Engine) -> None:
    rows = [CatalogRow("CAT-ONLY", "Есть", "Хлеб", "шт", "product")]
    prices = [
        PriceRow("CAT-ONLY", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-GHOST", Decimal("200.00"), True, POINT_CODE, POINT_NAME),
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)

    assert report.imported == 1
    assert report.prices_imported == 1
    assert report.price_ambiguous == 1
    assert report.price_ambiguous_rows[0].cat == "CAT-GHOST"


def test_source_files_are_not_modified(engine: Engine, tmp_path: Path) -> None:
    catalog_path = tmp_path / "catalog_synthetic.csv"
    prices_path = tmp_path / "sale_prices_synthetic.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-F-1", "Файл", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-F-1", "100.00")])

    before = (_file_fingerprint(catalog_path), _file_fingerprint(prices_path))
    report = import_from_files(
        engine,
        catalog_path,
        prices_path,
        point_code=POINT_CODE,
        point_name=POINT_NAME,
    )
    after = (_file_fingerprint(catalog_path), _file_fingerprint(prices_path))

    assert report.imported == 1
    assert before == after
    assert os.stat(catalog_path).st_size > 0
    assert os.stat(prices_path).st_size > 0


def test_generated_113_row_snapshot_totals(engine: Engine) -> None:
    rows, prices = _generated_snapshot()

    summary = summarize(rows, prices)
    assert summary.total_rows == 113
    assert summary.importable_rows == 113
    assert summary.ambiguous_rows == 0
    assert summary.sellable == 76
    assert summary.not_sellable == 37
    assert summary.prohibited_999 == 33
    assert summary.price_ambiguous == 0
    assert summary.price_inactive == 0

    report = import_catalog(engine, rows, prices)
    assert report.imported == 113
    assert report.points_created == 1

    with engine.connect() as connection:
        total = connection.execute(text("SELECT count(*) FROM core.catalog_items")).scalar_one()
        sellable = connection.execute(
            text("SELECT count(*) FROM core.catalog_items WHERE sellable")
        ).scalar_one()
        groups = connection.execute(text("SELECT count(*) FROM core.item_groups")).scalar_one()
        price_count = connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices")
        ).scalar_one()
        nine = connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices WHERE value = 999")
        ).scalar_one()
    assert total == 113
    assert sellable == 76
    assert groups == 5
    assert price_count == 113
    assert nine == 33


def test_transaction_rolls_back_when_price_insert_fails(engine: Engine) -> None:
    """Ошибка вставки цены после карточек откатывает карточки, группы и точку."""
    rows = [CatalogRow("CAT-R", "Откат", "Хлеб", "шт", "product")]
    prices = [
        PriceRow(
            "CAT-R",
            Decimal("100.00"),
            True,
            POINT_CODE,
            POINT_NAME,
            valid_from=datetime(2026, 6, 1, tzinfo=UTC),
            valid_to=datetime(2026, 5, 1, tzinfo=UTC),
        )
    ]

    with pytest.raises(IntegrityError):
        import_catalog(engine, rows, prices)

    with engine.connect() as connection:
        for table in ("core.catalog_items", "core.item_groups", "core.points", "pricing.sale_prices"):
            assert connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


def test_duplicate_price_is_ambiguous(engine: Engine) -> None:
    rows = [CatalogRow("CAT-DP", "Дубль цены", "Хлеб", "шт", "product")]
    prices = [
        PriceRow("CAT-DP", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-DP", Decimal("110.00"), True, POINT_CODE, POINT_NAME),
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)
    assert report.imported == 1
    assert report.price_ambiguous == 2
    assert report.prices_imported == 0
    assert _open_prices(engine, "CAT-DP") == []


def test_unknown_channel_is_ambiguous(engine: Engine) -> None:
    rows = [CatalogRow("CAT-CH", "Канал", "Хлеб", "шт", "product")]
    prices = [
        PriceRow(
            "CAT-CH",
            Decimal("100.00"),
            True,
            POINT_CODE,
            POINT_NAME,
            channel="магазин",
        )
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)
    assert report.price_ambiguous == 1
    assert report.prices_imported == 0
    assert _catalog_status(engine, "CAT-CH") == ("legacy_imported", False, "resale")


def test_non_finite_and_negative_prices_are_ambiguous(engine: Engine) -> None:
    rows = [
        CatalogRow("CAT-NAN", "NaN", "Хлеб", "шт", "product"),
        CatalogRow("CAT-INF", "Infinity", "Хлеб", "шт", "product"),
        CatalogRow("CAT-NEG", "Минус", "Хлеб", "шт", "product"),
    ]
    prices = [
        PriceRow("CAT-NAN", Decimal("NaN"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-INF", Decimal("Infinity"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-NEG", Decimal("-1"), True, POINT_CODE, POINT_NAME),
    ]

    with pytest.raises(AmbiguousImportError):
        import_catalog(engine, rows, prices)

    report = import_catalog(engine, rows, prices, allow_ambiguous=True)
    assert report.imported == 3
    assert report.price_ambiguous == 3
    assert report.prices_imported == 0
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT count(*) FROM pricing.sale_prices")
        ).scalar_one() == 0


def test_missing_csv_column_is_rejected(tmp_path: Path) -> None:
    catalog_path = tmp_path / "catalog_missing.csv"
    prices_path = tmp_path / "prices_ok.csv"
    _write_catalog(
        catalog_path,
        [
            {
                "item_id": "CAT-1",
                "code": "CAT-1",
                "canonical_name": "Позиция",
                "group": "Хлеб",
                "unit": "шт",
            }
        ],
        header=("item_id", "code", "canonical_name", "group", "unit"),
    )
    _write_prices(prices_path, [_price_row("CAT-1", "100.00")])

    with pytest.raises(ValueError, match="missing columns"):
        load_snapshot(
            catalog_path, prices_path, point_code=POINT_CODE, point_name=POINT_NAME
        )

    catalog_ok = tmp_path / "catalog_ok.csv"
    prices_missing = tmp_path / "prices_missing.csv"
    _write_catalog(catalog_ok, [_catalog_row("CAT-1", "Позиция", "Хлеб")])
    _write_prices(
        prices_missing,
        [{"catalog_code": "CAT-1", "sellable": "1"}],
        header=("catalog_code", "sellable"),
    )
    with pytest.raises(ValueError, match="missing columns"):
        load_snapshot(
            catalog_ok, prices_missing, point_code=POINT_CODE, point_name=POINT_NAME
        )


def test_inactive_price_is_reported_not_imported(engine: Engine) -> None:
    rows = [
        CatalogRow("CAT-INA", "Неактивная", "Хлеб", "шт", "product"),
        CatalogRow("CAT-ACT", "Активная", "Хлеб", "шт", "product"),
    ]
    prices = [
        PriceRow(
            "CAT-INA",
            Decimal("100.00"),
            True,
            POINT_CODE,
            POINT_NAME,
            status="inactive",
        ),
        PriceRow("CAT-ACT", Decimal("120.00"), True, POINT_CODE, POINT_NAME),
    ]

    report = import_catalog(engine, rows, prices)

    assert report.imported == 2
    assert report.price_inactive == 1
    assert report.prices_imported == 1
    assert _catalog_status(engine, "CAT-INA") == ("legacy_imported", False, "resale")
    assert _catalog_status(engine, "CAT-ACT") == ("legacy_imported", True, "resale")
    assert _open_prices(engine, "CAT-INA") == []
    assert _open_prices(engine, "CAT-ACT") == [(Decimal("120.00"), None)]


def test_core_managed_collision_is_counted_separately(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO core.catalog_items "
                "(cat, name, unit, status, sellable) "
                "VALUES ('CAT-M', 'Управляемая', 'шт', 'core_managed', true)"
            )
        )
    rows = [
        CatalogRow("CAT-M", "Из снимка", "Хлеб", "шт", "product"),
        CatalogRow("CAT-N", "Новая", "Хлеб", "шт", "product"),
    ]
    prices = [
        PriceRow("CAT-M", Decimal("100.00"), True, POINT_CODE, POINT_NAME),
        PriceRow("CAT-N", Decimal("120.00"), True, POINT_CODE, POINT_NAME),
    ]

    report = import_catalog(engine, rows, prices)

    assert report.imported == 1
    assert report.skipped == 0
    assert report.managed_collisions == 1
    assert report.prices_skipped_managed == 1
    assert report.prices_imported == 1
    with engine.connect() as connection:
        managed = connection.execute(
            text("SELECT name, sellable FROM core.catalog_items WHERE cat = 'CAT-M'")
        ).one()
    assert managed == ("Управляемая", True)
    assert _open_prices(engine, "CAT-M") == []
    assert _open_prices(engine, "CAT-N") == [(Decimal("120.00"), None)]


def test_dry_run_needs_no_database_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    catalog_path = tmp_path / "catalog.csv"
    prices_path = tmp_path / "prices.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-DRY", "Проба", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-DRY", "100.00")])

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
            "--dry-run",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_rows"] == 1
    assert payload["sellable"] == 1
    assert payload["price_ambiguous"] == 0
    assert payload["price_inactive"] == 0


def test_ambiguous_input_refuses_without_database_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    catalog_path = tmp_path / "catalog_dup.csv"
    prices_path = tmp_path / "prices_dup.csv"
    _write_catalog(
        catalog_path,
        [
            _catalog_row("CAT-D", "Первая", "Хлеб"),
            _catalog_row("CAT-D", "Вторая", "Сдоба"),
        ],
    )
    _write_prices(prices_path, [_price_row("CAT-D", "100.00")])

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
        ]
    )

    assert code == 2
    captured = capsys.readouterr()
    assert "--allow-ambiguous" in captured.err
    # Диагностика не должна требовать `--allow-ambiguous`: детали в stdout.
    assert "Первая" in captured.out
    assert "Вторая" in captured.out
    assert '"line": 2' in captured.out
    assert '"line": 3' in captured.out


def test_guard_refuses_non_test_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog_path = tmp_path / "catalog.csv"
    prices_path = tmp_path / "prices.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-GUARD", "Проба", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-GUARD", "100.00")])
    password = "GuardSecret123"

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
            "--database-url",
            f"postgresql+psycopg://user:{password}@localhost/other_db",
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "chitabrita_test" in captured.err
    assert password not in captured.out + captured.err


def test_resolve_database_url_reads_migration_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "postgresql+psycopg://user:secret@localhost/chitabrita_test"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    assert _resolve_database_url(None) == url


def test_resolve_database_url_requires_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="MIGRATION_DATABASE_URL"):
        _resolve_database_url(None)


def test_dry_run_prints_ambiguous_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog_path = tmp_path / "catalog_dup.csv"
    prices_path = tmp_path / "prices_dup.csv"
    _write_catalog(
        catalog_path,
        [
            _catalog_row("CAT-DD", "Первая", "Хлеб"),
            _catalog_row("CAT-DD", "Вторая", "Сдоба"),
        ],
    )
    _write_prices(prices_path, [_price_row("CAT-DD", "100.00")])

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
            "--dry-run",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ambiguous_rows"] == 2
    assert {detail["name"] for detail in payload["ambiguous_details"]} == {
        "Первая",
        "Вторая",
    }
    assert {detail["line"] for detail in payload["ambiguous_details"]} == {2, 3}


@pytest.mark.parametrize(
    "query",
    [
        "dbname=production",
        "host=evil.example",
        "hostaddr=evil.example",
        "port=6543",
        "user=other",
        "password=leak",
        "service=prod",
        "servicefile=/tmp/pg_service.conf",
        "passfile=/tmp/pgpass",
        "options=-csearch_path=public",
        "%20dbname=production",
        "dbname%20=production",
        "%09dbname=production",
        "%20host=evil.example",
        "host%09=evil.example",
    ],
)
def test_non_allowlisted_query_option_is_refused(
    query: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog_path = tmp_path / "catalog.csv"
    prices_path = tmp_path / "prices.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-Q", "Проба", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-Q", "100.00")])
    password = "GuardSecret123"

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
            "--database-url",
            f"postgresql+psycopg://user:{password}@localhost/chitabrita_test?{query}",
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "non-allowlisted options" in captured.err
    assert password not in captured.out + captured.err


def test_allowed_query_options_pass() -> None:
    _enforce_test_target(
        "postgresql+psycopg://user:GuardSecret123@localhost/chitabrita_test"
        "?sslmode=require&connect_timeout=5&application_name=erp",
        allow_non_test=None,
    )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://user:GuardSecret123@localhost",
        "postgresql+psycopg://user:GuardSecret123@localhost/",
    ],
)
def test_url_without_database_name_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="no database name") as failure:
        _enforce_test_target(url, allow_non_test=None)
    assert "GuardSecret123" not in str(failure.value)


@pytest.mark.parametrize(
    "url",
    [
        "sqlite:///local.db",
        "mysql+pymysql://user:GuardSecret123@localhost/chitabrita_test",
    ],
)
def test_non_postgres_url_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="only PostgreSQL") as failure:
        _enforce_test_target(url, allow_non_test=None)
    assert "GuardSecret123" not in str(failure.value)


def test_allow_non_test_matches_effective_database() -> None:
    _enforce_test_target(
        "postgresql+psycopg://user:GuardSecret123@localhost/chitabrita_test",
        allow_non_test=None,
    )
    _enforce_test_target(
        "postgresql+psycopg://user:GuardSecret123@localhost/other_db",
        allow_non_test="other_db",
    )


def test_allow_non_test_mismatch_is_refused() -> None:
    with pytest.raises(ValueError, match="does not match") as failure:
        _enforce_test_target(
            "postgresql+psycopg://user:GuardSecret123@localhost/other_db",
            allow_non_test="wrong_db",
        )
    assert "GuardSecret123" not in str(failure.value)

    with pytest.raises(ValueError, match="does not match"):
        _enforce_test_target(
            "postgresql+psycopg://user:GuardSecret123@localhost/chitabrita_test",
            allow_non_test="other_db",
        )


def test_allow_non_test_mismatch_via_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog_path = tmp_path / "catalog.csv"
    prices_path = tmp_path / "prices.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-MIS", "Проба", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-MIS", "100.00")])
    password = "GuardSecret123"

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
            "--database-url",
            f"postgresql+psycopg://user:{password}@localhost/other_db",
            "--allow-non-test=wrong_db",
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "does not match" in captured.err
    assert password not in captured.out + captured.err


@pytest.mark.parametrize("flag", ["--allow-n", "--allow-a"])
def test_argparse_rejects_abbreviated_flags(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as failure:
        main(
            [
                "--catalog",
                "x",
                "--prices",
                "y",
                "--point-code",
                "p",
                "--point-name",
                "P",
                flag,
                "value",
            ]
        )
    assert failure.value.code == 2


def test_main_uses_migration_url_from_environment(
    engine: Engine,
    migration_settings: MigrationSettings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Документированный путь: URL из окружения, без `--database-url`."""
    monkeypatch.setenv(
        "MIGRATION_DATABASE_URL", migration_settings.migration_database_url
    )
    catalog_path = tmp_path / "catalog_env.csv"
    prices_path = tmp_path / "prices_env.csv"
    _write_catalog(catalog_path, [_catalog_row("CAT-ENV", "Из окружения", "Хлеб")])
    _write_prices(prices_path, [_price_row("CAT-ENV", "100.00")])

    code = main(
        [
            "--catalog",
            str(catalog_path),
            "--prices",
            str(prices_path),
            "--point-code",
            POINT_CODE,
            "--point-name",
            POINT_NAME,
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["imported"] == 1
    assert _catalog_status(engine, "CAT-ENV")[0] == "legacy_imported"


def test_price_strings_parse_and_are_classified(tmp_path: Path) -> None:
    catalog_path = tmp_path / "catalog_strings.csv"
    prices_path = tmp_path / "prices_strings.csv"
    _write_catalog(
        catalog_path,
        [
            _catalog_row("CAT-P1", "NaN строка", "Хлеб"),
            _catalog_row("CAT-P2", "Текстовая цена", "Хлеб"),
            _catalog_row("CAT-P3", "Отрицательная", "Хлеб"),
        ],
    )
    _write_prices(
        prices_path,
        [
            _price_row("CAT-P1", "NaN", name="NaN строка"),
            _price_row("CAT-P2", "abc", name="Текстовая цена"),
            _price_row("CAT-P3", "-1", name="Отрицательная"),
        ],
    )

    rows, prices = load_snapshot(
        catalog_path, prices_path, point_code=POINT_CODE, point_name=POINT_NAME
    )

    assert len(prices) == 3
    assert prices[0].price is not None and not prices[0].price.is_finite()
    assert prices[1].price is None
    assert prices[2].price == Decimal("-1")

    summary = summarize(rows, prices)
    assert summary.price_ambiguous == 3
    assert {detail.line for detail in summary.price_ambiguous_details} == {2, 3, 4}
