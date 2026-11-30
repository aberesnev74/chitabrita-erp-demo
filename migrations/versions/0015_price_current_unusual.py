"""Флаг необычной цены в действующей цене: `pricing.price_current`.

Ревизия `0012` добавила в `pricing.sale_prices` вычисляемый столбец
`is_unusual` (`true` только при `value = 0`), но представление
`pricing.price_current` его не отдавало. Приложение показывало предупреждение,
пересчитывая ноль из значения, а не читая признак базы.

Здесь представление пересоздаётся с тем же набором колонок и одним новым
столбцом `is_unusual` в конце. Существующие колонки, условие `valid_to IS
NULL`, `security_invoker = false` и владелец `app_pricing_owner` не меняются.
`app_api` сохраняет только `SELECT` на представление; прямого доступа к
`pricing.sale_prices` у неё нет.

Правило разрешения нулевой цены не меняется: ноль по-прежнему допускается,
продажа не запрещается, `core.catalog_items.sellable` не затрагивается.

Владение: `CREATE OR REPLACE VIEW` выполняется от имени владельца
представления. Мигратору на время шага выдаётся членство `SET TRUE` в
owner-роли и `CREATE` на схему `pricing`; после шага оба права возвращаются.

Обратимость: `downgrade` удаляет представление и создаёт прежнее определение
редакции `0011` без `is_unusual`. `CREATE OR REPLACE VIEW` не позволяет убрать
столбец, поэтому представление пересоздаётся; права `app_api` выдаются заново.
Данные `pricing.sale_prices` не затрагиваются.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from chitabrita_erp.migration_ownership import ensure_can_set_role, membership_set_true

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MIGRATOR_ROLE = "erp_migrator"
API_ROLE = "app_api"
PRICING_OWNER = "app_pricing_owner"

OWNER_ROLES: tuple[str, ...] = (PRICING_OWNER,)

VIEW = "pricing.price_current"

CREATE_PRICE_CURRENT_V15 = """
CREATE OR REPLACE VIEW pricing.price_current WITH (security_invoker = false) AS
SELECT
    sp.id,
    sp.cat,
    sp.point_id,
    sp.channel,
    sp.value,
    sp.valid_from,
    sp.source,
    sp.reason,
    sp.created_by,
    sp.created_at,
    sp.is_unusual
FROM pricing.sale_prices AS sp
WHERE sp.valid_to IS NULL
"""

# Прежнее определение ревизии 0011: без `is_unusual`.
CREATE_PRICE_CURRENT_V11 = """
CREATE VIEW pricing.price_current WITH (security_invoker = false) AS
SELECT
    sp.id,
    sp.cat,
    sp.point_id,
    sp.channel,
    sp.value,
    sp.valid_from,
    sp.source,
    sp.reason,
    sp.created_by,
    sp.created_at
FROM pricing.sale_prices AS sp
WHERE sp.valid_to IS NULL
"""


def _run_as_owner(statements: tuple[str, ...]) -> None:
    """Выполнить шаги от имени владельца представления, сохранив права.

    `CREATE` на схему выдаётся только на время шага и сразу отзывается.
    """
    op.execute(f"GRANT CREATE ON SCHEMA pricing TO {PRICING_OWNER}")
    op.execute(f"SET LOCAL ROLE {PRICING_OWNER}")
    for statement in statements:
        op.execute(statement)
    op.execute(f"REVOKE ALL ON TABLE {VIEW} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON TABLE {VIEW} FROM {API_ROLE}")
    op.execute(f"GRANT SELECT ON TABLE {VIEW} TO {API_ROLE}")
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA pricing FROM {PRICING_OWNER}")


def upgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "view"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "view"
        )
        _run_as_owner((CREATE_PRICE_CURRENT_V15,))


def downgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "view"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "view"
        )
        # Убрать столбец через `CREATE OR REPLACE` нельзя: представление
        # пересоздаётся, права `app_api` выдаются заново.
        _run_as_owner((f"DROP VIEW {VIEW}", CREATE_PRICE_CURRENT_V11))
