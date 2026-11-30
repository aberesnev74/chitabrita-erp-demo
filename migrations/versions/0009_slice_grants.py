"""Междоменные права первого среза после миграций.

Порядок провижининга документирован как «сначала роли, затем миграции».
На чистой базе провижининг выполняется до появления схем и не может выдать
`USAGE` на них. Эта ревизия завершает матрицу прав сразу после создания
таблиц, без повторного запуска провижининга:

- каждая owner-роль получает `USAGE` на четыре схемы среза; `CREATE` на них
  не выдаётся и отзывается;
- каждая owner-роль читает `access.roles` и `access.user_roles` для проверки
  роли человека;
- `app_api` получает `USAGE` на четыре схемы и не получает прав на таблицы.

Функции и передача им владения — следующая ревизия (0010): эта ревизия
создаёт только права на схемы и справочник ролей. Откат снимает только то,
что добавила эта ревизия: междоменный `USAGE` owner-ролям и чтение `access`;
`USAGE` роли `app_api` на схемах уже выдан ревизиями 0005–0008 и остаётся.
`CREATE` не возвращается: отзыв права — не грант.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

API_ROLE = "app_api"
SLICE_SCHEMAS: tuple[str, ...] = ("core", "pricing", "integration", "audit")
OWNER_SCHEMA: dict[str, str] = {
    "app_core_owner": "core",
    "app_pricing_owner": "pricing",
    "app_integration_owner": "integration",
    "app_audit_owner": "audit",
}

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
    """Не снимать права и не откатывать схемы на базе с данными."""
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
        ("audit", "change_log"),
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
    for owner_role in OWNER_SCHEMA:
        for schema in SLICE_SCHEMAS:
            op.execute(f"GRANT USAGE ON SCHEMA {schema} TO {owner_role}")
            op.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {owner_role}")
        op.execute(f"GRANT USAGE ON SCHEMA access TO {owner_role}")
        op.execute(f"GRANT SELECT ON TABLE access.roles TO {owner_role}")
        op.execute(f"GRANT SELECT ON TABLE access.user_roles TO {owner_role}")

    for schema in SLICE_SCHEMAS:
        op.execute(f"GRANT USAGE ON SCHEMA {schema} TO {API_ROLE}")
        op.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {API_ROLE}")


def downgrade() -> None:
    _refuse_if_populated()
    for owner_role, own_schema in OWNER_SCHEMA.items():
        for schema in SLICE_SCHEMAS:
            if schema != own_schema:
                op.execute(f"REVOKE USAGE ON SCHEMA {schema} FROM {owner_role}")
        op.execute(f"REVOKE SELECT ON TABLE access.roles FROM {owner_role}")
        op.execute(f"REVOKE SELECT ON TABLE access.user_roles FROM {owner_role}")
        op.execute(f"REVOKE USAGE ON SCHEMA access FROM {owner_role}")
