"""Постановка операции в очередь исходящих операций.

Запись идёт только через существующую SECURITY DEFINER функцию
`integration.enqueue_outbox`: прямых `INSERT`/`UPDATE` в `integration.outbox`
нет. Коалесцируются только ещё не отправляемые операции одного CAT
(`queued`, `error`, `unknown`); `sending` уже обрабатывается, `sent` завершена
и не переписываются. Повтор того же ключа возвращает существующую операцию, не
переписывая её; новый ключ совместимого типа обновляет необработанную строку.
«Создание» не заменяется ценовым патчем. Аудит и история цен ведутся отдельными
функциями и не теряются.

Точка продаж берётся из представления `core.point_list` (первая активная),
магазин по умолчанию — `local`, тип изменения — из `payload["action"]` или
задан явно.

Права: функция принадлежит `app_integration_owner` и выдана `app_core_owner`;
роль `app_api` имеет `EXECUTE` только на оркестратор `core.save_catalog_change`.
Поэтому прямой вызов `enqueue` из приложения сейчас невозможен: для него
нужно отдельное решение о правах (Task 8). Модуль гранты не расширяет и при
отказе `42501` поднимает `OutboxPermissionError`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from chitabrita_erp.catalog.views import first_active_point

OUTBOX_STORE_ID = "local"
DEFAULT_CHANGE_TYPE = "create_or_replace"
DEFAULT_PAYLOAD_VERSION = 1

SQLSTATE_READ_ONLY = "42501"

# Один вызов существующей функции; аргументы передаются связанными параметрами.
ENQUEUE_SQL = text(
    """
    SELECT integration.enqueue_outbox(
        :user_id,
        :cat,
        :point_id,
        :store_id,
        :change_type,
        CAST(:payload AS jsonb),
        :payload_version,
        :idempotency_key
    )
    """
)


class OutboxPermissionError(RuntimeError):
    """У роли подключения нет права вызывать `integration.enqueue_outbox`."""


def _sqlstate(error: DBAPIError) -> str | None:
    orig = error.orig
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def enqueue(
    api_engine: Engine,
    cat: str,
    payload: Mapping[str, Any],
    idempotency_key: str,
    *,
    user_id: int,
    change_type: str | None = None,
    store_id: str = OUTBOX_STORE_ID,
    payload_version: int = DEFAULT_PAYLOAD_VERSION,
) -> None:
    """Поставить операцию в очередь через функцию `integration.enqueue_outbox`.

    Модель прав: standalone-вызов ролью `app_api` запрещён. `app_api` имеет
    `EXECUTE` только на `core.save_catalog_change`, поэтому очередь пополняется
    исключительно внутри этой команды. Самостоятельная команда постановки —
    предмет Evotor-плана и отдельного решения с архитектором. Вызов `enqueue`
    ролью `app_api` поднимает `OutboxPermissionError` (fail-closed), а не
    создаёт строку молча.

    `api_engine` — подключение роли, у которой есть `EXECUTE` на функцию.
    `user_id` обязателен: функция проверяет его положительным. `change_type`
    берётся из `payload["action"]`, если не задан явно. `payload` — объект
    JSON, он сохраняется в `integration.outbox.payload` как jsonb.

    Прямых записей в таблицу очереди нет. Повтор того же ключа возвращает
    существующую операцию (в том числе `sent`) и ничего не переписывает; новый
    ключ совместимого типа обновляет необработанную строку, а не создаёт дубль.
    """
    normalized_cat = (cat or "").strip()
    if not normalized_cat:
        raise ValueError("CAT не может быть пустым.")
    if not (idempotency_key or "").strip():
        raise ValueError("idempotency_key не может быть пустым.")
    if payload_version is None or payload_version <= 0:
        raise ValueError("payload_version должен быть положительным целым.")
    if user_id is None or user_id <= 0:
        raise ValueError("user_id должен быть положительным.")
    if not isinstance(payload, Mapping):
        raise ValueError("payload должен быть объектом JSON.")
    resolved_change_type = (
        change_type or str(payload.get("action") or DEFAULT_CHANGE_TYPE)
    ).strip()
    if not resolved_change_type:
        raise ValueError("change_type не может быть пустым.")

    try:
        with api_engine.begin() as connection:
            point = first_active_point(connection)
            if point is None:
                raise LookupError("нет активной точки продаж для очереди")
            connection.execute(
                ENQUEUE_SQL,
                {
                    "user_id": user_id,
                    "cat": normalized_cat,
                    "point_id": point.id,
                    "store_id": store_id,
                    "change_type": resolved_change_type,
                    "payload": json.dumps(dict(payload), ensure_ascii=False),
                    "payload_version": payload_version,
                    "idempotency_key": idempotency_key,
                },
            ).one()
    except DBAPIError as error:
        if _sqlstate(error) == SQLSTATE_READ_ONLY:
            raise OutboxPermissionError(
                "нет права на integration.enqueue_outbox; нужно отдельное решение"
            ) from error
        raise


__all__ = ["OutboxPermissionError", "enqueue"]
