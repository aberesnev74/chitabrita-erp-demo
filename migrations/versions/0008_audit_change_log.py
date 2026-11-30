"""Неизменяемый журнал изменений первого среза.

`audit.change_log` хранит, кто и когда изменил объект, какое действие
выполнено, причину и прежнее/новое значение. Пользователь — `bigint`,
идентификатор `access.users.id`. Строка вставляется только внутри
`audit.append_change` (ревизия 0010); приложению прямые права
`INSERT`/`UPDATE`/`DELETE` не выдаются. Владелец домена `app_audit_owner`
получает `SELECT` и `INSERT`: без `SELECT` не сможет работать будущее
представление истории, без `INSERT` — функция аудита. `UPDATE` и `DELETE`
не получает никто, кроме владельца таблицы (`erp_migrator`); это ограничение
ролей приложения и проверяется тестом.

Откат отказывается работать, если в любой таблице среза есть данные: журнал
и связанные с ним карточки, цены и очередь терять нельзя. Полный
`downgrade base` затем удаляет и схему `access` вместе с пользователями и
сессиями: это прежнее поведение ревизии 0001, к первому срезу не относится.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "audit"
TABLE = "change_log"
API_ROLE = "app_api"
OWNER_ROLE = "app_audit_owner"

SEED_KIND = "type"
SEED_INTERNAL = "resale"
SEED_EXTERNAL = "NORMAL"
SEED_STORE = "*"


def _count(schema: str, table: str, where: str = "") -> int:
    statement = f"SELECT count(*) FROM {schema}.{table}"
    if where:
        statement += " WHERE " + where
    return int(op.get_bind().execute(sa.text(statement)).scalar_one())


def _refuse_if_populated() -> None:
    """Не терять журнал и данные среза при откате."""
    populated: list[str] = []
    for schema, table in (
        ("core", "points"),
        ("core", "item_groups"),
        ("core", "catalog_items"),
        ("core", "item_aliases"),
        ("core", "external_item_map"),
        ("core", "external_group_map"),
        ("pricing", "sale_prices"),
        ("integration", "outbox"),
        ("audit", TABLE),
    ):
        if _count(schema, table):
            populated.append(f"{schema}.{table}")
    seed = (
        f"NOT (kind = '{SEED_KIND}' AND internal_value = '{SEED_INTERNAL}' "
        f"AND external_value = '{SEED_EXTERNAL}' AND store_id = '{SEED_STORE}')"
    )
    if _count("integration", "evotor_mappings", seed):
        populated.append("integration.evotor_mappings")
    if populated:
        raise RuntimeError(
            "downgrade refused: slice tables contain data: " + ", ".join(populated)
        )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit.change_log (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            occurred_at timestamptz NOT NULL DEFAULT now(),
            user_id bigint NOT NULL,
            action text NOT NULL CHECK (length(btrim(action)) > 0),
            entity_schema text NOT NULL,
            entity_table text NOT NULL,
            entity_key text NOT NULL,
            reason text,
            old_value jsonb,
            new_value jsonb
        )
        """
    )
    op.execute(
        "CREATE INDEX change_log_entity_idx "
        "ON audit.change_log (entity_schema, entity_table, entity_key, occurred_at DESC)"
    )
    op.execute(
        "CREATE INDEX change_log_user_idx "
        "ON audit.change_log (user_id, occurred_at DESC)"
    )

    # API читает историю через представление и не обращается к таблице.
    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {API_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {API_ROLE}")
    # Только базовые таблицы: будущие представления получают SELECT отдельно.
    for table in ("worker_heartbeat", "backup_control", TABLE):
        op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.{table} FROM {API_ROLE}")

    # Владелец функции аудита: только чтение и вставка. UPDATE/DELETE не
    # выдаются ни одной роли приложения.
    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER_ROLE}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE {SCHEMA}.{TABLE} TO {OWNER_ROLE}")
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.{TABLE} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {SCHEMA} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM PUBLIC")


def downgrade() -> None:
    _refuse_if_populated()
    op.execute("DROP TABLE audit.change_log")
