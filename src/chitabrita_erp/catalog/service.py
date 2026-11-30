"""Создание и изменение карточек каталога через один оркестратор.

Приложение работает ролью `app_api` и не пишет в таблицы напрямую: карточка,
цена, аудит и очередь исходящих операций меняются одной транзакцией внутри
`core.save_catalog_change`. Сервис только проверяет вход, подставляет точку
по умолчанию, собирает составной вход и переводит коды ошибок PostgreSQL в
понятные исключения приложения.

Правила первого среза:

- новая карточка всегда `core_managed`; изменение `legacy_imported` отклоняет
  сама функция и сервис возвращает `ItemReadOnly`;
- без закупочной цены или группы карточка сохраняется черновиком и в очередь
  исходящих операций не попадает;
- изменение выполняется только при совпадении `expected_version`; иначе
  `EditConflict` и никаких записей;
- повторная отправка той же формы даёт тот же CAT: код выводится из ключа
  формы, а повторная вставка существующего CAT не считается ошибкой.

Все значения передаются в SQL связанными параметрами; текст запросов состоит
только из констант модуля.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from chitabrita_erp.catalog.views import first_active_point

# Канал цены и режим учёта по умолчанию для новой карточки.
DEFAULT_CHANNEL = "касса"
DEFAULT_STOCK_MODE = "non_stock"
PRICE_SOURCE = "core_card"
OUTBOX_STORE_ID = "local"

# Допустимые типы карточки первого среза.
ALLOWED_TYPES: frozenset[str] = frozenset({"resale", "produced", "service"})

# Код CAT: префикс и число случайных байт для карточки без ключа формы.
CAT_PREFIX = "CAT-"
CAT_RANDOM_BYTES = 6
CAT_MAX_ATTEMPTS = 5
CAT_FORM_KEY_CONTEXT = b"chitabrita-cat-v1"

# Одноразовый ключ формы: nonce, а не содержимое карточки.
NONCE_BYTES = 18

# Коды ошибок PostgreSQL, которые сервис переводит в исключения приложения.
SQLSTATE_UNIQUE_VIOLATION = "23505"
SQLSTATE_FOREIGN_KEY = "23503"
SQLSTATE_EDIT_CONFLICT = "40001"
SQLSTATE_READ_ONLY = "42501"
SQLSTATE_NOT_FOUND = "P0002"

# Один вызов оркестратора; составной тип заполняется из JSON связанным параметром.
ORCHESTRATOR_SQL = text(
    """
    SELECT item_version, price_id, audit_id, outbox_id
      FROM core.save_catalog_change(
          jsonb_populate_record(
              NULL::core.catalog_change_input,
              CAST(:payload AS jsonb)
          ),
          :user_id
      )
    """
)


class EditConflict(Exception):
    """Карточку изменил другой пользователь: версия не совпала."""

    def __init__(self, cat: str) -> None:
        super().__init__(f"catalog item {cat} was changed by another user")
        self.cat = cat


class ItemReadOnly(Exception):
    """Импортированная карточка только для чтения."""

    def __init__(self, cat: str) -> None:
        super().__init__(f"catalog item {cat} is legacy_imported and read-only")
        self.cat = cat


class ItemNotFound(Exception):
    """Карточка с указанным CAT не найдена."""

    def __init__(self, cat: str) -> None:
        super().__init__(f"catalog item {cat} not found")
        self.cat = cat


class ConfigurationError(Exception):
    """База отклонила запись из-за роли подключения, а не данных.

    Код `42501` приходит и от запрета `legacy_imported`, и от проверки
    `session_user = 'app_api'`. Второй случай — ошибка настройки контура:
    приложение подключено не той ролью.
    """


@dataclass(frozen=True)
class CatalogDraft:
    """Поля карточки, которые задаёт человек в форме.

    `stock_mode` сюда не входит: срез не ведёт остатки и использует
    `non_stock`. Закупочная цена `None` и группа `None` означают черновик.
    """

    name: str
    group_id: int | None
    unit: str
    price: Decimal
    cost_price: Decimal | None
    sellable: bool
    type: str
    tax: str | None = None
    measure_name: str | None = None


def catalog_code_for_form_key(form_key: str) -> str:
    """Детерминированный CAT из ключа формы.

    Один и тот же ключ всегда даёт один CAT: повторная отправка формы не
    создаёт вторую карточку. Ключ формы генерируется на `GET /catalog/new`.
    """
    digest = hashlib.sha256(CAT_FORM_KEY_CONTEXT + form_key.encode("utf-8")).hexdigest()
    return CAT_PREFIX + digest[:12].upper()


def _random_cat() -> str:
    """Случайный CAT для прямого вызова сервиса без ключа формы."""
    return CAT_PREFIX + secrets.token_hex(CAT_RANDOM_BYTES).upper()


def is_draft(payload: CatalogDraft) -> bool:
    """Черновик, если не хватает закупочной цены или группы."""
    return payload.cost_price is None or payload.group_id is None


def _nonce(form_key: str | None) -> str:
    """Одноразовый nonce формы; без ключа — новый случайный."""
    return (form_key or "").strip() or secrets.token_urlsafe(NONCE_BYTES)


def _idempotency_key(cat: str, nonce: str) -> str:
    """Ключ идемпотентности из nonce формы, не из версии и не из содержимого."""
    return f"card:{cat}:{nonce}"


def _validate(payload: CatalogDraft) -> CatalogDraft:
    """Проверить и нормализовать поля карточки.

    Проверки повторяют ограничения функции базы, чтобы форма показывала
    понятное сообщение, а не текст ошибки PostgreSQL.
    """
    name = payload.name.strip()
    if not name:
        raise ValueError("Название не может быть пустым.")
    if len(name) > 255:
        raise ValueError("Название длиннее 255 символов.")

    unit = payload.unit.strip()
    if not unit:
        raise ValueError("Единица измерения не может быть пустой.")
    if len(unit) > 32:
        raise ValueError("Единица измерения длиннее 32 символов.")

    if payload.type not in ALLOWED_TYPES:
        raise ValueError("Тип карточки должен быть resale, produced или service.")

    price = payload.price
    if price is None or not price.is_finite() or price < 0:
        raise ValueError("Продажная цена должна быть неотрицательным числом.")

    cost_price = payload.cost_price
    if cost_price is not None:
        if not cost_price.is_finite() or cost_price < 0:
            raise ValueError("Закупочная цена должна быть неотрицательным числом.")

    if payload.group_id is not None and payload.group_id <= 0:
        raise ValueError("Группа указана неверно.")

    tax = payload.tax.strip() if payload.tax is not None else None
    if tax is not None and len(tax) > 64:
        raise ValueError("Налог длиннее 64 символов.")
    measure_name = (
        payload.measure_name.strip() if payload.measure_name is not None else None
    )
    if measure_name is not None and len(measure_name) > 64:
        raise ValueError("Единица в чеке длиннее 64 символов.")
    return replace(
        payload,
        name=name,
        unit=unit,
        tax=tax or None,
        measure_name=measure_name or None,
    )


def _change_input(
    *,
    cat: str,
    values: CatalogDraft,
    expected_version: int | None,
    idempotency_key: str,
) -> dict[str, Any]:
    """Собрать вход оркестратора `card_and_price`.

    Точку продаж добавляет `_run` после выбора точки по умолчанию. Черновик
    намеренно не получает полей очереди: оркестратор не создаёт запись
    исходящих операций, когда `draft = true`.
    """
    draft = is_draft(values)
    payload: dict[str, Any] = {
        "operation_mode": "card_and_price",
        "cat": cat,
        "name": values.name,
        "type": values.type,
        "group_id": values.group_id,
        "unit": values.unit,
        "draft": draft,
        "sellable": values.sellable,
        "stock_mode": DEFAULT_STOCK_MODE,
        "cost_price": (format(values.cost_price, "f") if values.cost_price is not None else None),
        "tax": values.tax,
        "measure_name": values.measure_name,
        "expected_version": expected_version,
        "channel": DEFAULT_CHANNEL,
        "price": format(values.price, "f"),
        "price_source": PRICE_SOURCE,
        "price_reason": None,
        "audit_reason": "card create" if expected_version is None else "card update",
        # Ключ нужен и черновику: журнал действий дедуплицирует повтор формы,
        # хотя запись очереди для черновика не создаётся.
        "idempotency_key": idempotency_key,
    }
    if not draft:
        payload.update(
            {
                "outbox_change_type": "create_or_replace",
                "outbox_store_id": OUTBOX_STORE_ID,
                # Снимок для «создания» собирает оркестратор из сохранённых
                # полей карточки и цены; здесь передаётся только действие.
                "outbox_payload": {"action": "create_or_replace", "cat": cat},
            }
        )
    return payload


def _sqlstate(error: DBAPIError) -> str | None:
    """Код SQLSTATE из ошибки драйвера (psycopg: `sqlstate`, иначе `pgcode`)."""
    orig = error.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def _error_message(error: DBAPIError) -> str:
    """Текст ошибки драйвера для различения бизнес-отказа и настройки."""
    orig = error.orig
    diag = getattr(orig, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    return str(primary) if primary else str(orig)


def _group_exists(connection: Connection, group_id: int) -> bool:
    """Есть ли группа в справочнике; чтение через представление `app_api`."""
    row = connection.execute(
        text("SELECT 1 FROM core.group_list WHERE id = :group_id"),
        {"group_id": group_id},
    ).first()
    return row is not None


def _cat_created_by(api_engine: Engine, cat: str) -> int | None:
    """Автор создания CAT по журналу аудита; `None`, если записи нет."""
    with api_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT user_id FROM audit.change_history "
                "WHERE entity_key = :cat AND action = 'create' "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"cat": cat},
        ).mappings().first()
    if row is None:
        return None
    return int(row["user_id"])


def _run(api_engine: Engine, payload: dict[str, Any], user_id: int) -> None:
    """Вызвать оркестратор в одной транзакции."""
    with api_engine.begin() as connection:
        point = first_active_point(connection)
        if point is None:
            raise LookupError("нет активной точки продаж для цены карточки")
        group_id = payload.get("group_id")
        if group_id is not None and not _group_exists(connection, int(group_id)):
            raise ValueError("Группа не найдена.")
        # Составной вход собирается после выбора точки: её id входит в payload.
        complete = dict(payload)
        complete["point_id"] = point.id
        connection.execute(
            ORCHESTRATOR_SQL,
            {
                "payload": json.dumps(complete, ensure_ascii=False),
                "user_id": user_id,
            },
        ).one()


def create_catalog_item(
    api_engine: Engine,
    payload: CatalogDraft,
    user_id: int,
    *,
    form_key: str | None = None,
) -> str:
    """Создать карточку и цену одной транзакцией; вернуть CAT.

    `form_key` делает повторную отправку формы идемпотентной: CAT выводится
    из ключа, а повторная вставка уже существующего CAT не считается ошибкой.
    Без ключа формы CAT случайный; при редком совпадении выполняется попытка
    с новым кодом.
    """
    if user_id <= 0:
        raise ValueError("user_id должен быть положительным.")
    values = _validate(payload)
    cat = catalog_code_for_form_key(form_key) if form_key else _random_cat()
    attempts = 1 if form_key else CAT_MAX_ATTEMPTS
    nonce = _nonce(form_key)

    for attempt in range(attempts):
        change = _change_input(
            cat=cat,
            values=values,
            expected_version=None,
            idempotency_key=_idempotency_key(cat, nonce),
        )
        try:
            _run(api_engine, change, user_id)
            return cat
        except DBAPIError as error:
            code = _sqlstate(error)
            if code == SQLSTATE_READ_ONLY:
                raise ConfigurationError(
                    "база отклонила создание: неверная роль подключения"
                ) from error
            if code == SQLSTATE_FOREIGN_KEY:
                raise ValueError("Группа не найдена.") from error
            if code != SQLSTATE_UNIQUE_VIOLATION:
                raise
            if form_key:
                # Повторная отправка той же формы тем же пользователем.
                if _cat_created_by(api_engine, cat) == user_id:
                    return cat
                raise ValueError("Код карточки уже занят.") from error
            if attempt + 1 >= attempts:
                raise RuntimeError("не удалось подобрать свободный код CAT") from error
            cat = _random_cat()
    raise RuntimeError("не удалось подобрать свободный код CAT")


def update_catalog_item(
    api_engine: Engine,
    cat: str,
    payload: CatalogDraft,
    expected_version: int,
    user_id: int,
    *,
    form_key: str | None = None,
) -> None:
    """Изменить карточку и добавить новую цену при совпадении версии.

    `EditConflict` означает, что карточку уже изменили: запись не выполнена.
    `form_key` — одноразовый nonce формы: повторная отправка той же формы
    передаёт тот же ключ и не создаёт вторую операцию.
    """
    cat = (cat or "").strip()
    if not cat:
        raise ValueError("CAT не может быть пустым.")
    if expected_version <= 0:
        raise ValueError("Версия карточки должна быть положительным числом.")
    if user_id <= 0:
        raise ValueError("user_id должен быть положительным.")

    values = _validate(payload)
    change = _change_input(
        cat=cat,
        values=values,
        expected_version=expected_version,
        idempotency_key=_idempotency_key(cat, _nonce(form_key)),
    )
    try:
        _run(api_engine, change, user_id)
    except DBAPIError as error:
        code = _sqlstate(error)
        if code == SQLSTATE_EDIT_CONFLICT:
            raise EditConflict(cat) from error
        if code == SQLSTATE_READ_ONLY:
            if "legacy_imported" in _error_message(error):
                raise ItemReadOnly(cat) from error
            raise ConfigurationError(
                "база отклонила изменение: неверная роль подключения"
            ) from error
        if code == SQLSTATE_NOT_FOUND:
            raise ItemNotFound(cat) from error
        if code == SQLSTATE_FOREIGN_KEY:
            raise ValueError("Группа не найдена.") from error
        raise


__all__ = [
    "ALLOWED_TYPES",
    "CatalogDraft",
    "ConfigurationError",
    "DEFAULT_CHANNEL",
    "EditConflict",
    "ItemNotFound",
    "ItemReadOnly",
    "catalog_code_for_form_key",
    "create_catalog_item",
    "is_draft",
    "update_catalog_item",
]
