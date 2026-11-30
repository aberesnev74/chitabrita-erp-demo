"""Журнал ключей действий: поздний повтор формы не создаёт дубль.

`integration.outbox_action_keys` хранит каждый ключ идемпотентности, который
использовало действие, включая черновики без записи очереди:

- `idempotency_key` — первичный ключ;
- `cat` — CAT действия; повтор ключа с другим CAT отклоняется;
- `outbox_id` — операция очереди или `NULL` для черновика;
- `created_at` — время действия.

Владелец таблицы — `app_core_owner`: только оркестратор `SECURITY DEFINER`
пишет журнал. `app_api` не получает прямого доступа, `PUBLIC` отозван.
`erp_migrator` получает только `SELECT` для сверки копии.

Оркестратор `core.save_catalog_change` проверяет журнал до записи карточки,
цены и аудита. Поэтому повтор ключа в любом состоянии (`queued`, `sending`,
`sent`, `error`, `unknown`) или повтор формы черновика завершается без новых
цен, аудита и без переписывания payload. Сериализация того же ключа —
advisory-блокировка, как в 0013.

Журнал закрывает разрыв 0013: коалесценированная строка хранит только
последний ключ, а журнал помнит все ключи, указывающие на ту же операцию.

Обратимость: `downgrade` возвращает оркестратор редакции 0013 и удаляет
таблицу журнала. Тело 0013 продублировано здесь, чтобы откат не зависел от
импорта миграций.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from chitabrita_erp.migration_ownership import ensure_can_set_role, membership_set_true

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MIGRATOR_ROLE = "erp_migrator"
API_ROLE = "app_api"
CORE_OWNER = "app_core_owner"

OWNER_ROLES: tuple[str, ...] = (CORE_OWNER,)

ORCHESTRATOR_SIGNATURE = "core.save_catalog_change(core.catalog_change_input, bigint)"
JOURNAL_TABLE = "integration.outbox_action_keys"


CREATE_JOURNAL = """
CREATE TABLE integration.outbox_action_keys (
    idempotency_key text PRIMARY KEY,
    cat text NOT NULL,
    outbox_id uuid,
    created_at timestamptz NOT NULL DEFAULT now()
)
"""


CREATE_ORCHESTRATOR_V14 = """
CREATE OR REPLACE FUNCTION core.save_catalog_change(
    p_input core.catalog_change_input,
    p_user_id bigint
) RETURNS TABLE (
    item_version integer,
    price_id bigint,
    audit_id bigint,
    outbox_id uuid
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_mode text;
    v_action text;
    v_draft boolean;
    v_version integer;
    v_price_id bigint;
    v_audit_id bigint;
    v_outbox_id uuid;
    v_outbox_payload jsonb;
    v_old_value jsonb;
    v_new_value jsonb;
    v_key_cat text;
    v_key_outbox uuid;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'core.save_catalog_change may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_input IS NULL THEN
        RAISE EXCEPTION 'input must be provided' USING ERRCODE = '22023';
    END IF;

    v_mode := p_input.operation_mode;
    IF v_mode IS NULL OR v_mode NOT IN ('card_and_price', 'price_only') THEN
        RAISE EXCEPTION 'operation_mode must be card_and_price or price_only'
            USING ERRCODE = '22023';
    END IF;
    IF p_input.cat IS NULL OR btrim(p_input.cat) = '' THEN
        RAISE EXCEPTION 'cat must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_input.point_id IS NULL OR p_input.point_id <= 0 THEN
        RAISE EXCEPTION 'point_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_input.channel IS NULL THEN
        RAISE EXCEPTION 'channel must be provided' USING ERRCODE = '22023';
    END IF;
    IF p_input.price IS NULL OR p_input.price < 0 THEN
        RAISE EXCEPTION 'price must be non-negative' USING ERRCODE = '22023';
    END IF;
    IF p_input.price_source IS NULL OR btrim(p_input.price_source) = '' THEN
        RAISE EXCEPTION 'price source must not be empty'
            USING ERRCODE = '22023';
    END IF;

    v_draft := COALESCE(p_input.draft, false);

    -- Ключ нужен и черновику: журнал действий закрывает повтор формы.
    IF p_input.idempotency_key IS NULL
       OR btrim(p_input.idempotency_key) = '' THEN
        RAISE EXCEPTION 'idempotency_key must not be empty'
            USING ERRCODE = '22023';
    END IF;

    IF NOT v_draft THEN
        IF p_input.outbox_change_type IS NULL
           OR btrim(p_input.outbox_change_type) = '' THEN
            RAISE EXCEPTION 'outbox change_type must not be empty'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.outbox_store_id IS NULL
           OR btrim(p_input.outbox_store_id) = '' THEN
            RAISE EXCEPTION 'outbox store_id must not be empty'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.outbox_payload IS NULL
           OR jsonb_typeof(p_input.outbox_payload) <> 'object' THEN
            RAISE EXCEPTION 'outbox payload must be a jsonb object'
                USING ERRCODE = '22023';
        END IF;
        -- «Создание» несовместимо с ценовым патчем, и наоборот.
        IF v_mode = 'card_and_price'
           AND p_input.outbox_change_type <> 'create_or_replace' THEN
            RAISE EXCEPTION 'card_and_price requires create_or_replace change type'
                USING ERRCODE = '22023';
        END IF;
        IF v_mode = 'price_only'
           AND p_input.outbox_change_type <> 'patch_price' THEN
            RAISE EXCEPTION 'price_only requires patch_price change type'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    -- Параллельные повторы одной формы выполняются по очереди: второй
    -- ждёт фиксации первого и видит уже записанный ключ.
    PERFORM pg_advisory_xact_lock(
        hashtextextended(p_input.idempotency_key, 0)
    );

    -- Журнал ключей: повтор в любом состоянии завершает работу до записи
    -- карточки, цены, аудита и очереди. Ключ привязан к CAT.
    SELECT keys.cat, keys.outbox_id INTO v_key_cat, v_key_outbox
      FROM integration.outbox_action_keys AS keys
     WHERE keys.idempotency_key = p_input.idempotency_key;

    IF FOUND THEN
        IF v_key_cat <> p_input.cat THEN
            RAISE EXCEPTION 'idempotency_key already used for another CAT'
                USING ERRCODE = '23505';
        END IF;
        RETURN QUERY SELECT NULL::integer, NULL::bigint, NULL::bigint,
                            v_key_outbox;
        RETURN;
    END IF;

    IF v_mode = 'card_and_price' THEN
        IF p_input.draft IS NULL OR p_input.sellable IS NULL THEN
            RAISE EXCEPTION 'draft and sellable must be provided'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.expected_version IS NULL THEN
            v_action := 'create';
        ELSE
            IF p_input.expected_version <= 0 THEN
                RAISE EXCEPTION 'expected_version must be a positive integer'
                    USING ERRCODE = '22023';
            END IF;
            v_action := 'update';
            SELECT to_jsonb(ci) INTO v_old_value
              FROM core.catalog_items AS ci
             WHERE ci.cat = p_input.cat;
        END IF;

        v_version := core.save_catalog_item(
            p_user_id => p_user_id,
            p_action => v_action,
            p_cat => p_input.cat,
            p_name => p_input.name,
            p_type => p_input.type,
            p_group_id => p_input.group_id,
            p_unit => p_input.unit,
            p_draft => p_input.draft,
            p_sellable => p_input.sellable,
            p_stock_mode => p_input.stock_mode,
            p_cost_price => p_input.cost_price,
            p_tax => p_input.tax,
            p_measure_name => p_input.measure_name,
            p_expected_version => p_input.expected_version
        );
    END IF;

    v_price_id := pricing.append_sale_price(
        p_user_id => p_user_id,
        p_cat => p_input.cat,
        p_point_id => p_input.point_id,
        p_channel => p_input.channel,
        p_value => p_input.price,
        p_source => p_input.price_source,
        p_reason => p_input.price_reason
    );

    IF v_mode = 'card_and_price' THEN
        v_new_value := jsonb_build_object(
            'cat', p_input.cat,
            'name', btrim(p_input.name),
            'type', p_input.type,
            'group_id', p_input.group_id,
            'unit', p_input.unit,
            'status', 'core_managed',
            'draft', p_input.draft,
            'sellable', p_input.sellable,
            'stock_mode', p_input.stock_mode,
            'cost_price', p_input.cost_price,
            'tax', p_input.tax,
            'measure_name', p_input.measure_name,
            'version', v_version
        );
        v_audit_id := audit.append_change(
            p_user_id => p_user_id,
            p_action => v_action,
            p_entity_schema => 'core',
            p_entity_table => 'catalog_items',
            p_entity_key => p_input.cat,
            p_reason => p_input.audit_reason,
            p_old_value => v_old_value,
            p_new_value => v_new_value
        );
    ELSE
        v_new_value := jsonb_build_object(
            'cat', p_input.cat,
            'point_id', p_input.point_id,
            'channel', p_input.channel::text,
            'price', p_input.price,
            'source', p_input.price_source,
            'reason', p_input.price_reason
        );
        v_audit_id := audit.append_change(
            p_user_id => p_user_id,
            p_action => 'price',
            p_entity_schema => 'pricing',
            p_entity_table => 'sale_prices',
            p_entity_key => p_input.cat,
            p_reason => p_input.audit_reason,
            p_old_value => NULL,
            p_new_value => v_new_value
        );
    END IF;

    -- Черновик намеренно не попадает в очередь исходящих операций.
    IF v_draft THEN
        v_outbox_id := NULL;
    ELSE
        IF v_mode = 'card_and_price' THEN
            -- Полный актуальный снимок карточки и цены после записи.
            v_outbox_payload := jsonb_build_object(
                'action', 'create_or_replace',
                'cat', p_input.cat,
                'name', btrim(p_input.name),
                'type', p_input.type,
                'group_id', p_input.group_id,
                'unit', p_input.unit,
                'status', 'core_managed',
                'draft', p_input.draft,
                'sellable', p_input.sellable,
                'stock_mode', p_input.stock_mode,
                'cost_price', p_input.cost_price,
                'tax', p_input.tax,
                'measure_name', p_input.measure_name,
                'version', v_version,
                'point_id', p_input.point_id,
                'channel', p_input.channel::text,
                'price', p_input.price
            );
        ELSE
            v_outbox_payload := p_input.outbox_payload;
        END IF;

        v_outbox_id := integration.enqueue_outbox(
            p_user_id => p_user_id,
            p_cat => p_input.cat,
            p_point_id => p_input.point_id,
            p_store_id => p_input.outbox_store_id,
            p_change_type => p_input.outbox_change_type,
            p_payload => v_outbox_payload,
            p_payload_version => 1,
            p_idempotency_key => p_input.idempotency_key
        );
    END IF;

    -- Журнал пишется последним: ключ помнит операцию и для черновика.
    INSERT INTO integration.outbox_action_keys (
        idempotency_key, cat, outbox_id
    ) VALUES (
        p_input.idempotency_key, p_input.cat, v_outbox_id
    )
    ON CONFLICT ON CONSTRAINT outbox_action_keys_pkey DO NOTHING;

    RETURN QUERY SELECT v_version, v_price_id, v_audit_id, v_outbox_id;
END;
$function$;
"""


CREATE_ORCHESTRATOR_V13 = """
CREATE OR REPLACE FUNCTION core.save_catalog_change(
    p_input core.catalog_change_input,
    p_user_id bigint
) RETURNS TABLE (
    item_version integer,
    price_id bigint,
    audit_id bigint,
    outbox_id uuid
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_mode text;
    v_action text;
    v_draft boolean;
    v_version integer;
    v_price_id bigint;
    v_audit_id bigint;
    v_outbox_id uuid;
    v_outbox_payload jsonb;
    v_old_value jsonb;
    v_new_value jsonb;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'core.save_catalog_change may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_input IS NULL THEN
        RAISE EXCEPTION 'input must be provided' USING ERRCODE = '22023';
    END IF;

    v_mode := p_input.operation_mode;
    IF v_mode IS NULL OR v_mode NOT IN ('card_and_price', 'price_only') THEN
        RAISE EXCEPTION 'operation_mode must be card_and_price or price_only'
            USING ERRCODE = '22023';
    END IF;
    IF p_input.cat IS NULL OR btrim(p_input.cat) = '' THEN
        RAISE EXCEPTION 'cat must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_input.point_id IS NULL OR p_input.point_id <= 0 THEN
        RAISE EXCEPTION 'point_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_input.channel IS NULL THEN
        RAISE EXCEPTION 'channel must be provided' USING ERRCODE = '22023';
    END IF;
    IF p_input.price IS NULL OR p_input.price < 0 THEN
        RAISE EXCEPTION 'price must be non-negative' USING ERRCODE = '22023';
    END IF;
    IF p_input.price_source IS NULL OR btrim(p_input.price_source) = '' THEN
        RAISE EXCEPTION 'price source must not be empty'
            USING ERRCODE = '22023';
    END IF;

    v_draft := COALESCE(p_input.draft, false);
    IF NOT v_draft THEN
        IF p_input.outbox_change_type IS NULL
           OR btrim(p_input.outbox_change_type) = '' THEN
            RAISE EXCEPTION 'outbox change_type must not be empty'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.outbox_store_id IS NULL
           OR btrim(p_input.outbox_store_id) = '' THEN
            RAISE EXCEPTION 'outbox store_id must not be empty'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.idempotency_key IS NULL
           OR btrim(p_input.idempotency_key) = '' THEN
            RAISE EXCEPTION 'outbox idempotency_key must not be empty'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.outbox_payload IS NULL
           OR jsonb_typeof(p_input.outbox_payload) <> 'object' THEN
            RAISE EXCEPTION 'outbox payload must be a jsonb object'
                USING ERRCODE = '22023';
        END IF;
        IF v_mode = 'card_and_price'
           AND p_input.outbox_change_type <> 'create_or_replace' THEN
            RAISE EXCEPTION 'card_and_price requires create_or_replace change type'
                USING ERRCODE = '22023';
        END IF;
        IF v_mode = 'price_only'
           AND p_input.outbox_change_type <> 'patch_price' THEN
            RAISE EXCEPTION 'price_only requires patch_price change type'
                USING ERRCODE = '22023';
        END IF;

        PERFORM pg_advisory_xact_lock(
            hashtextextended(p_input.idempotency_key, 0)
        );

        v_outbox_id := integration.outbox_id_by_key(p_input.idempotency_key);
        IF v_outbox_id IS NOT NULL THEN
            RETURN QUERY SELECT NULL::integer, NULL::bigint, NULL::bigint,
                                v_outbox_id;
            RETURN;
        END IF;
    END IF;

    IF v_mode = 'card_and_price' THEN
        IF p_input.draft IS NULL OR p_input.sellable IS NULL THEN
            RAISE EXCEPTION 'draft and sellable must be provided'
                USING ERRCODE = '22023';
        END IF;
        IF p_input.expected_version IS NULL THEN
            v_action := 'create';
        ELSE
            IF p_input.expected_version <= 0 THEN
                RAISE EXCEPTION 'expected_version must be a positive integer'
                    USING ERRCODE = '22023';
            END IF;
            v_action := 'update';
            SELECT to_jsonb(ci) INTO v_old_value
              FROM core.catalog_items AS ci
             WHERE ci.cat = p_input.cat;
        END IF;

        v_version := core.save_catalog_item(
            p_user_id => p_user_id,
            p_action => v_action,
            p_cat => p_input.cat,
            p_name => p_input.name,
            p_type => p_input.type,
            p_group_id => p_input.group_id,
            p_unit => p_input.unit,
            p_draft => p_input.draft,
            p_sellable => p_input.sellable,
            p_stock_mode => p_input.stock_mode,
            p_cost_price => p_input.cost_price,
            p_tax => p_input.tax,
            p_measure_name => p_input.measure_name,
            p_expected_version => p_input.expected_version
        );
    END IF;

    v_price_id := pricing.append_sale_price(
        p_user_id => p_user_id,
        p_cat => p_input.cat,
        p_point_id => p_input.point_id,
        p_channel => p_input.channel,
        p_value => p_input.price,
        p_source => p_input.price_source,
        p_reason => p_input.price_reason
    );

    IF v_mode = 'card_and_price' THEN
        v_new_value := jsonb_build_object(
            'cat', p_input.cat,
            'name', btrim(p_input.name),
            'type', p_input.type,
            'group_id', p_input.group_id,
            'unit', p_input.unit,
            'status', 'core_managed',
            'draft', p_input.draft,
            'sellable', p_input.sellable,
            'stock_mode', p_input.stock_mode,
            'cost_price', p_input.cost_price,
            'tax', p_input.tax,
            'measure_name', p_input.measure_name,
            'version', v_version
        );
        v_audit_id := audit.append_change(
            p_user_id => p_user_id,
            p_action => v_action,
            p_entity_schema => 'core',
            p_entity_table => 'catalog_items',
            p_entity_key => p_input.cat,
            p_reason => p_input.audit_reason,
            p_old_value => v_old_value,
            p_new_value => v_new_value
        );
    ELSE
        v_new_value := jsonb_build_object(
            'cat', p_input.cat,
            'point_id', p_input.point_id,
            'channel', p_input.channel::text,
            'price', p_input.price,
            'source', p_input.price_source,
            'reason', p_input.price_reason
        );
        v_audit_id := audit.append_change(
            p_user_id => p_user_id,
            p_action => 'price',
            p_entity_schema => 'pricing',
            p_entity_table => 'sale_prices',
            p_entity_key => p_input.cat,
            p_reason => p_input.audit_reason,
            p_old_value => NULL,
            p_new_value => v_new_value
        );
    END IF;

    IF v_draft THEN
        v_outbox_id := NULL;
    ELSE
        IF v_mode = 'card_and_price' THEN
            v_outbox_payload := jsonb_build_object(
                'action', 'create_or_replace',
                'cat', p_input.cat,
                'name', btrim(p_input.name),
                'type', p_input.type,
                'group_id', p_input.group_id,
                'unit', p_input.unit,
                'status', 'core_managed',
                'draft', p_input.draft,
                'sellable', p_input.sellable,
                'stock_mode', p_input.stock_mode,
                'cost_price', p_input.cost_price,
                'tax', p_input.tax,
                'measure_name', p_input.measure_name,
                'version', v_version,
                'point_id', p_input.point_id,
                'channel', p_input.channel::text,
                'price', p_input.price
            );
        ELSE
            v_outbox_payload := p_input.outbox_payload;
        END IF;

        v_outbox_id := integration.enqueue_outbox(
            p_user_id => p_user_id,
            p_cat => p_input.cat,
            p_point_id => p_input.point_id,
            p_store_id => p_input.outbox_store_id,
            p_change_type => p_input.outbox_change_type,
            p_payload => v_outbox_payload,
            p_payload_version => 1,
            p_idempotency_key => p_input.idempotency_key
        );
    END IF;

    RETURN QUERY SELECT v_version, v_price_id, v_audit_id, v_outbox_id;
END;
$function$;
"""


def _replace_as_owner(
    create_sql: str,
    signature: str,
    schema: str,
    owner: str,
    grant_to: str | None,
) -> None:
    """Заменить функцию от имени её владельца, сохранив права."""
    op.execute(f"GRANT CREATE ON SCHEMA {schema} TO {owner}")
    op.execute(f"SET LOCAL ROLE {owner}")
    op.execute(create_sql)
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    if grant_to is not None:
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {grant_to}")
    op.execute("RESET ROLE")
    op.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {owner}")


def upgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "function"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "function"
        )

        # Журнал создаётся мигратором; индекс создаётся до смены владельца.
        op.execute(CREATE_JOURNAL)
        op.execute(
            "CREATE INDEX outbox_action_keys_cat_idx "
            f"ON {JOURNAL_TABLE} (cat)"
        )
        # Новому владельцу нужен временный CREATE на схему; после смены
        # владельца право отзывается, владение таблицей сохраняется.
        op.execute(f"GRANT CREATE ON SCHEMA integration TO {CORE_OWNER}")
        op.execute(f"ALTER TABLE {JOURNAL_TABLE} OWNER TO {CORE_OWNER}")
        op.execute(f"REVOKE CREATE ON SCHEMA integration FROM {CORE_OWNER}")

        # Права выдаёт уже новый владелец: ALTER OWNER сбрасывает прежний ACL.
        op.execute(f"SET LOCAL ROLE {CORE_OWNER}")
        op.execute(f"REVOKE ALL ON TABLE {JOURNAL_TABLE} FROM PUBLIC")
        op.execute(f"REVOKE ALL ON TABLE {JOURNAL_TABLE} FROM {API_ROLE}")
        # Мигратору нужно только чтение для сверки копии.
        op.execute(
            f"GRANT SELECT ON TABLE {JOURNAL_TABLE} TO {MIGRATOR_ROLE}"
        )
        op.execute("RESET ROLE")

        _replace_as_owner(
            CREATE_ORCHESTRATOR_V14,
            ORCHESTRATOR_SIGNATURE,
            "core",
            CORE_OWNER,
            API_ROLE,
        )


def downgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "function"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "function"
        )

        # Сначала вернуть оркестратор 0013, затем убрать таблицу.
        _replace_as_owner(
            CREATE_ORCHESTRATOR_V13,
            ORCHESTRATOR_SIGNATURE,
            "core",
            CORE_OWNER,
            API_ROLE,
        )
        op.execute(f"SET LOCAL ROLE {CORE_OWNER}")
        op.execute(f"DROP TABLE IF EXISTS {JOURNAL_TABLE}")
        op.execute("RESET ROLE")
