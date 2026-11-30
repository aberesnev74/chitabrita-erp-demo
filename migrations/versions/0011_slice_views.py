"""Представления только для чтения: каталог, группы, точки, цены, аудит, очередь.

Роль приложения `app_api` не читает базовые таблицы напрямую. Она получает
`SELECT` только на семь представлений:

- `core.catalog_list` — поля карточки и название группы для поиска и фильтра;
- `core.catalog_edit` — поля формы редактирования, включая закупочную цену;
- `core.group_list` — справочник групп для фильтра каталога;
- `core.point_list` — справочник точек;
- `pricing.price_current` — действующая продажная цена (`valid_to IS NULL`);
- `audit.change_history` — неизменяемый журнал изменений для показа;
- `integration.outbox_status` — состояние очереди без тела payload.

`core.catalog_edit` вынесен отдельно: списку закупочная цена не нужна, а форме
редактирования нужна для заполнения. Доступ к ней закрывается проверкой роли
в Task 7/9, как и у `price_current` и `change_history`.

Каждое представление создаёт мигратор, затем передаёт его владельцу домена
(`app_core_owner`, `app_pricing_owner`, `app_audit_owner`,
`app_integration_owner`). `SECURITY INVOKER` явно выключен: представление
выполняется с правами владельца, поэтому `app_api` читает представление, но
не может читать таблицы, из которых оно построено. `PUBLIC` прав не получает.

Передача владения повторяет ревизию 0010: мигратору нужны временный `CREATE`
на схему и временное членство `SET TRUE` в owner-роли. В локальном контуре и
тестах членство поднимается административным подключением
`BACKUP_ADMIN_DATABASE_URL`; в бою сценарий `migrate.sh` поднимает его до
`alembic upgrade head` и возвращает после. Без этого миграция останавливается
с явной ошибкой.

Откат отказывается работать на заполненном срезе, затем удаляет представления
от имени их владельцев; базовые таблицы не затрагиваются.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from chitabrita_erp.migration_ownership import ensure_can_set_role, membership_set_true

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MIGRATOR_ROLE = "erp_migrator"
API_ROLE = "app_api"
CORE_OWNER = "app_core_owner"
PRICING_OWNER = "app_pricing_owner"
INTEGRATION_OWNER = "app_integration_owner"
AUDIT_OWNER = "app_audit_owner"

OWNER_ROLES: tuple[str, ...] = (
    CORE_OWNER,
    PRICING_OWNER,
    INTEGRATION_OWNER,
    AUDIT_OWNER,
)

CREATE_CATALOG_LIST = """
CREATE VIEW core.catalog_list WITH (security_invoker = false) AS
SELECT
    ci.id,
    ci.cat,
    ci.name,
    ci.type,
    ci.group_id,
    g.name AS group_name,
    ci.unit,
    ci.status,
    ci.draft,
    ci.sellable,
    ci.stock_mode,
    ci.tax,
    ci.measure_name,
    ci.version,
    ci.created_at,
    ci.updated_at
FROM core.catalog_items AS ci
LEFT JOIN core.item_groups AS g ON g.id = ci.group_id
"""

CREATE_CATALOG_EDIT = """
CREATE VIEW core.catalog_edit WITH (security_invoker = false) AS
SELECT
    ci.cat,
    ci.name,
    ci.type,
    ci.group_id,
    ci.unit,
    ci.status,
    ci.draft,
    ci.sellable,
    ci.stock_mode,
    ci.cost_price,
    ci.tax,
    ci.measure_name,
    ci.version
FROM core.catalog_items AS ci
"""

CREATE_GROUP_LIST = """
CREATE VIEW core.group_list WITH (security_invoker = false) AS
SELECT
    g.id,
    g.code,
    g.name,
    g.parent_id,
    g.is_active,
    g.created_at,
    g.updated_at
FROM core.item_groups AS g
"""

CREATE_POINT_LIST = """
CREATE VIEW core.point_list WITH (security_invoker = false) AS
SELECT
    p.id,
    p.code,
    p.name,
    p.is_active,
    p.created_at,
    p.updated_at
