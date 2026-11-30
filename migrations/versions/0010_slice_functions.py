"""SECURITY DEFINER-команды первого среза и оркестратор.

Пять функций пишут только в свою схему и проверяют вызывающего через
`session_user = 'app_api'`. `app_api` не получает прямых прав на таблицы:
запись идёт одной транзакцией через `core.save_catalog_change`, чтение —
через представления (следующая ревизия). `audit.change_log` наполняется
только внутри `audit.append_change`.

Оркестратор принимает один составной тип `core.catalog_change_input` и
`user_id`. Режим `card_and_price` создаёт или изменяет карточку и цену,
режим `price_only` меняет только цену. Отсутствие `expected_version` в
режиме `card_and_price` означает создание, наличие — изменение с проверкой
версии. Черновик (`draft = true`) намеренно не создаёт запись в очереди
исходящих операций: проект, Review Focus 5.

`p_user_id` приходит из аутентифицированной сессии приложения и проверяется
там; функция проверяет только положительный `bigint` и роль сессии. Это
граница доверия между приложением и базой.

Владение функциями передаётся owner-ролям без `LOGIN`. Передача владения
требует у `erp_migrator` временного `SET TRUE` на owner-роли и `CREATE` на
схему у нового владельца. `CREATE` выдаётся здесь и сразу отзывается;
рабочие owner-роли остаются без `CREATE`.

Членство `SET TRUE` поднимается только на время шага и возвращается в
`SET FALSE`:

- при наличии `BACKUP_ADMIN_DATABASE_URL` (локальный контур, тесты, CI) шаг
  выполняет административное подключение. Переменная используется только для
  переключения членства, нигде не печатается и не попадает в сообщения об
  ошибках; ошибка подключения подменяется фиксированным текстом. Перед
  подъёмом проверяется, не осталось ли `SET TRUE` от прошлого сбоя; после
  сброса проверка идёт на свежем подключении;
- без переменной (боевой запуск) шаг ожидает, что членство уже поднято
  сценарием `migrate.sh`, и проверяет это через `pg_has_role(..., 'SET')`.
  Возврат `SET FALSE` выполняет тот же сценарий. Это вход плана Deploy:
  `migrate.sh` обязан поднять членство до `alembic upgrade head` и вернуть
  после.

Без прав передачи владения миграция останавливается с явной ошибкой: молча
оставить функции у `erp_migrator` нельзя.

`pricing.append_sale_price` читает статус карточки в `core.catalog_items`,
поэтому `app_pricing_owner` получает узкий `SELECT` на эту таблицу. Это
единственное чтение через границу схемы: команда цены отклоняет
`legacy_imported` так же, как карточка, и будущий путь «только цена» не
сможет изменить цену устаревшей позиции.

Откат отказывается работать на заполненной базе, затем под временным
`SET TRUE` удаляет функции от имени их владельцев, отзывает узкий `SELECT` и
удаляет составной тип. На пустой базе следом `0001` удаляет схемы `CASCADE`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from chitabrita_erp.migration_ownership import ensure_can_set_role, membership_set_true

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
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

# Сигнатуры без имён параметров: по ним выдаются права, передаётся владение
# и удаляются функции. Порядок и типы должны совпадать с объявлением ниже.
SAVE_ITEM_SIGNATURE = (
    "core.save_catalog_item("
    "bigint, text, text, text, text, bigint, text, boolean, boolean, text, "
    "numeric, text, text, integer)"
)
ORCHESTRATOR_SIGNATURE = (
    "core.save_catalog_change(core.catalog_change_input, bigint)"
)
APPEND_PRICE_SIGNATURE = (
    "pricing.append_sale_price("
    "bigint, text, bigint, pricing.price_channel, numeric, text, text)"
)
APPEND_CHANGE_SIGNATURE = (
    "audit.append_change("
    "bigint, text, text, text, text, text, jsonb, jsonb)"
)
ENQUEUE_OUTBOX_SIGNATURE = (
    "integration.enqueue_outbox("
    "bigint, text, bigint, text, text, jsonb, integer, text)"
)


CREATE_INPUT_TYPE = """
CREATE TYPE core.catalog_change_input AS (
    operation_mode text,
    cat text,
    name text,
    "type" text,
    group_id bigint,
    unit text,
    draft boolean,
    sellable boolean,
    stock_mode text,
    cost_price numeric,
    tax text,
    measure_name text,
    expected_version integer,
    point_id bigint,
    channel pricing.price_channel,
    price numeric,
    price_source text,
    price_reason text,
    audit_reason text,
    outbox_change_type text,
    outbox_store_id text,
    outbox_payload jsonb,
    idempotency_key text
)
"""


CREATE_SAVE_ITEM = """
CREATE FUNCTION core.save_catalog_item(
    p_user_id bigint,
    p_action text,
    p_cat text,
    p_name text,
    p_type text,
    p_group_id bigint,
    p_unit text,
    p_draft boolean,
    p_sellable boolean,
    p_stock_mode text,
    p_cost_price numeric,
    p_tax text,
    p_measure_name text,
    p_expected_version integer
) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_version integer;
    v_status text;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'core.save_catalog_item may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_cat IS NULL OR btrim(p_cat) = '' OR char_length(p_cat) > 64 THEN
        RAISE EXCEPTION 'cat must be a non-empty value of at most 64 characters'
            USING ERRCODE = '22023';
    END IF;
    IF p_name IS NULL OR btrim(p_name) = '' OR char_length(p_name) > 255 THEN
        RAISE EXCEPTION 'name must be a non-empty value of at most 255 characters'
            USING ERRCODE = '22023';
    END IF;
    IF p_unit IS NULL OR btrim(p_unit) = '' THEN
        RAISE EXCEPTION 'unit must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_type IS NULL OR p_type NOT IN ('resale', 'produced', 'service') THEN
        RAISE EXCEPTION 'type must be one of resale, produced, service'
            USING ERRCODE = '22023';
    END IF;
    IF p_stock_mode IS NULL
       OR p_stock_mode NOT IN ('stocked', 'auto_output', 'non_stock') THEN
        RAISE EXCEPTION 'stock_mode must be one of stocked, auto_output, non_stock'
            USING ERRCODE = '22023';
    END IF;
    IF p_cost_price IS NOT NULL AND p_cost_price < 0 THEN
        RAISE EXCEPTION 'cost_price must be non-negative'
            USING ERRCODE = '22023';
    END IF;
    IF p_draft IS NULL OR p_sellable IS NULL THEN
        RAISE EXCEPTION 'draft and sellable must be provided'
            USING ERRCODE = '22023';
    END IF;

    IF p_action = 'create' THEN
        BEGIN
            INSERT INTO core.catalog_items (
                cat, name, type, group_id, unit, status, draft, sellable,
                stock_mode, cost_price, tax, measure_name, created_by, updated_by
            ) VALUES (
                p_cat, btrim(p_name), p_type, p_group_id, p_unit, 'core_managed',
                p_draft, p_sellable, p_stock_mode, p_cost_price, p_tax,
                p_measure_name, p_user_id, p_user_id
            )
            RETURNING version INTO v_version;
        EXCEPTION WHEN unique_violation THEN
            RAISE EXCEPTION 'catalog item % already exists', p_cat
                USING ERRCODE = '23505';
        END;
    ELSIF p_action = 'update' THEN
        IF p_expected_version IS NULL OR p_expected_version <= 0 THEN
            RAISE EXCEPTION 'expected_version must be a positive integer for update'
                USING ERRCODE = '22023';
        END IF;
        UPDATE core.catalog_items
           SET name = btrim(p_name),
               type = p_type,
               group_id = p_group_id,
               unit = p_unit,
               draft = p_draft,
               sellable = p_sellable,
               stock_mode = p_stock_mode,
               cost_price = p_cost_price,
               tax = p_tax,
               measure_name = p_measure_name,
               version = version + 1,
               updated_by = p_user_id,
               updated_at = clock_timestamp()
         WHERE cat = p_cat
           AND status = 'core_managed'
           AND version = p_expected_version
        RETURNING version INTO v_version;
        IF NOT FOUND THEN
            SELECT status INTO v_status
              FROM core.catalog_items
             WHERE cat = p_cat;
            IF v_status IS NULL THEN
                RAISE EXCEPTION 'catalog item % not found', p_cat
                    USING ERRCODE = 'P0002';
            ELSIF v_status = 'legacy_imported' THEN
                RAISE EXCEPTION 'catalog item % is legacy_imported and read-only', p_cat
                    USING ERRCODE = '42501';
            ELSE
                RAISE EXCEPTION 'catalog item % changed by another user; expected version %',
                    p_cat, p_expected_version
                    USING ERRCODE = '40001';
            END IF;
        END IF;
    ELSE
        RAISE EXCEPTION 'action must be create or update'
            USING ERRCODE = '22023';
    END IF;

    RETURN v_version;
