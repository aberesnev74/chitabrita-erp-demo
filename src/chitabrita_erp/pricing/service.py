"""Продажные цены первого среза: новая цена через оркестратор.

Приложение работает ролью `app_api` и не пишет в `pricing.sale_prices`
напрямую: цена, аудит и запись в очередь исходящих операций создаются одной
транзакцией внутри `core.save_catalog_change` в режиме `price_only`. Сервис
проверяет вход и переводит коды ошибок PostgreSQL в понятные исключения.

Правила:

- действующая цена одна на «CAT + точка + канал»: функция
  `pricing.append_sale_price` закрывает прежнюю строку, история сохраняется;
- отрицательная и нечисловая цена отклоняется до обращения к базе;
- нулевая цена допускается, но помечается как необычная: база вычисляет флаг
  `is_unusual` из значения, а сервис передаёт основание; продажа при этом не
  запрещается, поле `sellable` режим «только цена» не меняет;
- цена карточки-черновика пишется с `draft = true`, поэтому очередь
  исходящих операций не пополняется;
- цена `legacy_imported` карточки отклоняется с `ItemReadOnly`.

Все значения передаются в SQL связанными параметрами; текст запросов состоит
только из констант модуля.
"""

from __future__ import annotations

import json
import secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

from chitabrita_erp.catalog.service import (
    ORCHESTRATOR_SQL,
    SQLSTATE_FOREIGN_KEY,
    SQLSTATE_NOT_FOUND,
    SQLSTATE_READ_ONLY,
    ConfigurationError,
    ItemNotFound,
    ItemReadOnly,
)

# Канал по умолчанию и допустимые каналы первого среза.
DEFAULT_CHANNEL = "касса"
ALLOWED_CHANNELS: frozenset[str] = frozenset({"касса", "яндекс_еда", "сайт"})

# Источник цены, точка очереди и основания записи.
PRICE_SOURCE = "core_price"
OUTBOX_STORE_ID = "local"
PRICE_AUDIT_REASON = "price update"
ZERO_PRICE_REASON = "нулевая цена (необычная)"
ZERO_PRICE_AUDIT_REASON = "price update (zero price)"

CAT_MAX_LENGTH = 64

# Деньги хранятся с точностью до копейки: `NUMERIC(18, 2)`.
KOPECK = Decimal("0.01")
ZERO_MONEY = Decimal("0.00")

# Черновик читается разрешённым путём — через представление `core.catalog_edit`.
# Черновик не отправляется в Эвотор, поэтому оркестратор не создаёт outbox.
CARD_DRAFT_SQL = text("SELECT draft FROM core.catalog_edit WHERE cat = :cat")

# Одноразовый ключ формы: nonce, а не значение цены. Новое действие получает
# новый ключ даже при совпадающем содержимом; повтор той же формы передаёт
# прежний `form_key`.
NONCE_BYTES = 18


def _idempotency_key(cat: str, form_key: str | None) -> str:
    """Ключ идемпотентности из nonce формы, не из значения цены."""
    nonce = (form_key or "").strip() or secrets.token_urlsafe(NONCE_BYTES)
    return f"price:{cat}:{nonce}"


def is_unusual_price(value: Decimal) -> bool:
    """Нулевая цена допустима, но помечается как необычная."""
    return value == 0


def _validate(
    cat: str,
    point_id: int,
    channel: str,
    value: Decimal,
    user_id: int,
) -> tuple[str, str, Decimal]:
    """Проверить вход до обращения к базе.

    Проверки повторяют ограничения функции базы, чтобы форма показывала
    понятное сообщение, а не текст ошибки PostgreSQL.
    """
    normalized_cat = (cat or "").strip()
    if not normalized_cat:
        raise ValueError("CAT не может быть пустым.")
    if len(normalized_cat) > CAT_MAX_LENGTH:
        raise ValueError("CAT длиннее 64 символов.")
    if point_id is None or point_id <= 0:
        raise ValueError("Точка продаж указана неверно.")
    if channel not in ALLOWED_CHANNELS:
        raise ValueError("Неизвестный канал цены.")
    if value is None or not value.is_finite():
        raise ValueError("Цена должна быть конечным числом.")
    # Квантование до копеек — до проверки знака и до передачи в базу: одно и
    # то же значение уходит в цену, аудит и ключ идемпотентности.
    value = value.quantize(KOPECK, rounding=ROUND_HALF_UP)
    if value == 0:
        # Убрать возможный «-0.00» после округления малого отрицательного.
        value = ZERO_MONEY
    if value < 0:
        raise ValueError("Цена не может быть отрицательной.")
    if user_id <= 0:
        raise ValueError("user_id должен быть положительным.")
    return normalized_cat, channel, value


