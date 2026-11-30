"""Контрольная запись копии и восстановления в схеме `audit`.

Таблица одна: постоянная строка с маркером `r0-local-control`. По ней
проверка восстановления убеждается, что в копию попали не только схемы и
таблицы, но и данные: `pg_restore --list` показывает объекты, но не строки.

Идентификатор и время создания — служебные; маркер постоянный и в коде
проверки задан константой `CONTROL_MARKER`. Права рабочим ролям не выдаются:
таблица нужна только административному подключению при проверке копии,
приложение её не читает.

Откат удаляет таблицу; права выдавать нечего.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTROL_MARKER = "r0-local-control"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit.backup_control (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            created_at timestamptz NOT NULL DEFAULT now(),
            marker text NOT NULL
        )
        """
    )
    # Одна строка: повторный `upgrade` на уже применённой ревизии не выполняется.
    op.execute("INSERT INTO audit.backup_control (marker) VALUES ('" + CONTROL_MARKER + "')")


def downgrade() -> None:
    op.execute("DROP TABLE audit.backup_control")