END;
$function$;
"""


CREATE_APPEND_PRICE = """
CREATE FUNCTION pricing.append_sale_price(
    p_user_id bigint,
    p_cat text,
    p_point_id bigint,
    p_channel pricing.price_channel,
    p_value numeric,
    p_source text,
    p_reason text
) RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_id bigint;
    v_status text;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'pricing.append_sale_price may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_cat IS NULL OR btrim(p_cat) = '' THEN
        RAISE EXCEPTION 'cat must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_point_id IS NULL OR p_point_id <= 0 THEN
        RAISE EXCEPTION 'point_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_channel IS NULL THEN
        RAISE EXCEPTION 'channel must be provided' USING ERRCODE = '22023';
    END IF;
    IF p_value IS NULL OR p_value < 0 THEN
        RAISE EXCEPTION 'value must be non-negative' USING ERRCODE = '22023';
    END IF;
    IF p_source IS NULL OR btrim(p_source) = '' THEN
        RAISE EXCEPTION 'source must not be empty' USING ERRCODE = '22023';
    END IF;

    -- Тот же запрет, что и у карточки: цена устаревшей позиции не меняется.
    SELECT status INTO v_status
      FROM core.catalog_items
     WHERE cat = p_cat;
    IF v_status IS NULL THEN
        RAISE EXCEPTION 'catalog item % not found', p_cat
            USING ERRCODE = 'P0002';
    ELSIF v_status = 'legacy_imported' THEN
        RAISE EXCEPTION 'catalog item % is legacy_imported; price is read-only', p_cat
            USING ERRCODE = '42501';
    END IF;

    -- Новая цена закрывает действующую, история не стирается.
    UPDATE pricing.sale_prices
       SET valid_to = GREATEST(
               clock_timestamp(),
               valid_from + interval '1 microsecond'
           )
     WHERE cat = p_cat
       AND point_id = p_point_id
       AND channel = p_channel
       AND valid_to IS NULL;

    INSERT INTO pricing.sale_prices (
        cat, point_id, channel, value, valid_from, source, reason, created_by
    ) VALUES (
        p_cat, p_point_id, p_channel, p_value, clock_timestamp(), p_source,
        p_reason, p_user_id
    )
    RETURNING id INTO v_id;

    RETURN v_id;
