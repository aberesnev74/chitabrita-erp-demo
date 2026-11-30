"""Семантика очереди исходящих операций: nonce, совместимость и повтор.

Ревизия меняет тела трёх функций и пересоздаёт частичный уникальный индекс
`integration.outbox`; столбцы и уникальность `idempotency_key` не меняются:

- `integration.outbox_id_by_key` — новая узкая функция чтения. Оркестратор
  вызывает её до записи карточки, цены и аудита: повтор того же ключа (в том
  числе после `sent`) возвращает существующую операцию и ничего не пишет.
- `integration.enqueue_outbox` — коалесценция только ещё не отправляемых
  операций одного CAT и совместимого типа изменения. `sending` уже
  обрабатывается, `sent` завершена: их payload не переписывается.
  `create_or_replace` не заменяется ценовым `patch_price`: цена дополняет
  снимок создания. Повтор ключа возвращает существующую строку. Параллельные
  вызовы одного ключа сериализуются advisory-блокировкой; гонка на UNIQUE
  перехватывается и возвращает найденный идентификатор.
- `core.save_catalog_change` — для `card_and_price` собирает полный актуальный
  снимок карточки и цены; для `price_only` передаёт ценовой патч. Повтор ключа
  завершает работу до записи карточки, цены и аудита.
- Частичный уникальный индекс «одна необработанная операция на CAT» пересоздан
  без `sending`: пока строка отправляется, новая операция может встать в
  `queued` и не переписывает отправляемую. Прежний индекс включал `sending`
  и не допускал такую пару.

Ключ идемпотентности формирует приложение из одноразового nonce формы, а не из
содержимого. Уникальность ключа по всей таблице сохраняется: повтор находится
до вставки/обновления и возвращает существующую строку.

Гранты не расширяются: `app_api` получает `EXECUTE` только на оркестратор;
`app_core_owner` — на внутренние функции, как и раньше.

Обратимость: `downgrade` возвращает тела `enqueue_outbox` и
`save_catalog_change` к редакции `0010`, удаляет `outbox_id_by_key` и
восстанавливает прежний индекс с `sending`. Если в очереди есть пара
`sending + queued` по одному CAT, откат намеренно отказывает: строгий индекс
нельзя вернуть без потери одной из строк. Тела редакции `0010` продублированы
здесь, чтобы откат не зависел от импорта миграций.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from chitabrita_erp.migration_ownership import ensure_can_set_role, membership_set_true

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MIGRATOR_ROLE = "erp_migrator"
API_ROLE = "app_api"
CORE_OWNER = "app_core_owner"
INTEGRATION_OWNER = "app_integration_owner"

OWNER_ROLES: tuple[str, ...] = (CORE_OWNER, INTEGRATION_OWNER)

ORCHESTRATOR_SIGNATURE = "core.save_catalog_change(core.catalog_change_input, bigint)"
ENQUEUE_SIGNATURE = (
    "integration.enqueue_outbox("
    "bigint, text, bigint, text, text, jsonb, integer, text)"
)
LOOKUP_SIGNATURE = "integration.outbox_id_by_key(text)"
OUTBOX_INDEX = "integration.outbox_one_unprocessed_per_cat_idx"

CREATE_LOOKUP = """
CREATE FUNCTION integration.outbox_id_by_key(p_idempotency_key text)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    v_id uuid;
BEGIN
    IF session_user <> 'app_api' THEN
        RAISE EXCEPTION 'integration.outbox_id_by_key may only be called by app_api'
            USING ERRCODE = '42501';
    END IF;
    IF p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'idempotency_key must not be empty'
            USING ERRCODE = '22023';
    END IF;

    SELECT id INTO v_id
      FROM integration.outbox
     WHERE idempotency_key = p_idempotency_key;

    RETURN v_id;
