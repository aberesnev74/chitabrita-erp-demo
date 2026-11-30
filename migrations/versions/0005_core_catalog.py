"""Справочник первого среза: точки, группы, карточки и внешние соответствия.

Схема `core` получает шесть таблиц. Карточка хранит бизнес-ключ CAT, статус
`legacy_imported|core_managed`, отдельный признак `draft`, `version` и
`updated_at` для контроля конкурентного редактирования. `legacy_imported`
читается только: запрет изменения проверяет команда `core.save_catalog_item`
(ревизия 0010), схема хранит только признак статуса. Автор и редактор —
`bigint`: это идентификатор `access.users.id`, без внешнего ключа через
границу схемы.

Владение таблицами остаётся у `erp_migrator`: миграции и `downgrade base`
выполняются под этой ролью. Права домена выданы `app_core_owner` без `LOGIN`;
`app_api` получает только `USAGE` на схему и не получает прав на таблицы.
`PUBLIC` не получает ни таблиц, ни последовательностей.

Откат удаляет таблицы в обратном порядке и отказывается работать на
заполненной базе: молчаливая потеря карточек недопустима.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "core"
API_ROLE = "app_api"
OWNER_ROLE = "app_core_owner"

CORE_TABLES: tuple[str, ...] = (
    "points",
    "item_groups",
    "catalog_items",
    "item_aliases",
    "external_item_map",
    "external_group_map",
)


def _table_count(schema: str, table: str) -> int:
    """Число строк в таблице для запрета отката на заполненной базе."""
    return int(
        op.get_bind().execute(sa.text(f"SELECT count(*) FROM {schema}.{table}")).scalar_one()
    )


def _refuse_if_populated() -> None:
    """Не терять данные карточек при откате."""
    populated = [table for table in CORE_TABLES if _table_count(SCHEMA, table)]
    if populated:
        raise RuntimeError(
            "downgrade refused: core tables contain data: " + ", ".join(populated)
        )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE core.points (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            code text NOT NULL UNIQUE,
            name text NOT NULL,
            is_active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE core.item_groups (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            code text NOT NULL UNIQUE,
            name text NOT NULL,
            parent_id bigint REFERENCES core.item_groups (id) ON DELETE RESTRICT,
            is_active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    # `UNIQUE (parent_id, name)` пропускал бы одинаковые корневые группы:
    # NULL значения в PostgreSQL не равны друг другу. COALESCE закрывает
    # этот обход; идентификаторы начинаются с 1, поэтому 0 — безопасный маркер.
    op.execute(
        "CREATE UNIQUE INDEX item_groups_parent_name_idx "
        "ON core.item_groups (coalesce(parent_id, 0), name)"
    )
    op.execute(
        """
        CREATE TABLE core.catalog_items (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cat text NOT NULL UNIQUE,
            name text NOT NULL CHECK (length(btrim(name)) > 0),
            type text NOT NULL DEFAULT 'resale'
                CHECK (type IN ('resale', 'produced', 'service')),
            group_id bigint REFERENCES core.item_groups (id) ON DELETE RESTRICT,
            unit text NOT NULL,
            status text NOT NULL
                CHECK (status IN ('legacy_imported', 'core_managed')),
            draft boolean NOT NULL DEFAULT false,
            sellable boolean NOT NULL DEFAULT false,
            stock_mode text NOT NULL DEFAULT 'non_stock'
                CHECK (stock_mode IN ('stocked', 'auto_output', 'non_stock')),
            cost_price numeric(18, 2)
                CHECK (cost_price IS NULL OR cost_price >= 0),
            tax text,
            measure_name text,
            version integer NOT NULL DEFAULT 1 CHECK (version > 0),
            created_by bigint,
            updated_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX catalog_items_group_id_idx ON core.catalog_items (group_id)"
    )
    op.execute(
        "CREATE INDEX catalog_items_status_draft_idx "
        "ON core.catalog_items (status, draft)"
    )
    op.execute(
        """
        CREATE TABLE core.item_aliases (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cat text NOT NULL REFERENCES core.catalog_items (cat) ON DELETE CASCADE,
            alias text NOT NULL CHECK (length(btrim(alias)) > 0),
            source text NOT NULL DEFAULT 'manual',
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (cat, alias, source)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE core.external_item_map (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cat text NOT NULL REFERENCES core.catalog_items (cat) ON DELETE CASCADE,
            system text NOT NULL,
            store_id text NOT NULL,
            external_id text NOT NULL,
            valid_from timestamptz NOT NULL DEFAULT now(),
            valid_to timestamptz,
            created_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (valid_to IS NULL OR valid_to > valid_from)
        )
        """
    )
    # Одна действующая внешняя карточка на объект, систему и магазин и один
    # действующий объект на внешний идентификатор. История остаётся строками
    # с закрытым периодом.
    op.execute(
        "CREATE UNIQUE INDEX external_item_map_active_external_idx "
        "ON core.external_item_map (system, store_id, external_id) "
        "WHERE valid_to IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX external_item_map_active_cat_idx "
        "ON core.external_item_map (cat, system, store_id) "
        "WHERE valid_to IS NULL"
    )
    op.execute(
        """
        CREATE TABLE core.external_group_map (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            group_id bigint NOT NULL
                REFERENCES core.item_groups (id) ON DELETE CASCADE,
            system text NOT NULL,
            store_id text NOT NULL,
            external_parent_id text NOT NULL,
            valid_from timestamptz NOT NULL DEFAULT now(),
            valid_to timestamptz,
            created_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (valid_to IS NULL OR valid_to > valid_from)
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX external_group_map_active_external_idx "
        "ON core.external_group_map (system, store_id, external_parent_id) "
        "WHERE valid_to IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX external_group_map_active_group_idx "
        "ON core.external_group_map (group_id, system, store_id) "
        "WHERE valid_to IS NULL"
    )

    # Схема нужна API, но таблицы ему не выдаются: чтение идёт через
    # представления (ревизия 0010), запись — через SECURITY DEFINER-команды.
    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {API_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {API_ROLE}")
    # Только базовые таблицы: представления первого среза получают SELECT
    # отдельно и не должны терять его при повторном провижининге.
    for table in CORE_TABLES:
        op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.{table} FROM {API_ROLE}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM {API_ROLE}")

    # Владелец домена получает DML только в своей схеме. Владение таблицами
    # не передаётся: откат выполняет `erp_migrator`.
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
    op.execute("DROP TABLE core.external_group_map")
    op.execute("DROP TABLE core.external_item_map")
    op.execute("DROP TABLE core.item_aliases")
    op.execute("DROP TABLE core.catalog_items")
    op.execute("DROP TABLE core.item_groups")
    op.execute("DROP TABLE core.points")