def _change_input(
    *,
    cat: str,
    point_id: int,
    channel: str,
    value: Decimal,
    unusual: bool,
    draft: bool,
    form_key: str | None,
) -> dict[str, Any]:
    """Собрать вход оркестратора для режима `price_only`.

    Черновик получает `draft = true` и не получает полей очереди: оркестратор
    пишет цену и аудит, но не создаёт исходящую операцию.
    """
    formatted = format(value, "f")
    payload: dict[str, Any] = {
        "operation_mode": "price_only",
        "cat": cat,
        "point_id": point_id,
        "channel": channel,
        "draft": draft,
        "price": formatted,
        "price_source": PRICE_SOURCE,
        "price_reason": ZERO_PRICE_REASON if unusual else None,
        "audit_reason": ZERO_PRICE_AUDIT_REASON if unusual else PRICE_AUDIT_REASON,
        # Ключ нужен и черновику: журнал действий дедуплицирует повтор формы,
        # хотя запись очереди для черновика не создаётся.
        "idempotency_key": _idempotency_key(cat, form_key),
    }
    if not draft:
        payload.update(
            {
                "outbox_change_type": "patch_price",
                "outbox_store_id": OUTBOX_STORE_ID,
                "outbox_payload": {
                    "action": "patch_price",
                    "cat": cat,
                    "point_id": point_id,
                    "channel": channel,
                    "price": formatted,
                },
            }
        )
    return payload


def _card_draft(connection: Connection, cat: str) -> bool:
    """Черновик карточки из представления `core.catalog_edit`.

    Нет карточки — `False`: ошибку «не найдено» поднимет оркестратор, и её
    код ошибки переведётся в `ItemNotFound` как раньше.
    """
    row = connection.execute(CARD_DRAFT_SQL, {"cat": cat}).first()
    return bool(row[0]) if row is not None else False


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


def append_price(
    api_engine: Engine,
    cat: str,
    point_id: int,
    channel: str,
    value: Decimal,
    user_id: int,
    *,
    form_key: str | None = None,
) -> None:
    """Добавить новую действующую цену одной транзакцией.

    Прежняя действующая цена закрывается внутри `pricing.append_sale_price`;
    история не стирается. Отрицательная цена отклоняется до базы, нулевая
    допускается и помечается как необычная. Цена `legacy_imported` карточки
    отклоняется с `ItemReadOnly`.

    `form_key` — одноразовый nonce формы. Повторная отправка той же формы
    передаёт тот же ключ и не создаёт вторую операцию; без ключа каждое
    действие получает новый случайный nonce.
    """
    cat, channel, value = _validate(cat, point_id, channel, value, user_id)
    try:
        with api_engine.begin() as connection:
            # Черновик читается в той же транзакции разрешённым путём; его
            # флаг решает, создаёт ли оркестратор запись очереди.
            change = _change_input(
                cat=cat,
                point_id=point_id,
                channel=channel,
                value=value,
                unusual=is_unusual_price(value),
                draft=_card_draft(connection, cat),
                form_key=form_key,
            )
            connection.execute(
                ORCHESTRATOR_SQL,
                {
                    "payload": json.dumps(change, ensure_ascii=False),
                    "user_id": user_id,
                },
            ).one()
    except DBAPIError as error:
        code = _sqlstate(error)
        if code == SQLSTATE_READ_ONLY:
            if "legacy_imported" in _error_message(error):
                raise ItemReadOnly(cat) from error
            raise ConfigurationError(
                "база отклонила смену цены: неверная роль подключения"
            ) from error
        if code == SQLSTATE_NOT_FOUND:
            raise ItemNotFound(cat) from error
        if code == SQLSTATE_FOREIGN_KEY:
            raise ValueError("Точка продаж не найдена.") from error
        raise


__all__ = [
    "ALLOWED_CHANNELS",
    "DEFAULT_CHANNEL",
    "append_price",
    "is_unusual_price",
]