END;
$function$;
"""


# --- Редакция 0013: совместимая коалесценция и идемпотентный повтор ---------

CREATE_ENQUEUE_V2 = """
CREATE OR REPLACE FUNCTION integration.enqueue_outbox(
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
    v_existing_cat text;
    v_existing_change_type text;
    v_existing_payload jsonb;
    v_new_change_type text;
    v_new_payload jsonb;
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

    -- Один ключ — одна блокировка: параллельные повторы одной формы
    -- выполняются по очереди, второй видит уже созданную операцию.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_idempotency_key, 0));

    -- Повтор ключа: вернуть существующую операцию, ничего не переписывая.
    -- Это покрывает и `sent`: UNIQUE не срабатывает, дубль не создаётся.
    SELECT id, cat INTO v_id, v_existing_cat
      FROM integration.outbox
     WHERE idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_existing_cat <> p_cat THEN
            RAISE EXCEPTION 'idempotency_key already used for another CAT'
                USING ERRCODE = '23505';
        END IF;
        RETURN v_id;
    END IF;

    -- Коалесценция: только операции, которые ещё не отправляются.
    -- `sending` уже обрабатывается, `sent` завершена — их не переписываем.
    SELECT id, change_type, payload
      INTO v_id, v_existing_change_type, v_existing_payload
      FROM integration.outbox
     WHERE cat = p_cat
       AND state IN ('queued', 'error', 'unknown')
     ORDER BY created_at DESC, id
     LIMIT 1
     FOR UPDATE;

    BEGIN
    IF FOUND THEN
        IF v_existing_change_type = 'create_or_replace' THEN
            IF p_change_type = 'create_or_replace' THEN
                -- Новый полный снимок заменяет прежний полный снимок.
                v_new_change_type := 'create_or_replace';
                v_new_payload := p_payload;
            ELSE
                -- «Создание» несовместимо с заменой на ценовой патч:
                -- дополняем снимок цены, действие остаётся созданием.
                v_new_change_type := 'create_or_replace';
                v_new_payload := (v_existing_payload - 'action')
                                 || (p_payload - 'action');
                v_new_payload := jsonb_set(
                    v_new_payload,
                    '{action}',
                    to_jsonb('create_or_replace'::text),
                    true
                );
            END IF;
        ELSIF p_change_type = 'create_or_replace' THEN
            -- Более полный снимок совместим с ценовым патчем.
            v_new_change_type := 'create_or_replace';
            v_new_payload := p_payload;
        ELSE
            -- Один тип изменения: остаётся последнее состояние.
            v_new_change_type := p_change_type;
            v_new_payload := p_payload;
        END IF;

        UPDATE integration.outbox
           SET point_id = p_point_id,
               store_id = p_store_id,
               change_type = v_new_change_type,
               payload = v_new_payload,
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
    EXCEPTION WHEN unique_violation THEN
        -- Повтор того же ключа: вернуть существующую операцию как есть.
        SELECT id INTO v_id
          FROM integration.outbox
         WHERE idempotency_key = p_idempotency_key;
        IF v_id IS NOT NULL THEN
            RETURN v_id;
        END IF;

        -- Параллельная постановка другого действия по тому же CAT:
        -- дополняем уже созданную необработанную операцию своим payload.
        SELECT id, change_type, payload
          INTO v_id, v_existing_change_type, v_existing_payload
          FROM integration.outbox
         WHERE cat = p_cat
           AND state IN ('queued', 'error', 'unknown')
         ORDER BY created_at DESC, id
         LIMIT 1
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE;
        END IF;

        IF v_existing_change_type = 'create_or_replace' THEN
            IF p_change_type = 'create_or_replace' THEN
                v_new_change_type := 'create_or_replace';
                v_new_payload := p_payload;
            ELSE
                v_new_change_type := 'create_or_replace';
                v_new_payload := (v_existing_payload - 'action')
                                 || (p_payload - 'action');
                v_new_payload := jsonb_set(
                    v_new_payload,
                    '{action}',
                    to_jsonb('create_or_replace'::text),
                    true
                );
            END IF;
        ELSIF p_change_type = 'create_or_replace' THEN
            v_new_change_type := 'create_or_replace';
            v_new_payload := p_payload;
        ELSE
            v_new_change_type := p_change_type;
            v_new_payload := p_payload;
        END IF;

        UPDATE integration.outbox
           SET point_id = p_point_id,
               store_id = p_store_id,
               change_type = v_new_change_type,
               payload = v_new_payload,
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
    END;

    RETURN v_id;
END;
$function$;
"""


CREATE_ORCHESTRATOR_V2 = """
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

        -- Параллельные повторы одной формы выполняются по очереди: второй
        -- ждёт фиксации первого и видит уже созданную операцию.
        PERFORM pg_advisory_xact_lock(
            hashtextextended(p_input.idempotency_key, 0)
        );

        -- Повтор ключа: завершить до записи карточки, цены и аудита.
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

    RETURN QUERY SELECT v_version, v_price_id, v_audit_id, v_outbox_id;
