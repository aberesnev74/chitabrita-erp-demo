"""Heartbeat worker в схеме `audit`.

Таблица одна: имя worker — первичный ключ, две отметки времени. Время
последнего успеха и последней ошибки разделено: при ошибке успех не
обновляется, и устаревание видно по `last_success_at`.

Рабочей роли `app_audit` выдаются `USAGE` на схему и `SELECT`, `INSERT`,
`UPDATE` на таблицу. `USAGE` выдаётся здесь, потому что провижининг ролей
выполняется до миграций, когда схем ещё нет: на чистой базе это единственный
источник доступа к схеме (как в 0002 для `app_access`). `DELETE` не нужен:
worker обновляет одну строку, история не удаляется.

Откат удаляет таблицу; права исчезают вместе с ней.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_ROLE = "app_audit"
HEARTBEAT_TABLE = "worker_heartbeat"
HEARTBEAT_PRIVILEGES: tuple[str, ...] = ("SELECT", "INSERT", "UPDATE")


def _grant_audit_privileges() -> None:
    """Выдать права `app_audit` на heartbeat в транзакции миграции.

    Импорт `ops` не гарантирован при запуске `alembic` консольной командой:
    `prepend_sys_path` указывает только на `src`. Корень проекта добавляется
    в путь локально, как в 0002.
    """
    project_root = Path(__file__).resolve().parents[2]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    from ops.scripts.provision_roles import grant_table_privileges

    grant_table_privileges(
        op.get_bind(),
        "audit",
        HEARTBEAT_TABLE,
        AUDIT_ROLE,
        HEARTBEAT_PRIVILEGES,
    )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit.worker_heartbeat (
            worker_name text PRIMARY KEY,
            last_success_at timestamptz,
            last_error_at timestamptz
        )
        """
    )
    op.execute(f"GRANT USAGE ON SCHEMA audit TO {AUDIT_ROLE}")
    _grant_audit_privileges()


def downgrade() -> None:
    op.execute("DROP TABLE audit.worker_heartbeat")
