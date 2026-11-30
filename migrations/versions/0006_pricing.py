"""Продажные цены первого среза.

Одна таблица `pricing.sale_prices`: CAT, точка, канал, цена `NUMERIC(18,2)`,
период действия, автор, источник и основание. Действующей считается строка
с `valid_to IS NULL`; частичный уникальный индекс не даёт двум действующим
ценам совпасть по «CAT + точка + канал». Новая цена закрывает прежнюю, а не
стирает историю (команда `pricing.append_sale_price`, ревизия 0009).

Канал — перечисление `касса`, `яндекс_еда`, `сайт`; по умолчанию `касса`.
Отрицательная цена запрещена ограничением; ноль допускается.

Права: `app_pricing_owner` без `LOGIN` получает DML только в `pricing`,
`app_api` — только `USAGE` на схему. `PUBLIC` не получает прав.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "pricing"
TABLE = "sale_prices"
API_ROLE = "app_api"
OWNER_ROLE = "app_pricing_owner"


def _refuse_if_populated() -> None:
    """Не терять историю цен и карточки при откате."""
    checks = (
        ("core", "points"),
        ("core", "item_groups"),
        ("core", "catalog_items"),
        ("core", "item_aliases"),
        ("core", "external_item_map"),
        ("core", "external_group_map"),
        ("pricing", TABLE),
    )
    populated = [
        f"{schema}.{table}"
        for schema, table in checks
        if int(
            op.get_bind()
            .execute(sa.text(f"SELECT count(*) FROM {schema}.{table}"))
            .scalar_one()
        )
    ]
    if populated:
        raise RuntimeError(
            "downgrade refused: tables contain data: " + ", ".join(populated)
        )


def upgrade() -> None:
    op.execute(
        "CREATE TYPE pricing.price_channel AS ENUM ('касса', 'яндекс_еда', 'сайт')"
    )
    op.execute(
        """
        CREATE TABLE pricing.sale_prices (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            cat text NOT NULL
                REFERENCES core.catalog_items (cat) ON DELETE RESTRICT,
            point_id bigint NOT NULL
                REFERENCES core.points (id) ON DELETE RESTRICT,
            channel pricing.price_channel NOT NULL DEFAULT 'касса',
            value numeric(18, 2) NOT NULL CHECK (value >= 0),
            valid_from timestamptz NOT NULL DEFAULT now(),
            valid_to timestamptz,
            source text NOT NULL,
            reason text,
            created_by bigint,
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (valid_to IS NULL OR valid_to > valid_from)
        )
        """
    )
    # Одна действующая цена на «CAT + точка + канал». Закрытие прежней строки
    # выполняет команда цены; схема не допускает двух действующих.
    op.execute(
        "CREATE UNIQUE INDEX sale_prices_active_idx "
        "ON pricing.sale_prices (cat, point_id, channel) "
        "WHERE valid_to IS NULL"
    )
    op.execute(
        "CREATE INDEX sale_prices_history_idx "
        "ON pricing.sale_prices (cat, point_id, channel, valid_from DESC)"
    )

    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {API_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {API_ROLE}")
    # Только базовая таблица: представления получают SELECT отдельно.
    op.execute(f"REVOKE ALL ON TABLE {SCHEMA}.{TABLE} FROM {API_ROLE}")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM {API_ROLE}")

    op.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {OWNER_ROLE}")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {SCHEMA}.{TABLE} TO {OWNER_ROLE}"
    )
    op.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {SCHEMA} TO {OWNER_ROLE}")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {SCHEMA} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {SCHEMA} FROM PUBLIC")


def downgrade() -> None:
    _refuse_if_populated()
    op.execute("DROP TABLE pricing.sale_prices")
    op.execute("DROP TYPE pricing.price_channel")