END;
$function$;
"""


# --- Откат: тела редакции 0010 ---------------------------------------------

CREATE_ENQUEUE_V1 = """
CREATE OR REPLACE FUNCTION integration.enqueue_outbox(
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


CREATE_ORCHESTRATOR_V1 = """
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


def _replace_as_owner(
    create_sql: str,
    signature: str,
    schema: str,
    owner: str,
    grant_to: str | None,
) -> None:
    """Заменить функцию от имени её владельца, сохранив права.

    `CREATE` на схему выдаётся только на время шага и сразу отзывается.
    """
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

        # Новая функция чтения по ключу; владелец — схема интеграции.
        op.execute(f"GRANT CREATE ON SCHEMA integration TO {INTEGRATION_OWNER}")
        op.execute(f"SET LOCAL ROLE {INTEGRATION_OWNER}")
        op.execute(CREATE_LOOKUP)
        op.execute(f"REVOKE ALL ON FUNCTION {LOOKUP_SIGNATURE} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {LOOKUP_SIGNATURE} TO {CORE_OWNER}")
        op.execute("RESET ROLE")
        op.execute(f"REVOKE CREATE ON SCHEMA integration FROM {INTEGRATION_OWNER}")

        _replace_as_owner(
            CREATE_ENQUEUE_V2,
            ENQUEUE_SIGNATURE,
            "integration",
            INTEGRATION_OWNER,
            CORE_OWNER,
        )
        _replace_as_owner(
            CREATE_ORCHESTRATOR_V2,
            ORCHESTRATOR_SIGNATURE,
            "core",
            CORE_OWNER,
            API_ROLE,
        )

        # `sending` уже обрабатывается: строка не коалесцируется и не мешает
        # новой операции встать в `queued`. `sent` в индексе и не было.
        op.execute(f"DROP INDEX {OUTBOX_INDEX}")
        op.execute(
            "CREATE UNIQUE INDEX outbox_one_unprocessed_per_cat_idx "
            "ON integration.outbox (cat) "
            "WHERE state IN ('queued', 'error', 'unknown')"
        )


def downgrade() -> None:
    with membership_set_true(OWNER_ROLES, MIGRATOR_ROLE, "function"):
        ensure_can_set_role(
            op.get_bind(), OWNER_ROLES, MIGRATOR_ROLE, "function"
        )

        # Вернуть строгий индекс можно только без пары «sending + queued».
        op.execute(
            """
            DO $block$
            DECLARE
                v_conflicts bigint;
            BEGIN
                SELECT count(*) INTO v_conflicts
                  FROM (
                      SELECT cat
                        FROM integration.outbox
                       WHERE state IN ('queued', 'sending', 'error', 'unknown')
                       GROUP BY cat
                      HAVING count(*) > 1
                  ) AS conflicts;
                IF v_conflicts > 0 THEN
                    RAISE EXCEPTION
                        'downgrade refused: outbox has several unprocessed rows for one CAT';
                END IF;
            END;
            $block$;
            """
        )
        op.execute(f"DROP INDEX {OUTBOX_INDEX}")
        op.execute(
            "CREATE UNIQUE INDEX outbox_one_unprocessed_per_cat_idx "
            "ON integration.outbox (cat) "
            "WHERE state IN ('queued', 'sending', 'error', 'unknown')"
        )

        # Сначала вернуть тела 0010, затем убрать функцию, которой они не
        # пользуются.
        _replace_as_owner(
            CREATE_ENQUEUE_V1,
            ENQUEUE_SIGNATURE,
            "integration",
            INTEGRATION_OWNER,
            CORE_OWNER,
        )
        _replace_as_owner(
            CREATE_ORCHESTRATOR_V1,
            ORCHESTRATOR_SIGNATURE,
            "core",
            CORE_OWNER,
            API_ROLE,
        )
        op.execute(f"SET LOCAL ROLE {INTEGRATION_OWNER}")
        op.execute(f"DROP FUNCTION IF EXISTS {LOOKUP_SIGNATURE}")
        op.execute("RESET ROLE")