END;
$function$;
"""


CREATE_APPEND_CHANGE = """
CREATE FUNCTION audit.append_change(
    p_user_id bigint,
    p_action text,
    p_entity_schema text,
    p_entity_table text,
    p_entity_key text,
    p_reason text,
    p_old_value jsonb,
    p_new_value jsonb
) RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_id bigint;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'audit.append_change may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_action IS NULL OR btrim(p_action) = ''
       OR char_length(p_action) > 64 THEN
        RAISE EXCEPTION 'action must be a non-empty value of at most 64 characters'
            USING ERRCODE = '22023';
    END IF;
    IF p_entity_schema IS NULL OR btrim(p_entity_schema) = '' THEN
        RAISE EXCEPTION 'entity_schema must not be empty'
            USING ERRCODE = '22023';
    END IF;
    IF p_entity_table IS NULL OR btrim(p_entity_table) = '' THEN
        RAISE EXCEPTION 'entity_table must not be empty'
            USING ERRCODE = '22023';
    END IF;
    IF p_entity_key IS NULL OR btrim(p_entity_key) = '' THEN
        RAISE EXCEPTION 'entity_key must not be empty'
            USING ERRCODE = '22023';
    END IF;
    IF p_reason IS NOT NULL AND char_length(p_reason) > 1000 THEN
        RAISE EXCEPTION 'reason must be at most 1000 characters'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO audit.change_log (
        user_id, action, entity_schema, entity_table, entity_key, reason,
        old_value, new_value
    ) VALUES (
        p_user_id, btrim(p_action), btrim(p_entity_schema), btrim(p_entity_table),
        btrim(p_entity_key), p_reason, p_old_value, p_new_value
    )
    RETURNING id INTO v_id;

    RETURN v_id;
