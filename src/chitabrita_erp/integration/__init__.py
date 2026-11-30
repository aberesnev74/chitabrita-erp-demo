"""Интеграция с Эвотором в первом срезе: интерфейс адаптера и очередь.

Внешней отправки нет: `MockEvotorAdapter` не делает сетевых вызовов и
возвращает предсказуемый результат. Очередь исходящих операций живёт в
`integration.outbox`; запись идёт только через SECURITY DEFINER функцию
`integration.enqueue_outbox`, прямой DML приложению не выдан.

Сетевые модули сюда не импортируются: это проверяется тестом по AST.
"""

from __future__ import annotations

from chitabrita_erp.integration.adapter import (
    EvotorAdapter,
    ExternalResult,
    MockEvotorAdapter,
)
from chitabrita_erp.integration.outbox import OutboxPermissionError, enqueue

__all__ = [
    "EvotorAdapter",
    "ExternalResult",
    "MockEvotorAdapter",
    "OutboxPermissionError",
    "enqueue",
]
