"""Импорт утверждённого снимка каталога и продажных цен первого среза.

Скрипт переносит локальный CSV каталога (113 CAT) и CSV продажных цен в
таблицы `core` и `pricing`. Утверждённые файлы в репозиторий не входят:
пути передаются явно, скрипт открывает их только на чтение и ничего не
пишет за пределами целевой базы.

Оркестратор `core.save_catalog_change` намеренно не используется: он
отклоняет запись `legacy_imported`, а импорт как раз создаёт такие карточки.
Запись идёт прямыми `INSERT` владельца таблиц одной транзакцией; при любой
ошибке откатывается весь прогон. Все импортированные карточки получают
статус `legacy_imported`.

Импорт рассчитан на чистую тестовую базу `chitabrita_test`. Эффективная база
берётся из `url.dialect.create_connect_args(url)`; пустое имя базы и
не-PostgreSQL backend отклоняются. Query-параметры проходят только по
allowlist `{sslmode, connect_timeout, application_name}`; всё остальное,
включая `dbname`, `host`, `hostaddr`, `port`, `user`, `password`, `service`,
`servicefile`, `passfile` и варианты с пробелами/percent-encoding,
отклоняется. Другое имя базы требует явного `--allow-non-test=<dbname>`, и
значение обязано совпадать с эффективным именем. Признак `sellable` карточки
фиксируется при вставке: повторный прогон существующую legacy-карточку не
меняет.

Правила:

- неоднозначные строки не угадываются: дубликат CAT, одинаковое
  нормализованное имя у разных CAT, пустые обязательные поля и неизвестный
  `kind` попадают в отчёт `ambiguous` с номером строки и названием. Прогон с
  любой неоднозначной строкой каталога или цены останавливается до записи,
  пока не передан `--allow-ambiguous`;
- цена `999` сохраняется, но карточка получает `sellable=false`; значение
  `sellable` из снимка тоже учитывается;
- неактивная цена (`status` не `active`) не импортируется и попадает в отчёт;
- нечисловая цена, `NaN`, `Infinity`, отрицательная цена, неизвестный канал и
  дубликат цены на «CAT + точка + канал» отклоняются как неоднозначные;
- повторный прогон идемпотентен: существующие CAT пропускаются, та же цена
  не создаёт новую строку;
- новая цена для той же «CAT + точка + канал» закрывает прежнюю действующую
  (`valid_to`) и открывает новую; если новая цена начинается не позже прежней,
  новая строка начинается в момент закрытия прежней, без пересечения периода;
- столкновение с `core_managed` карточкой считается отдельно от обычного
  пропуска и цену такой карточки импорт не трогает.

Ручной прогон по утверждённому снимку (в CI не входит): 113 строк, 76
продаваемых, 37 с запретом продажи, из них 33 по цене 999. Команда и пути —
в `ops/README.md`, раздел «Импорт каталога первого среза». `--dry-run` только
читает файлы и печатает счётчики без записи в базу и без строки подключения.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import unquote

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url

DEFAULT_CHANNEL = "касса"
CHANNELS: tuple[str, ...] = ("касса", "яндекс_еда", "сайт")

# Импорт по умолчанию разрешён только в тестовую базу контура.
TEST_DATABASE_NAME = "chitabrita_test"

# Разрешённые query-параметры строки подключения. Всё остальное отклоняется:
# так закрыты `dbname`, `host`, `hostaddr`, `port`, `user`, `password`,
# `service`, `servicefile`, `passfile` и их варианты с пробелами/percent-encoding.
# `passfile` не входит намеренно: он указывает на файл с паролем.
QUERY_PARAM_ALLOWLIST: frozenset[str] = frozenset(
    {"sslmode", "connect_timeout", "application_name"}
)

# Разрешённые backend-имена SQLAlchemy: только PostgreSQL.
POSTGRES_BACKENDS: frozenset[str] = frozenset({"postgresql", "postgres"})

# Вид строки снимка -> тип карточки ERP. В Эвотор все товарные позиции
# публикуются как NORMAL, поэтому импорт не делит их на `produced`.
KIND_TO_TYPE: dict[str, str] = {
    "product": "resale",
    "ready_food": "resale",
    "pizza_slice": "resale",
    "beverage": "resale",
    "service": "service",
}

# Цена-заглушка запрета продажи в снимке.
PROHIBITED_PRICE = Decimal("999")

UNKNOWN_KIND = "unknown kind"
IMPORT_SOURCE_REASON = "legacy catalog snapshot import"

CATALOG_REQUIRED_COLUMNS: tuple[str, ...] = ("canonical_name", "group", "unit", "kind")
PRICE_REQUIRED_COLUMNS: tuple[str, ...] = ("catalog_code", "price", "sellable")


class AmbiguousImportError(RuntimeError):
    """Импорт остановлен: есть неоднозначные строки, запись не выполнялась."""


@dataclass(frozen=True, slots=True)
class CatalogRow:
    """Строка каталога снимка (без цены). `line` — номер строки CSV."""

    cat: str
    name: str
    group: str
    unit: str
    kind: str
    line: int = 0


@dataclass(frozen=True, slots=True)
class PriceRow:
    """Строка продажной цены; точка задаётся вызывающей стороной."""

    cat: str
    price: Decimal | None
    sellable: bool
    point_code: str
    point_name: str
    channel: str = DEFAULT_CHANNEL
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    source: str = "snapshot"
    name: str = ""
    status: str = "active"
    line: int = 0


@dataclass(frozen=True, slots=True)
class AmbiguousRow:
    """Строка, которую импорт не смог отнести однозначно."""

    cat: str
    name: str
    line: int
    reason: str


@dataclass(frozen=True, slots=True)
class ImportReport:
    """Итог импорта: счётчики карточек и цен и причины неоднозначности."""

    imported: int
    skipped: int
    ambiguous: int
    ambiguous_rows: tuple[AmbiguousRow, ...] = ()
    managed_collisions: int = 0
    points_created: int = 0
    prices_imported: int = 0
    prices_skipped: int = 0
    prices_skipped_managed: int = 0
    prices_closed: int = 0
    price_ambiguous: int = 0
    price_ambiguous_rows: tuple[AmbiguousRow, ...] = ()
    price_inactive: int = 0
    price_inactive_rows: tuple[AmbiguousRow, ...] = ()


@dataclass(frozen=True, slots=True)
class SnapshotSummary:
    """Сводка снимка без записи в базу (режим `--dry-run`)."""

    total_rows: int
    importable_rows: int
    ambiguous_rows: int
    sellable: int
    not_sellable: int
    prohibited_999: int
    price_ambiguous: int
    price_inactive: int
    ambiguous_details: tuple[AmbiguousRow, ...] = ()
    price_ambiguous_details: tuple[AmbiguousRow, ...] = ()
    price_inactive_details: tuple[AmbiguousRow, ...] = ()


def _normalize_cat(value: str) -> str:
    return value.strip()


def _normalize_name(value: str) -> str:
    return " ".join(value.split()).casefold()


def _group_code(name: str) -> str:
    """Стабильный ASCII-код группы из названия: имя остаётся в `name`."""
    digest = hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:16]
    return f"grp-{digest}"


def _parse_price(raw: str) -> Decimal | None:
    value = raw.strip().replace(",", ".")
    if not value:
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _parse_bool(raw: str) -> bool:
    return raw.strip().casefold() in {"1", "true", "yes", "да"}


def _is_active_price_status(status: str) -> bool:
    return status.strip().casefold() in {"", "active"}


def _parse_timestamp(raw: str, *, field: str, line: int) -> datetime | None:
    value = raw.strip()
    if not value:
        return None
    try:
        parsed_date = date.fromisoformat(value)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError(
                f"line {line}: {field} is not an ISO date: {value!r}"
            ) from error
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return datetime(
        parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC
    )


def _catalog_problem(row: CatalogRow) -> str | None:
    if not row.cat.strip():
        return "empty cat"
    if not row.name.strip():
        return "empty name"
    if not row.group.strip():
        return "empty group"
    if not row.unit.strip():
        return "empty unit"
    if row.kind.strip().casefold() not in KIND_TO_TYPE:
        return UNKNOWN_KIND
    return None


def _classify_catalog(
    rows: Iterable[CatalogRow],
) -> tuple[list[CatalogRow], tuple[AmbiguousRow, ...]]:
    """Отделить однозначные строки от неоднозначных без догадок."""
    row_list = list(rows)
    problems: dict[int, str] = {}
    cat_counts = Counter(
        _normalize_cat(row.cat) for row in row_list if row.cat.strip()
    )
    names_to_cats: dict[str, set[str]] = defaultdict(set)
    for row in row_list:
        if row.cat.strip() and row.name.strip():
            names_to_cats[_normalize_name(row.name)].add(_normalize_cat(row.cat))

    for index, row in enumerate(row_list):
        reason = _catalog_problem(row)
        if reason is None:
            cat = _normalize_cat(row.cat)
            if cat_counts[cat] > 1:
                reason = "duplicate cat"
            elif len(names_to_cats[_normalize_name(row.name)]) > 1:
                reason = "ambiguous name"
        if reason is not None:
            problems[index] = reason

    valid = [row for index, row in enumerate(row_list) if index not in problems]
    ambiguous = tuple(
        AmbiguousRow(
            _normalize_cat(row_list[index].cat) or "<empty>",
            row_list[index].name.strip(),
            row_list[index].line,
            problems[index],
        )
        for index in sorted(problems)
    )
    return valid, ambiguous


def _classify_prices(
    prices: Iterable[PriceRow],
    valid_cats: set[str],
) -> tuple[
    dict[str, list[PriceRow]], tuple[AmbiguousRow, ...], tuple[AmbiguousRow, ...]
]:
    """Сгруппировать цены по CAT; отдельно вернуть неоднозначные и неактивные."""
    grouped: dict[tuple[str, str, str], list[PriceRow]] = defaultdict(list)
    for price_row in prices:
        key = (
            _normalize_cat(price_row.cat),
            price_row.point_code.strip(),
            price_row.channel.strip(),
        )
        grouped[key].append(price_row)

    by_cat: dict[str, list[PriceRow]] = defaultdict(list)
    ambiguous: list[AmbiguousRow] = []
    inactive: list[AmbiguousRow] = []

    def record(rows: Iterable[PriceRow], reason: str) -> None:
        for row in rows:
            ambiguous.append(
                AmbiguousRow(
                    _normalize_cat(row.cat) or "<empty>",
                    row.name.strip(),
                    row.line,
                    reason,
                )
            )

    for (cat, _point_code, _channel), group in grouped.items():
        if cat not in valid_cats:
            record(group, "price without catalog row")
            continue
        if len(group) > 1:
            record(group, "duplicate price")
            continue
        price_row = group[0]
        if price_row.channel.strip() not in CHANNELS:
            record([price_row], "unknown channel")
            continue
        if not price_row.point_code.strip() or not price_row.point_name.strip():
            record([price_row], "price without point")
            continue
        if price_row.price is None or not price_row.price.is_finite():
            record([price_row], "invalid price")
            continue
        if price_row.price < 0:
            record([price_row], "invalid price")
            continue
        if not _is_active_price_status(price_row.status):
            inactive.append(
                AmbiguousRow(
                    cat,
                    price_row.name.strip(),
                    price_row.line,
                    f"inactive price status {price_row.status!r}",
                )
            )
            continue
        by_cat[cat].append(price_row)
    return by_cat, tuple(ambiguous), tuple(inactive)


def _derive_sellable(price_rows: Sequence[PriceRow]) -> bool:
    """Карточка продаётся, если есть разрешённая цена, отличная от 999."""
    return any(
        price_row.sellable
        and price_row.price is not None
        and price_row.price != PROHIBITED_PRICE
        for price_row in price_rows
    )


def _ensure_group(connection: Connection, name: str) -> int:
    row = connection.execute(
        text("SELECT id FROM core.item_groups WHERE parent_id IS NULL AND name = :name"),
        {"name": name},
    ).first()
    if row is not None:
        return int(row[0])
    inserted = connection.execute(
        text(
            "INSERT INTO core.item_groups (code, name) "
            "VALUES (:code, :name) RETURNING id"
        ),
        {"code": _group_code(name), "name": name},
    ).scalar_one()
    return int(inserted)


def _ensure_point(connection: Connection, code: str, name: str) -> tuple[int, bool]:
    """Вернуть идентификатор точки и признак, что она создана этим вызовом."""
    row = connection.execute(
        text("SELECT id FROM core.points WHERE code = :code"),
        {"code": code},
    ).first()
    if row is not None:
        return int(row[0]), False
    inserted = connection.execute(
        text("INSERT INTO core.points (code, name) VALUES (:code, :name) RETURNING id"),
        {"code": code, "name": name},
    ).scalar_one()
    return int(inserted), True


def _insert_price(
    connection: Connection,
    *,
    cat: str,
    point_id: int,
    channel: str,
    price: Decimal,
    valid_from: datetime,
    valid_to: datetime | None,
    source: str,
) -> None:
    connection.execute(
        text(
            "INSERT INTO pricing.sale_prices "
            "(cat, point_id, channel, value, valid_from, valid_to, source, reason) "
            "VALUES (:cat, :point_id, CAST(:channel AS pricing.price_channel), "
            ":value, :valid_from, :valid_to, :source, :reason)"
        ),
        {
            "cat": cat,
            "point_id": point_id,
            "channel": channel,
            "value": price,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "source": source,
            "reason": IMPORT_SOURCE_REASON,
        },
    )


def _apply_price(
    connection: Connection,
    *,
    cat: str,
    point_id: int,
    price_row: PriceRow,
) -> str:
    """Применить одну цену: `inserted`, `skipped` или `closed`."""
    channel = price_row.channel.strip()
    price = price_row.price
    if price is None:  # отсеяно классификацией; защита от прямого вызова
        raise ValueError(f"{cat}: price is required")
    valid_from = price_row.valid_from or datetime.now(UTC)

    if price_row.valid_to is not None:
        duplicate = connection.execute(
            text(
                "SELECT id FROM pricing.sale_prices "
                "WHERE cat = :cat AND point_id = :point_id "
                "AND channel = CAST(:channel AS pricing.price_channel) "
                "AND value = :value AND valid_from = :valid_from "
                "AND valid_to = :valid_to"
            ),
            {
                "cat": cat,
                "point_id": point_id,
                "channel": channel,
                "value": price,
                "valid_from": valid_from,
                "valid_to": price_row.valid_to,
            },
        ).first()
        if duplicate is not None:
            return "skipped"
        _insert_price(
            connection,
            cat=cat,
            point_id=point_id,
            channel=channel,
            price=price,
            valid_from=valid_from,
            valid_to=price_row.valid_to,
            source=price_row.source,
        )
        return "inserted"

    existing = connection.execute(
        text(
            "SELECT id, value, valid_from FROM pricing.sale_prices "
            "WHERE cat = :cat AND point_id = :point_id "
            "AND channel = CAST(:channel AS pricing.price_channel) "
            "AND valid_to IS NULL"
        ),
        {"cat": cat, "point_id": point_id, "channel": channel},
    ).first()
    if existing is None:
        _insert_price(
            connection,
            cat=cat,
            point_id=point_id,
            channel=channel,
            price=price,
            valid_from=valid_from,
            valid_to=None,
            source=price_row.source,
        )
        return "inserted"

    existing_id, existing_value, existing_from = existing
    if existing_value == price:
        return "skipped"

    # Новая строка начинается не раньше момента закрытия прежней: при
    # совпадении `valid_from` сдвиг на 1 микросекунду не оставляет пересечения.
    if valid_from > existing_from:
        new_from = valid_from
    else:
        new_from = existing_from + timedelta(microseconds=1)
    connection.execute(
        text("UPDATE pricing.sale_prices SET valid_to = :close_at WHERE id = :id"),
        {"close_at": new_from, "id": existing_id},
    )
    _insert_price(
        connection,
        cat=cat,
        point_id=point_id,
        channel=channel,
        price=price,
        valid_from=new_from,
        valid_to=None,
        source=price_row.source,
    )
    return "closed"


def _load_catalog(catalog_path: Path) -> list[CatalogRow]:
    with catalog_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        fieldnames = reader.fieldnames or []
        missing = [name for name in CATALOG_REQUIRED_COLUMNS if name not in fieldnames]
        if not ("code" in fieldnames or "item_id" in fieldnames):
            missing.append("code|item_id")
        if missing:
            raise ValueError(
                f"{catalog_path}: missing columns: " + ", ".join(missing)
            )
        return [
            CatalogRow(
                cat=(record.get("code") or record.get("item_id") or "").strip(),
                name=(record.get("canonical_name") or "").strip(),
                group=(record.get("group") or "").strip(),
                unit=(record.get("unit") or "").strip(),
                kind=(record.get("kind") or "").strip(),
                line=line,
            )
            for line, record in enumerate(reader, start=2)
        ]


def _load_prices(prices_path: Path, *, point_code: str, point_name: str) -> list[PriceRow]:
    with prices_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        fieldnames = reader.fieldnames or []
        missing = [name for name in PRICE_REQUIRED_COLUMNS if name not in fieldnames]
        if missing:
            raise ValueError(f"{prices_path}: missing columns: " + ", ".join(missing))
        rows: list[PriceRow] = []
        for line, record in enumerate(reader, start=2):
            rows.append(
                PriceRow(
                    cat=(record.get("catalog_code") or "").strip(),
                    price=_parse_price(record.get("price") or ""),
                    sellable=_parse_bool(record.get("sellable") or ""),
                    point_code=point_code,
                    point_name=point_name,
                    channel=(record.get("channel") or DEFAULT_CHANNEL).strip()
                    or DEFAULT_CHANNEL,
                    valid_from=_parse_timestamp(
                        record.get("valid_from") or "", field="valid_from", line=line
                    ),
                    valid_to=_parse_timestamp(
                        record.get("valid_to") or "", field="valid_to", line=line
                    ),
                    source=(record.get("source") or "snapshot").strip() or "snapshot",
                    name=(record.get("canonical_name") or "").strip(),
                    status=(record.get("status") or "active").strip() or "active",
                    line=line,
                )
            )
        return rows


def load_snapshot(
    catalog_path: Path,
    prices_path: Path,
    *,
    point_code: str,
    point_name: str,
) -> tuple[list[CatalogRow], list[PriceRow]]:
    """Прочитать оба CSV снимка. Источники только читаются."""
    return (
        _load_catalog(catalog_path),
        _load_prices(prices_path, point_code=point_code, point_name=point_name),
    )


def summarize(rows: Iterable[CatalogRow], prices: Iterable[PriceRow]) -> SnapshotSummary:
    """Посчитать счётчики снимка без записи в базу."""
    row_list = list(rows)
    valid_rows, catalog_ambiguous = _classify_catalog(row_list)
    valid_cats = {_normalize_cat(row.cat) for row in valid_rows}
    by_cat, price_ambiguous, price_inactive = _classify_prices(prices, valid_cats)

    sellable = 0
    prohibited = 0
    for row in valid_rows:
        cat_prices = by_cat.get(_normalize_cat(row.cat), [])
        if _derive_sellable(cat_prices):
            sellable += 1
        prohibited += sum(
            1 for price_row in cat_prices if price_row.price == PROHIBITED_PRICE
        )
    return SnapshotSummary(
        total_rows=len(row_list),
        importable_rows=len(valid_rows),
        ambiguous_rows=len(catalog_ambiguous),
        sellable=sellable,
        not_sellable=len(valid_rows) - sellable,
        prohibited_999=prohibited,
        price_ambiguous=len(price_ambiguous),
        price_inactive=len(price_inactive),
        ambiguous_details=catalog_ambiguous,
        price_ambiguous_details=price_ambiguous,
        price_inactive_details=price_inactive,
    )


def import_catalog(
    engine: Engine,
    rows: Iterable[CatalogRow],
    prices: Iterable[PriceRow],
    *,
    allow_ambiguous: bool = False,
) -> ImportReport:
    """Импортировать снимок одной транзакцией и вернуть отчёт.

    При неоднозначных строках и `allow_ambiguous=False` запись не начинается:
    поднимается `AmbiguousImportError`. С `allow_ambiguous=True` однозначные
    строки импортируются, а неоднозначные остаются только в отчёте.
    """
    valid_rows, catalog_ambiguous = _classify_catalog(rows)
    valid_cats = {_normalize_cat(row.cat) for row in valid_rows}
    prices_by_cat, price_ambiguous, price_inactive = _classify_prices(prices, valid_cats)

    if not allow_ambiguous and (catalog_ambiguous or price_ambiguous):
        raise AmbiguousImportError(
            "ambiguous input: "
            f"catalog rows={len(catalog_ambiguous)}, "
            f"price rows={len(price_ambiguous)}; "
            "pass allow_ambiguous=True to import unambiguous rows only"
        )

    imported = 0
    skipped = 0
    managed_collisions = 0
    points_created = 0
    prices_imported = 0
    prices_skipped = 0
    prices_skipped_managed = 0
    prices_closed = 0

    with engine.begin() as connection:
        existing = {
            row[0]: row[1]
            for row in connection.execute(
                text("SELECT cat, status FROM core.catalog_items")
            )
        }
        group_ids: dict[str, int] = {}
        point_ids: dict[tuple[str, str], int] = {}

        for row in valid_rows:
            cat = _normalize_cat(row.cat)
            status = existing.get(cat)
            if status is not None:
                if status == "core_managed":
                    managed_collisions += 1
                else:
                    skipped += 1
                continue
            group_name = row.group.strip()
            group_id = group_ids.get(group_name)
            if group_id is None:
                group_id = _ensure_group(connection, group_name)
                group_ids[group_name] = group_id
            connection.execute(
                text(
                    "INSERT INTO core.catalog_items "
                    "(cat, name, type, group_id, unit, status, draft, sellable, stock_mode) "
                    "VALUES (:cat, :name, :type, :group_id, :unit, "
                    "'legacy_imported', false, :sellable, 'non_stock')"
                ),
                {
                    "cat": cat,
                    "name": row.name.strip(),
                    "type": KIND_TO_TYPE[row.kind.strip().casefold()],
                    "group_id": group_id,
                    "unit": row.unit.strip(),
                    "sellable": _derive_sellable(prices_by_cat.get(cat, [])),
                },
            )
            imported += 1

        for cat, cat_prices in prices_by_cat.items():
            status = existing.get(cat)
            if status is not None and status != "legacy_imported":
                # Чужая управляемая карточка: импорт её цену не трогает.
                prices_skipped_managed += len(cat_prices)
                continue
            for price_row in cat_prices:
                point_key = (price_row.point_code.strip(), price_row.point_name.strip())
                point_id = point_ids.get(point_key)
                if point_id is None:
                    point_id, created = _ensure_point(
                        connection, point_key[0], point_key[1]
                    )
                    point_ids[point_key] = point_id
                    if created:
                        points_created += 1
                outcome = _apply_price(
                    connection, cat=cat, point_id=point_id, price_row=price_row
                )
                if outcome == "inserted":
                    prices_imported += 1
                elif outcome == "skipped":
                    prices_skipped += 1
                else:
                    prices_closed += 1
                    prices_imported += 1

    return ImportReport(
        imported=imported,
        skipped=skipped,
        ambiguous=len(catalog_ambiguous),
        ambiguous_rows=catalog_ambiguous,
        managed_collisions=managed_collisions,
        points_created=points_created,
        prices_imported=prices_imported,
        prices_skipped=prices_skipped,
        prices_skipped_managed=prices_skipped_managed,
        prices_closed=prices_closed,
        price_ambiguous=len(price_ambiguous),
        price_ambiguous_rows=price_ambiguous,
        price_inactive=len(price_inactive),
        price_inactive_rows=price_inactive,
    )


def import_from_files(
    engine: Engine,
    catalog_path: Path,
    prices_path: Path,
    *,
    point_code: str,
    point_name: str,
    allow_ambiguous: bool = False,
) -> ImportReport:
    """Прочитать CSV снимка и импортировать их; файлы не изменяются."""
    rows, prices = load_snapshot(
        catalog_path, prices_path, point_code=point_code, point_name=point_name
    )
    return import_catalog(engine, rows, prices, allow_ambiguous=allow_ambiguous)


def _resolve_database_url(explicit: str | None) -> str:
    """Строка подключения: аргумент или `MIGRATION_DATABASE_URL` из окружения."""
    if explicit and explicit.strip():
        value = explicit.strip()
    else:
        # Ленивый импорт: `--dry-run` не требует пакета настроек и базы.
        from chitabrita_erp.config import load_migration_settings

        try:
            value = load_migration_settings().migration_database_url.strip()
        except Exception as error:  # noqa: BLE001 - pydantic ValidationError
            raise ValueError(
                "database URL is required: pass --database-url or set "
                "MIGRATION_DATABASE_URL"
            ) from error
    if not value:
        raise ValueError(
            "database URL is required: pass --database-url or set "
            "MIGRATION_DATABASE_URL"
        )
    return value


def _effective_dbname(database_url: str) -> str:
    """Имя базы, с которым драйвер реально соединится; URL не печатается.

    Разрешены только PostgreSQL и узкий allowlist query-параметров. Ключи
    нормализуются: percent-decoding, `strip()` и `lower()`, поэтому
    `%20dbname`, `dbname%20`, `%09dbname` и подобные варианты не проходят.
    Пустое или отсутствующее имя базы — отказ, а не сравнение `None == None`.
    """
    try:
        url = make_url(database_url)
    except Exception as error:  # noqa: BLE001 - malformed URL is not echoed
        raise ValueError("refusing to import: database URL is not valid") from error

    if url.get_backend_name() not in POSTGRES_BACKENDS:
        raise ValueError(
            "refusing to import: only PostgreSQL connection targets are supported"
        )

    rejected: set[str] = set()
    for key in url.query:
        normalized = unquote(key).strip().lower()
        if normalized not in QUERY_PARAM_ALLOWLIST:
            rejected.add(normalized)
    if rejected:
        rendered = ", ".join(sorted(value or "<empty>" for value in rejected))
        raise ValueError(
            "refusing to import: URL query contains non-allowlisted options "
            f"({rendered})"
        )

    try:
        dialect = url.get_dialect()()
        _args, kwargs = dialect.create_connect_args(url)
    except Exception as error:  # noqa: BLE001 - driver errors are not echoed
        raise ValueError(
            "refusing to import: database URL driver is not supported"
        ) from error
    dbname = kwargs.get("dbname")
    if dbname is None or not str(dbname).strip():
        raise ValueError(
            "refusing to import: connection target has no database name"
        )
    return str(dbname).strip()


def _enforce_test_target(
    database_url: str, *, allow_non_test: str | None
) -> None:
    """Не писать в чужую базу без явного совпадающего `--allow-non-test`."""
    effective = _effective_dbname(database_url)
    if allow_non_test is not None and allow_non_test != effective:
        raise ValueError(
            "refusing to import: --allow-non-test does not match the effective "
            f"database {effective!r}"
        )
    if effective == TEST_DATABASE_NAME or allow_non_test == effective:
        return
    raise ValueError(
        f"refusing to import into database {effective!r}: "
        f"only {TEST_DATABASE_NAME!r} is allowed; "
        f"pass --allow-non-test={effective}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Импорт локального снимка каталога первого среза ERP.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help=(
            "Явное переопределение строки подключения. URL в командной строке "
            "виден в списке процессов вместе с паролем — используйте только "
            "при необходимости. По умолчанию скрипт читает "
            "MIGRATION_DATABASE_URL из окружения."
        ),
    )
    parser.add_argument("--catalog", type=Path, required=True, help="CSV каталога.")
    parser.add_argument(
        "--prices", type=Path, required=True, help="CSV продажных цен."
    )
    parser.add_argument(
        "--point-code", required=True, help="Код точки, к которой относятся цены."
    )
    parser.add_argument(
        "--point-name", required=True, help="Название точки для справочника."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Только прочитать файлы и напечатать счётчики и детали "
            "неоднозначных строк, без записи."
        ),
    )
    parser.add_argument(
        "--allow-ambiguous",
        action="store_true",
        help="Импортировать однозначные строки, не останавливаясь на спорных.",
    )
    parser.add_argument(
        "--allow-non-test",
        default=None,
        metavar="DBNAME",
        help=(
            "Разрешить запись в базу с указанным именем; значение обязано "
            "совпадать с реальной базой. Без флага разрешена только "
            f"{TEST_DATABASE_NAME}."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rows, prices = load_snapshot(
            args.catalog,
            args.prices,
            point_code=args.point_code,
            point_name=args.point_name,
        )
    except (OSError, ValueError) as error:
        print(f"import failed: {error}", file=sys.stderr)
        return 1

    summary = summarize(rows, prices)
    if args.dry_run:
        print(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
        return 0

    if not args.allow_ambiguous and (summary.ambiguous_rows or summary.price_ambiguous):
        print(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
        print(
            "import refused: ambiguous catalog or price rows; "
            "pass --allow-ambiguous to import unambiguous rows only",
            file=sys.stderr,
        )
        return 2

    try:
        database_url = _resolve_database_url(args.database_url)
        _enforce_test_target(database_url, allow_non_test=args.allow_non_test)
    except ValueError as error:
        print(f"import failed: {error}", file=sys.stderr)
        return 1

    engine = create_engine(database_url, pool_pre_ping=True)
    try:
        report = import_catalog(
            engine, rows, prices, allow_ambiguous=args.allow_ambiguous
        )
    except AmbiguousImportError as error:
        print(f"import refused: {error}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
