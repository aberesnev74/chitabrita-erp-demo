"""Флаг необычной продажной цены.

Нулевая цена допускается ограничением `value >= 0`, но помечается как
необычная. Столбец `is_unusual` вычисляется самой базой из значения и не может
с ним разойтись: `true` только при `value = 0`. Продажа при этом не
запрещается — `core.catalog_items.sellable` не меняется.

Столбец вычисляемый (`GENERATED ALWAYS AS ... STORED`): прямой `INSERT` или
`UPDATE` его не задаёт, существующие команды, представления и права не
меняются. Откат удаляет только этот столбец; таблицы ревизий 0005–0011 не
затрагиваются.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "pricing.sale_prices"


def upgrade() -> None:
    op.execute(
        f"ALTER TABLE {TABLE} "
        "ADD COLUMN is_unusual boolean "
        "GENERATED ALWAYS AS (value = 0) STORED"
    )


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} DROP COLUMN is_unusual")