END;
$function$;
"""


CREATE_ENQUEUE_OUTBOX = """
CREATE FUNCTION integration.enqueue_outbox(
    p_user_id bigint,
    p_cat text,
    p_point_id bigint,
    p_store_id text,
    p_change_type text,
    p_payload jsonb,
    p_payload_version integer,
    p_idempotency_key text
) RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_id uuid;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'integration.enqueue_outbox may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_user_id IS NULL OR p_user_id <= 0 THEN
        RAISE EXCEPTION 'user_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_cat IS NULL OR btrim(p_cat) = '' THEN
        RAISE EXCEPTION 'cat must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_point_id IS NULL OR p_point_id <= 0 THEN
        RAISE EXCEPTION 'point_id must be a positive bigint'
            USING ERRCODE = '22023';
    END IF;
    IF p_store_id IS NULL OR btrim(p_store_id) = '' THEN
        RAISE EXCEPTION 'store_id must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_change_type IS NULL OR btrim(p_change_type) = '' THEN
        RAISE EXCEPTION 'change_type must not be empty' USING ERRCODE = '22023';
    END IF;
    IF p_payload IS NULL OR jsonb_typeof(p_payload) <> 'object' THEN
        RAISE EXCEPTION 'payload must be a jsonb object' USING ERRCODE = '22023';
    END IF;
    IF p_payload_version IS NULL OR p_payload_version <= 0 THEN
        RAISE EXCEPTION 'payload_version must be a positive integer'
            USING ERRCODE = '22023';
    END IF;
    IF p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'idempotency_key must not be empty'
            USING ERRCODE = '22023';
    END IF;

    -- Коалесценция: не более одной необработанной операции на CAT.
    SELECT id INTO v_id
      FROM integration.outbox
     WHERE cat = p_cat
       AND state IN ('queued', 'sending', 'error', 'unknown')
     FOR UPDATE;

    IF FOUND THEN
        UPDATE integration.outbox
           SET point_id = p_point_id,
               store_id = p_store_id,
               change_type = p_change_type,
               payload = p_payload,
               payload_version = p_payload_version,
               idempotency_key = p_idempotency_key,
               state = 'queued',
               attempts = 0,
               next_attempt_at = clock_timestamp(),
               external_id = NULL,
               response_code = NULL,
               error_message = NULL,
               finished_at = NULL,
               updated_at = clock_timestamp(),
               created_by = p_user_id
         WHERE id = v_id;
    ELSE
        INSERT INTO integration.outbox (
            id, cat, point_id, store_id, change_type, payload, payload_version,
            idempotency_key, state, attempts, next_attempt_at, created_by
        ) VALUES (
            gen_random_uuid(), p_cat, p_point_id, p_store_id, p_change_type,
            p_payload, p_payload_version, p_idempotency_key, 'queued', 0,
            clock_timestamp(), p_user_id
        )
        RETURNING id INTO v_id;
    END IF;

    RETURN v_id;
