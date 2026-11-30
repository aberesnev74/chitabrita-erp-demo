"""Соответствия Эвотора и очередь исходящих операций.

`integration.evotor_mappings` хранит явные соответствия видов `type`, `tax`
и `measure_name`; магазин `*` означает «все магазины». Начальное соответствие
типа `resale -> NORMAL` задано проектом и вставляется этой ревизией.

`integration.outbox` хранит операцию с UUID, CAT, точкой и магазином, типом
изменения, снимком payload, версией, ключом идемпотентности, состоянием
`queued|sending|sent|error|unknown`, числом попыток, временем следующего
запуска, внешним идентификатором, кодом ответа и очищенной ошибкой. Частичный
уникальный индекс не даёт двум необработанным операциям совпасть по CAT:
коалесценция выполняется обновлением существующей строки.

Права: `app_integration_owner` без `LOGIN` получает DML только в `integration`,
`app_api` — только `USAGE`. `PUBLIC` не получает прав.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "integration"
API_ROLE = "app_api"
OWNER_ROLE = "app_integration_owner"

# Начальное соответствие утверждено проектом: `resale -> NORMAL`.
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
    """Не терять историю очереди, соответствий и карточек при откате."""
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
    ):
        if _count(schema, table):
            populated.append(f"{schema}.{table}")
    # Начальное соответствие не считается рабочими данными и удаляется
    # вместе с таблицей.
    seed = (
        f"NOT (kind = '{SEED_KIND}' AND internal_value = '{SEED_INTERNAL}' "
        f"AND external_value = '{SEED_EXTERNAL}' AND store_id = '{SEED_STORE}')"
    )
    if _count("integration", "evotor_mappings", seed):
        populated.append("integration.evotor_mappings")
    if populated:
        raise RuntimeError(
            "downgrade refused: tables contain data: " + ", ".join(populated)
        )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE integration.evotor_mappings (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN ('type', 'tax', 'measure_name')),
            internal_value text NOT NULL,
            external_value text NOT NULL,
            store_id text NOT NULL DEFAULT '*',
            valid_from timestamptz NOT NULL DEFAULT now(),
            valid_to timestamptz,
            created_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (valid_to IS NULL OR valid_to > valid_from)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX evotor_mappings_active_idx "
        "ON integration.evotor_mappings (kind, internal_value, store_id) "
        "WHERE valid_to IS NULL"
    )
    op.execute(
        f"""
        INSERT INTO integration.evotor_mappings
            (kind, internal_value, external_value, store_id)
        VALUES ('{SEED_KIND}', '{SEED_INTERNAL}', '{SEED_EXTERNAL}', '{SEED_STORE}')
        """
    )
    op.execute(
        """
        CREATE TABLE integration.outbox (
            id uuid PRIMARY KEY,
            cat text NOT NULL
                REFERENCES core.catalog_items (cat) ON DELETE RESTRICT,
            point_id bigint NOT NULL
                REFERENCES core.points (id) ON DELETE RESTRICT,
            store_id text NOT NULL,
            change_type text NOT NULL,
            payload jsonb NOT NULL,
            payload_version integer NOT NULL DEFAULT 1
                CHECK (payload_version > 0),
            idempotency_key text NOT NULL UNIQUE,
            state text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'sending', 'sent', 'error', 'unknown')),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            external_id text,
            response_code integer,
            error_message text,
            created_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # Не более одной необработанной операции на CAT: повторная отправка
    # обновляет существующую строку, а не создаёт вторую.
    op.execute(
        "CREATE UNIQUE INDEX outbox_one_unprocessed_per_cat_idx "
        "ON integration.outbox (cat) "
        "WHERE state IN ('queued', 'sending', 'error', 'unknown')"
    )
    op.execute(
        "CREATE INDEX outbox_state_next_attempt_idx "
        "ON integration.outbox (state, next_attempt_at)"
    )
    op.execute(
        "CREATE INDEX outbox_cat_created_at_idx "
        "ON integration.outbox (cat, created_at DESC)"
    )

    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {API_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {API_ROLE}")
    # Только базовые таблицы: представления получают SELECT отдельно.
    for table in ("evotor_mappings", "outbox"):
        op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.{table} FROM {API_ROLE}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM {API_ROLE}")

    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER_ROLE}")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {SCHEMA} "
        f"TO {OWNER_ROLE}"
    )
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {SCHEMA} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM PUBLIC")


def downgrade() -> None:
    _refuse_if_populated()
    op.execute("DROP TABLE integration.outbox")
    op.execute("DROP TABLE integration.evotor_mappings")