FROM core.points AS p
"""

CREATE_PRICE_CURRENT = """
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

CREATE_CHANGE_HISTORY = """
CREATE VIEW audit.change_history WITH (security_invoker = false) AS
SELECT
    cl.id,
    cl.occurred_at,
    cl.user_id,
    cl.action,
    cl.entity_schema,
    cl.entity_table,
    cl.entity_key,
    cl.reason,
    cl.old_value,
    cl.new_value
FROM audit.change_log AS cl
"""

CREATE_OUTBOX_STATUS = """
CREATE VIEW integration.outbox_status WITH (security_invoker = false) AS
SELECT
    o.id,
    o.cat,
    o.point_id,
    o.store_id,
    o.change_type,
    o.payload_version,
    o.state,
    o.attempts,
    o.next_attempt_at,
    o.external_id,
    o.response_code,
    o.error_message,
    o.created_at,
    o.finished_at,
    o.updated_at
FROM integration.outbox AS o
"""

# Схема, имя представления, владелец и SQL создания. Порядок создания — он же
# порядок выдачи прав; откат проходит кортеж в обратном порядке.
VIEWS: tuple[tuple[str, str, str, str], ...] = (
    ("core", "catalog_list", CORE_OWNER, CREATE_CATALOG_LIST),
    ("core", "catalog_edit", CORE_OWNER, CREATE_CATALOG_EDIT),
    ("core", "group_list", CORE_OWNER, CREATE_GROUP_LIST),
    ("core", "point_list", CORE_OWNER, CREATE_POINT_LIST),
    ("pricing", "price_current", PRICING_OWNER, CREATE_PRICE_CURRENT),
    ("audit", "change_history", AUDIT_OWNER, CREATE_CHANGE_HISTORY),
    ("integration", "outbox_status", INTEGRATION_OWNER, CREATE_OUTBOX_STATUS),
)


def _count(schema: str, table: str, where: str = "") -> int:
    statement = "SELECT count(*) FROM " + schema + "." + table
    if where:
        statement += " WHERE " + where
    return int(op.get_bind().execute(sa.text(statement)).scalar_one())


def _refuse_if_populated() -> None:
    """Не удалять представления, пока в срезе есть рабочие данные."""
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
            populated.append(schema + "." + table)
    seed = (
        "NOT (kind = 'type' AND internal_value = 'resale' "
        "AND external_value = 'NORMAL' AND store_id = '*')"
    )
    if _count("integration", "evotor_mappings", seed):
        populated.append("integration.evotor_mappings")
    if populated:
        raise RuntimeError(
            "downgrade refused: slice tables contain data: " + ", ".join(populated)
        )


def _create_and_own(
    create_sql: str, schema: str, name: str, owner: str
) -> None:
    """Создать представление, выдать `SELECT` роли `app_api`, передать владельцу.

    `CREATE` на схему выдаётся только на время шага и сразу отзывается.
    `GRANT`/`REVOKE` выполняются, пока представление ещё принадлежит
    мигратору: после `ALTER VIEW ... OWNER TO` его ACL может менять только
    новый владелец.
    """
    qualified = schema + "." + name
    op.execute(f"GRANT CREATE ON SCHEMA {schema} TO {owner}")
    op.execute(create_sql)
    op.execute(f"REVOKE ALL ON TABLE {qualified} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON TABLE {qualified} FROM {API_ROLE}")
    op.execute(f"GRANT SELECT ON TABLE {qualified} TO {API_ROLE}")
    op.execute(f"ALTER VIEW {qualified} OWNER TO {owner}")
    op.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {owner}")


def upgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "view"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "view"
        )
        for schema, name, owner, create_sql in VIEWS:
            _create_and_own(create_sql, schema, name, owner)


def downgrade() -> None:
    _refuse_if_populated()
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "view"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "view"
        )
        for schema, name, owner, _ in reversed(VIEWS):
            op.execute(f"SET LOCAL ROLE {owner}")
            op.execute(f"DROP VIEW IF EXISTS {schema}.{name}")
            op.execute("RESET ROLE")
