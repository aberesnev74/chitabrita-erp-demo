"""Интерфейс адаптера Эвотора и mock без сетевого выхода.

Сетевой адаптер появится в плане Evotor. В первом срезе нужен только контракт
и предсказуемая подмена:

- `EvotorAdapter` — протокол с двумя операциями: полная замена карточки и
  изменение цены;
- `ExternalResult` — статус, код ответа и внешний идентификатор;
- `MockEvotorAdapter` — реализация без сети. Внешний id детерминирован:
  `uuid5` от фиксированного namespace и канонического JSON
  `[CAT, store_id, entity_type]`, поэтому повторная операция получает тот же
  идентификатор.

Модуль намеренно не импортирует `socket`, `http`, `requests`, `httpx`,
`urllib`, `aiohttp`: сетевого вызова нет по построению, это проверяет тест.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from uuid import UUID, uuid5

# Фиксированный namespace проекта для детерминированных внешних UUID.
EXTERNAL_NAMESPACE = UUID("c7f4b8a2-1d3e-5f60-9a7b-2c4d6e8f0a12")

STATUS_SENT = "sent"
STATUS_ERROR = "error"
STATUSES: frozenset[str] = frozenset({STATUS_SENT, STATUS_ERROR})

OK_CODE = 200
DEFAULT_STORE_ID = "local"


@dataclass(frozen=True)
class ExternalResult:
    """Результат операции адаптера: статус, код ответа и внешний id."""

    status: str
    code: int
    external_id: str | None

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"unknown external status: {self.status}")


@runtime_checkable
class EvotorAdapter(Protocol):
    """Контракт адаптера Эвотора для первого среза."""

    def create_or_replace(self, card: Mapping[str, object]) -> ExternalResult:
        """Создать карточку или заменить её целиком (PUT)."""
        ...

    def patch_price(self, price: Mapping[str, object]) -> ExternalResult:
        """Изменить только цену проверенной операцией (PATCH)."""
        ...


def external_id_for(cat: str, store_id: str, entity_type: str) -> str:
    """Детерминированный внешний UUID по CAT, магазину и виду объекта.

    Один и тот же набор всегда даёт один id: повторная отправка не создаёт
    второй внешний объект.
    """
    normalized_cat = (cat or "").strip()
    if not normalized_cat:
        raise ValueError("CAT не может быть пустым.")
    normalized_store = (store_id or "").strip()
    if not normalized_store:
        raise ValueError("store_id не может быть пустым.")
    if not (entity_type or "").strip():
        raise ValueError("entity_type не может быть пустым.")
    key = json.dumps(
        [normalized_cat, normalized_store, entity_type],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return str(uuid5(EXTERNAL_NAMESPACE, key))


class MockEvotorAdapter:
    """Подмена адаптера без сети: запоминает вызовы и отдаёт результат.

    Результат всегда успешный: первый срез не изображает ошибки внешней
    системы. Вызовы доступны в `calls` для проверки в тестах.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def create_or_replace(self, card: Mapping[str, object]) -> ExternalResult:
        self.calls.append(("create_or_replace", dict(card)))
        return self._result(card, "product")

    def patch_price(self, price: Mapping[str, object]) -> ExternalResult:
        self.calls.append(("patch_price", dict(price)))
        return self._result(price, "price")

    @staticmethod
    def _result(payload: Mapping[str, object], entity_type: str) -> ExternalResult:
        cat = str(payload.get("cat", ""))
        store_id = str(payload.get("store_id", DEFAULT_STORE_ID))
        return ExternalResult(STATUS_SENT, OK_CODE, external_id_for(cat, store_id, entity_type))


__all__ = [
    "EvotorAdapter",
    "ExternalResult",
    "MockEvotorAdapter",
    "STATUS_ERROR",
    "STATUS_SENT",
    "external_id_for",
]
