"""Начальные схемы доменов ERP.

Ревизия создаёт девять схем и не создаёт таблиц: таблицы появляются
в отдельных ревизиях по мере реализации модулей. Откат удаляет схемы
в обратном порядке.

`IF NOT EXISTS` и `CASCADE` выбраны осознанно: на единственной тестовой базе
повторный `upgrade` принимает уже существующую одноимённую схему, а `downgrade`
удаляет её вместе с содержимым. На боевой базе эта миграция не запускается.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy.schema import CreateSchema, DropSchema

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Порядок создания. При откате схемы удаляются в обратном порядке.
SCHEMAS: tuple[str, ...] = (
    "core",
    "recipes",
    "pricing",
    "inventory",
    "sales",
    "integration",
    "production",
    "access",
    "audit",
)


def upgrade() -> None:
    for schema in SCHEMAS:
        op.execute(CreateSchema(schema, if_not_exists=True))


def downgrade() -> None:
    for schema in reversed(SCHEMAS):
        op.execute(DropSchema(schema, cascade=True, if_exists=True))