END;
$function$;
"""


CREATE_ORCHESTRATOR = """
CREATE FUNCTION core.save_catalog_change(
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
        -- Единственный путь записи в журнал: внутренняя функция аудита.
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
        v_outbox_id := integration.enqueue_outbox(
            p_user_id => p_user_id,
            p_cat => p_input.cat,
            p_point_id => p_input.point_id,
            p_store_id => p_input.outbox_store_id,
            p_change_type => p_input.outbox_change_type,
            p_payload => p_input.outbox_payload,
            p_payload_version => 1,
            p_idempotency_key => p_input.idempotency_key
        );
    END IF;

    RETURN QUERY SELECT v_version, v_price_id, v_audit_id, v_outbox_id;
END;
$function$;
"""


def _count(schema: str, table: str, where: str = "") -> int:
    statement = f"SELECT count(*) FROM {schema}.{table}"
    if where:
        statement += " WHERE " + where
    return int(op.get_bind().execute(sa.text(statement)).scalar_one())


def _refuse_if_populated() -> None:
    """Не терять данные среза при откате."""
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
    create_sql: str,
    signature: str,
    schema: str,
    owner: str,
    *,
    app_api_execute: bool = False,
    core_execute: bool = False,
) -> None:
    """Создать функцию, выдать права доступа и передать владение.

    `CREATE` на схему выдаётся только на время шага и сразу отзывается.
    `REVOKE`/`GRANT` выполняются, пока функция ещё принадлежит мигратору:
    после передачи владения их делает только новый владелец.
    """
    op.execute(f"GRANT CREATE ON SCHEMA {schema} TO {owner}")
    op.execute(create_sql)
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    if app_api_execute:
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {API_ROLE}")
    if core_execute:
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {CORE_OWNER}")
    op.execute(f"ALTER FUNCTION {signature} OWNER TO {owner}")
    op.execute(f"REVOKE CREATE ON SCHEMA {schema} FROM {owner}")


def upgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "function"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "function"
        )

        op.execute(CREATE_INPUT_TYPE)
        op.execute("REVOKE ALL ON TYPE core.catalog_change_input FROM PUBLIC")
        op.execute(
            f"GRANT USAGE ON TYPE core.catalog_change_input TO {API_ROLE}"
        )
        op.execute(
            f"GRANT USAGE ON TYPE core.catalog_change_input TO {CORE_OWNER}"
        )
        # Узкое чтение `cat` и `status` для запрета цены у `legacy_imported`.
        op.execute(
            f"GRANT SELECT (cat, status) ON TABLE core.catalog_items "
            f"TO {PRICING_OWNER}"
        )

        # Три внутренние функции создаются до оркестратора.
        _create_and_own(
            CREATE_SAVE_ITEM,
            SAVE_ITEM_SIGNATURE,
            "core",
            CORE_OWNER,
        )
        _create_and_own(
            CREATE_APPEND_PRICE,
            APPEND_PRICE_SIGNATURE,
            "pricing",
            PRICING_OWNER,
            core_execute=True,
        )
        _create_and_own(
            CREATE_APPEND_CHANGE,
            APPEND_CHANGE_SIGNATURE,
            "audit",
            AUDIT_OWNER,
            core_execute=True,
        )
        _create_and_own(
            CREATE_ENQUEUE_OUTBOX,
            ENQUEUE_OUTBOX_SIGNATURE,
            "integration",
            INTEGRATION_OWNER,
            core_execute=True,
        )
        _create_and_own(
            CREATE_ORCHESTRATOR,
            ORCHESTRATOR_SIGNATURE,
            "core",
            CORE_OWNER,
            app_api_execute=True,
        )


def _drop_functions(schema: str, name: str) -> None:
    """Удалить функцию по имени без ссылки на тип аргумента.

    Сигнатура с `core.catalog_change_input` не разрешается, если тип уже
    отсутствует (например, база осталась в промежуточном состоянии). Поиск
    по `pg_proc` работает в любом случае; схема и имя — константы модуля.
    """
    op.execute(
        f"""
        DO $block$
        DECLARE
            v_signature text;
        BEGIN
            FOR v_signature IN
                SELECT format(
                    '%I.%I(%s)',
                    n.nspname,
                    p.proname,
                    pg_get_function_identity_arguments(p.oid)
                )
                  FROM pg_proc AS p
                  JOIN pg_namespace AS n ON n.oid = p.pronamespace
                 WHERE n.nspname = '{schema}'
                   AND p.proname = '{name}'
            LOOP
                EXECUTE 'DROP FUNCTION ' || v_signature;
            END LOOP;
        END;
        $block$;
        """
    )


def downgrade() -> None:
    _refuse_if_populated()
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "function"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "function"
        )
        for owner, schema, names in (
            (CORE_OWNER, "core", ("save_catalog_change", "save_catalog_item")),
            (PRICING_OWNER, "pricing", ("append_sale_price",)),
            (AUDIT_OWNER, "audit", ("append_change",)),
            (INTEGRATION_OWNER, "integration", ("enqueue_outbox",)),
        ):
            op.execute(f"SET LOCAL ROLE {owner}")
            for name in names:
                _drop_functions(schema, name)
            op.execute("RESET ROLE")

        # Права на тип исчезают вместе с типом; отдельный REVOKE не нужен.
        op.execute("DROP TYPE IF EXISTS core.catalog_change_input")
        op.execute(
            f"REVOKE SELECT (cat, status) ON TABLE core.catalog_items "
            f"FROM {PRICING_OWNER}"
        )
