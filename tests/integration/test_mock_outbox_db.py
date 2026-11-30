"""Коалесценция очереди исходящих операций на живой тестовой базе.

Проверяются правила очереди первого среза:

- коалесцируются только необработанные операции одного CAT и совместимого
  типа изменения; отправленные (`sent`) не переписываются;
- два `patch_price` до отправки дают одну операцию с последним состоянием,
  история цен и аудит не теряются;
- незапущенное «создание» дополняется ценой до полного актуального снимка и
  не заменяется ценовым `price_only`;
- возврат к прежней цене A → B → A — новая операция: нового ключа достаточно,
  `23505` не возникает;
- повтор формы с тем же ключом не создаёт вторую операцию, в том числе после
  `sent`; повтор ничего не переписывает.

Запись идёт только через оркестратор `core.save_catalog_change` ролью
`app_api`; прямого DML в тестах нет. Единственное исключение — временная
выдача `EXECUTE` на `integration.enqueue_outbox` для проверки повтора ключа
после `sent`; она отзывается в `finally`.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from ops.scripts.import_slice_catalog import CatalogRow, import_catalog
from sqlalchemy import Engine, create_engine, text

from chitabrita_erp.catalog.service import (
    CatalogDraft,
    create_catalog_item,
    update_catalog_item,
)
from chitabrita_erp.config import BackupSettings, MigrationSettings, load_api_settings
from chitabrita_erp.db import create_api_engine, create_migration_engine
from chitabrita_erp.integration.outbox import OutboxPermissionError, enqueue
from chitabrita_erp.pricing.service import DEFAULT_CHANNEL, append_price

PROJECT_ROOT = Path(__file__).resolve().parents[2]

ENQUEUE_SIGNATURE = (
    "integration.enqueue_outbox("
    "bigint, text, bigint, text, text, jsonb, integer, text)"
)


def _alembic_config(engine: Engine) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    config.attributes["connection"] = engine
    return config


@pytest.fixture(scope="module")
def admin_engine(backup_settings: BackupSettings) -> Iterator[Engine]:
    engine = create_engine(backup_settings.backup_admin_database_url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def migrated(migration_settings: MigrationSettings) -> Iterator[Engine]:
    engine = create_migration_engine(migration_settings)
    config = _alembic_config(engine)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    try:
        yield engine
    finally:
        command.downgrade(config, "base")
        engine.dispose()


@pytest.fixture(scope="module")
def api_engine() -> Iterator[Engine]:
    engine = create_api_engine(load_api_settings())
    try:
        yield engine
    finally:
        engine.dispose()


def _clear_slice_data(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM integration.outbox_action_keys"))
        connection.execute(text("DELETE FROM integration.outbox"))
        connection.execute(text("DELETE FROM pricing.sale_prices"))
        connection.execute(text("DELETE FROM audit.change_log"))
        connection.execute(text("DELETE FROM core.catalog_items"))
        connection.execute(text("DELETE FROM core.item_groups"))
        connection.execute(text("DELETE FROM core.points"))


@pytest.fixture(autouse=True)
def clean_slice(admin_engine: Engine, migrated: Engine) -> Iterator[None]:
    _clear_slice_data(admin_engine)
    yield
    _clear_slice_data(admin_engine)


@pytest.fixture
def user_id(admin_engine: Engine) -> Iterator[int]:
    name = f"mock-outbox-{uuid4().hex[:10]}"
    with admin_engine.begin() as connection:
        created = connection.execute(
            text(
                "INSERT INTO access.users (name, password_hash) "
                "VALUES (:name, 'test-hash') RETURNING id"
            ),
            {"name": name},
        ).scalar_one()
    try:
        yield created
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text("DELETE FROM access.users WHERE id = :id"), {"id": created}
            )


@pytest.fixture
def point_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.points (code, name) "
                "VALUES ('mock-outbox-point', 'Тестовая точка') RETURNING id"
            )
        ).scalar_one()


@pytest.fixture
def group_id(admin_engine: Engine) -> int:
    with admin_engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO core.item_groups (code, name) "
                "VALUES ('mock-outbox-group', 'Группа') RETURNING id"
            )
        ).scalar_one()


def _draft(group_id: int) -> CatalogDraft:
    return CatalogDraft(
        name="Карточка очереди",
        group_id=group_id,
        unit="шт",
        price=Decimal("150.00"),
        cost_price=Decimal("100.00"),
        sellable=True,
        type="resale",
    )


def _create(api_engine: Engine, user_id: int, group_id: int) -> str:
    return create_catalog_item(
        api_engine,
        _draft(group_id),
        user_id,
        form_key=f"mock-outbox-{uuid4().hex[:10]}",
    )


def _append(
    api_engine: Engine,
    cat: str,
    point_id: int,
    value: str,
    user_id: int,
    *,
    form_key: str | None = None,
) -> None:
    append_price(
        api_engine,
        cat,
        point_id,
        DEFAULT_CHANNEL,
        Decimal(value),
        user_id,
        form_key=form_key,
    )


def _mark_sent(engine: Engine, cat: str) -> None:
    """Перевести все необработанные операции CAT в `sent`."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sent', finished_at = now() "
                "WHERE cat = :cat AND state <> 'sent'"
            ),
            {"cat": cat},
        )


def _outbox_rows(
    engine: Engine, cat: str
) -> list[tuple[str, str, str, str, str | None]]:
    """Строки очереди по CAT: состояние, тип, ключ, магазин, цена payload."""
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT state, change_type, idempotency_key, store_id, "
                "payload ->> 'price' "
                "FROM integration.outbox WHERE cat = :cat "
                "ORDER BY created_at, id"
            ),
            {"cat": cat},
        ).all()
    return [
        (str(row[0]), str(row[1]), str(row[2]), str(row[3]), row[4])
        for row in rows
    ]


def _outbox_payload(engine: Engine, cat: str) -> dict[str, object]:
    with engine.connect() as connection:
        raw = connection.execute(
            text(
                "SELECT payload::text FROM integration.outbox "
                "WHERE cat = :cat ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"cat": cat},
        ).scalar_one()
    return json.loads(raw)


def _audit_actions(engine: Engine, cat: str) -> list[str]:
    with engine.connect() as connection:
        return [
            str(row[0])
            for row in connection.execute(
                text(
                    "SELECT action FROM audit.change_log "
                    "WHERE entity_key = :cat ORDER BY id"
                ),
                {"cat": cat},
            ).all()
        ]


def _price_values(engine: Engine, cat: str) -> list[Decimal]:
    with engine.connect() as connection:
        return [
            Decimal(str(row[0]))
            for row in connection.execute(
                text(
                    "SELECT value FROM pricing.sale_prices "
                    "WHERE cat = :cat ORDER BY valid_from, id"
                ),
                {"cat": cat},
            ).all()
        ]


def test_two_price_only_coalesce_with_last_state_and_keep_history(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Два `patch_price` до отправки — одна операция, история не теряется."""
    cat = _create(api_engine, user_id, group_id)
    # Отправляем «создание», чтобы дальше работали только ценовые операции.
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="price-1")
    _append(api_engine, cat, point_id, "210.00", user_id, form_key="price-2")

    rows = _outbox_rows(admin_engine, cat)
    # Отправленное «создание» не переписывается; ценовые правки дают одну
    # необработанную операцию с последним состоянием.
    assert [row[0] for row in rows] == ["sent", "queued"]
    state, change_type, key, store_id, payload_price = rows[1]
    assert (state, change_type, store_id) == ("queued", "patch_price", "local")
    assert key == f"price:{cat}:price-2"
    assert payload_price == "210.00"
    # История цен и аудит не потеряны: создание и две смены цены.
    assert _audit_actions(admin_engine, cat) == ["create", "price", "price"]
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
        Decimal("210.00"),
    ]


def test_create_before_send_absorbs_price_into_full_snapshot(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Незапущенное «создание» дополняется ценой, а не заменяется патчем."""
    cat = _create(api_engine, user_id, group_id)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="price-before-send")

    rows = _outbox_rows(admin_engine, cat)
    assert len(rows) == 1
    state, change_type, key, _store_id, _payload_price = rows[0]
    assert state == "queued"
    # «Создание» несовместимо с заменой на `price_only`.
    assert change_type == "create_or_replace"
    assert key == f"price:{cat}:price-before-send"

    payload = _outbox_payload(admin_engine, cat)
    assert payload["action"] == "create_or_replace"
    # Полный актуальный снимок карточки и цены, а не только цена.
    assert payload["cat"] == cat
    assert payload["name"] == "Карточка очереди"
    assert payload["unit"] == "шт"
    assert payload["sellable"] is True
    assert payload["group_id"] == group_id
    assert payload["status"] == "core_managed"
    assert float(payload["price"]) == 200.0

    assert _audit_actions(admin_engine, cat) == ["create", "price"]
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]


def test_create_is_not_replaced_by_price_only(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Тип изменения остаётся «созданием» после ценовой правки до отправки."""
    cat = _create(api_engine, user_id, group_id)

    _append(api_engine, cat, point_id, "180.00", user_id, form_key="absorb-1")

    rows = _outbox_rows(admin_engine, cat)
    assert len(rows) == 1
    assert rows[0][1] == "create_or_replace"
    payload = _outbox_payload(admin_engine, cat)
    assert payload["action"] == "create_or_replace"
    assert payload["name"] == "Карточка очереди"


def test_return_to_previous_price_after_sent_does_not_violate_unique(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """A → B → A после отправки A: новая операция без `23505`."""
    cat = _create(api_engine, user_id, group_id)
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="a-first")
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "210.00", user_id, form_key="b")
    # Возврат к прежней цене — новое действие с новым ключом, не повтор старого.
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="a-second")

    rows = _outbox_rows(admin_engine, cat)
    # Первая A уже отправлена и не переписывается; вторая A — новая операция.
    assert len(rows) == 2
    assert rows[0][0] == "sent"
    assert rows[1][0] == "queued"
    assert rows[1][1] == "patch_price"
    assert rows[1][2] == f"price:{cat}:a-second"
    assert rows[1][4] == "200.00"
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
        Decimal("210.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price", "price", "price"]


def test_a_b_a_without_form_key_uses_fresh_keys(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Ключ не выводится из значения: A → B → A без формы не даёт `23505`."""
    cat = _create(api_engine, user_id, group_id)
    _append(api_engine, cat, point_id, "200.00", user_id)
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "210.00", user_id)
    _append(api_engine, cat, point_id, "200.00", user_id)

    rows = _outbox_rows(admin_engine, cat)
    assert len(rows) == 2
    assert rows[1][2].startswith(f"price:{cat}:")
    # Ключ не содержит значения цены.
    assert "200.00" not in rows[1][2]
    assert _price_values(admin_engine, cat)[-1] == Decimal("200.00")


def test_repeat_same_form_key_creates_one_operation(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Повторная отправка той же формы не создаёт вторую операцию и запись."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="same-form")
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="same-form")

    rows = _outbox_rows(admin_engine, cat)
    # Одна отправленная строка «создания» и одна ценовая операция.
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert rows[1][2] == f"price:{cat}:same-form"
    # Повтор ничего не дописал: одна цена и одна запись аудита о цене.
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price"]


def test_repeat_key_after_sent_returns_existing_without_duplicate(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Повтор ключа после `sent` возвращает строку, не падая на UNIQUE."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="sent-key")
    _mark_sent(admin_engine, cat)

    key = f"price:{cat}:sent-key"
    with admin_engine.connect() as connection:
        before = connection.execute(
            text(
                "SELECT payload::text, idempotency_key, updated_at "
                "FROM integration.outbox WHERE idempotency_key = :key"
            ),
            {"key": key},
        ).one()

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="sent-key")

    with admin_engine.connect() as connection:
        after = connection.execute(
            text(
                "SELECT payload::text, idempotency_key, updated_at "
                "FROM integration.outbox WHERE idempotency_key = :key"
            ),
            {"key": key},
        ).one()
    # Повтор не переписал ни payload, ни ключ, ни время обновления.
    assert after == before

    rows = _outbox_rows(admin_engine, cat)
    # Отправленная цена не переписана и дубль не создан: одна строка `sent-key`.
    assert [row[0] for row in rows] == ["sent", "sent"]
    assert [row[2] for row in rows if row[2] == f"price:{cat}:sent-key"] == [
        f"price:{cat}:sent-key"
    ]
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price"]


def test_enqueue_repeat_after_sent_is_idempotent(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Функция очереди сама возвращает существующую строку по ключу после `sent`."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    # Временно выдаём `app_api` право вызова, чтобы проверить саму функцию.
    with admin_engine.begin() as connection:
        connection.execute(
            text(f"GRANT EXECUTE ON FUNCTION {ENQUEUE_SIGNATURE} TO app_api")
        )
    try:
        enqueue(
            api_engine,
            cat,
            {"action": "patch_price", "cat": cat, "price": "200.00"},
            "direct-key-1",
            user_id=user_id,
        )
        _mark_sent(admin_engine, cat)
        enqueue(
            api_engine,
            cat,
            {"action": "patch_price", "cat": cat, "price": "200.00"},
            "direct-key-1",
            user_id=user_id,
        )
    finally:
        with admin_engine.begin() as connection:
            connection.execute(
                text(f"REVOKE EXECUTE ON FUNCTION {ENQUEUE_SIGNATURE} FROM app_api")
            )

    with admin_engine.connect() as connection:
        count = int(
            connection.execute(
                text(
                    "SELECT count(*) FROM integration.outbox "
                    "WHERE idempotency_key = 'direct-key-1'"
                )
            ).scalar_one()
        )
    # Ключ встречается ровно один раз: повтор после `sent` не создал дубль.
    assert count == 1


def test_three_renders_a_b_a_keep_history_and_coalesce(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """A → B → A разными рендерами — три действия без `23505`."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="render-a1")
    _append(api_engine, cat, point_id, "210.00", user_id, form_key="render-b")
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="render-a2")

    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
        Decimal("210.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price", "price", "price"]
    rows = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert rows[1][2] == f"price:{cat}:render-a2"
    assert rows[1][4] == "200.00"


def test_sending_row_is_not_coalesced_and_new_price_queues(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """`sending` уже обрабатывается: payload, ключ и время не меняются."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="inflight-1")

    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sending', updated_at = now() "
                "WHERE cat = :cat AND state = 'queued'"
            ),
            {"cat": cat},
        )

    def _snapshot(state: str) -> tuple[object, ...]:
        with admin_engine.connect() as connection:
            return tuple(
                connection.execute(
                    text(
                        "SELECT id, payload::text, idempotency_key, updated_at "
                        "FROM integration.outbox "
                        "WHERE cat = :cat AND state = :state"
                    ),
                    {"cat": cat, "state": state},
                ).one()
            )

    sent_before = _snapshot("sent")
    sending_before = _snapshot("sending")

    _append(api_engine, cat, point_id, "210.00", user_id, form_key="inflight-2")

    # Отправляемая и отправленная строки не переписаны.
    assert _snapshot("sent") == sent_before
    assert _snapshot("sending") == sending_before
    queued = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in queued] == ["sent", "sending", "queued"]
    assert queued[2][2] == f"price:{cat}:inflight-2"
    assert queued[2][4] == "210.00"
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
        Decimal("210.00"),
    ]


def test_concurrent_same_key_returns_existing_without_duplicate(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Двойной клик: два соединения с одним ключом не дают `23505` и дубля."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def attempt() -> None:
        barrier.wait(timeout=10)
        try:
            append_price(
                api_engine,
                cat,
                point_id,
                DEFAULT_CHANNEL,
                Decimal("200.00"),
                user_id,
                form_key="double-click",
            )
        except BaseException as error:  # noqa: BLE001 - тест собирает любую ошибку
            errors.append(error)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    # Одна новая цена и одна запись аудита, а не две.
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price"]
    rows = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert rows[1][2] == f"price:{cat}:double-click"


def test_late_repeat_of_superseded_key_is_noop(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """A → B → поздний повтор A: без новых цен, аудита и без отката B."""
    cat = _create(api_engine, user_id, group_id)
    _mark_sent(admin_engine, cat)

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="key-a")
    _append(api_engine, cat, point_id, "210.00", user_id, form_key="key-b")

    # Поздний повтор A: его ключ вытеснен из строки очереди, но сохранён
    # в журнале действий. Операция и payload остаются от B.
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="key-a")

    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
        Decimal("210.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price", "price"]
    rows = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert rows[1][2] == f"price:{cat}:key-b"
    assert rows[1][4] == "210.00"


def test_draft_price_form_repeat_is_idempotent(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Два POST формы цены черновика — одна цена, один аудит, без outbox."""
    draft = CatalogDraft(
        name="Черновик цены",
        group_id=group_id,
        unit="шт",
        price=Decimal("150.00"),
        cost_price=None,
        sellable=True,
        type="resale",
    )
    cat = create_catalog_item(
        api_engine, draft, user_id, form_key="draft-card-form"
    )

    _append(api_engine, cat, point_id, "200.00", user_id, form_key="draft-price")
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="draft-price")

    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "price"]
    assert _outbox_rows(admin_engine, cat) == []


def test_draft_card_form_repeat_writes_one_price(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Повтор формы черновика карточки не пишет вторую цену и аудит."""
    draft = CatalogDraft(
        name="Черновик карточки",
        group_id=group_id,
        unit="шт",
        price=Decimal("150.00"),
        cost_price=None,
        sellable=True,
        type="resale",
    )

    cat = create_catalog_item(
        api_engine, draft, user_id, form_key="draft-card-repeat"
    )
    again = create_catalog_item(
        api_engine, draft, user_id, form_key="draft-card-repeat"
    )

    assert again == cat
    assert _price_values(admin_engine, cat) == [Decimal("150.00")]
    assert _audit_actions(admin_engine, cat) == ["create"]
    assert _outbox_rows(admin_engine, cat) == []


def test_double_edit_form_creates_one_operation(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    """Двойная отправка формы правки — одна операция и один аудит."""
    cat = _create(api_engine, user_id, group_id)
    changed = CatalogDraft(
        name="Изменённая карточка",
        group_id=group_id,
        unit="кг",
        price=Decimal("200.00"),
        cost_price=Decimal("100.00"),
        sellable=True,
        type="resale",
    )

    update_catalog_item(
        api_engine, cat, changed, 1, user_id, form_key="edit-form-1"
    )
    # Повтор с той же версией и тем же ключом: журнал завершает работу до
    # проверки версии, конфликта нет и второй операции не появляется.
    update_catalog_item(
        api_engine, cat, changed, 1, user_id, form_key="edit-form-1"
    )

    with admin_engine.connect() as connection:
        version = connection.execute(
            text("SELECT version, name FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).one()
    assert version == (2, "Изменённая карточка")
    assert _price_values(admin_engine, cat) == [
        Decimal("150.00"),
        Decimal("200.00"),
    ]
    assert _audit_actions(admin_engine, cat) == ["create", "update"]
    rows = _outbox_rows(admin_engine, cat)
    assert len(rows) == 1
    assert rows[0][1] == "create_or_replace"
    assert rows[0][2] == f"card:{cat}:edit-form-1"
    assert rows[0][4] == "200.00"


def test_sent_and_error_states_and_coalescence_scope(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
    group_id: int,
) -> None:
    cat = _create(api_engine, user_id, group_id)
    _append(api_engine, cat, point_id, "200.00", user_id, form_key="sent-scope-1")

    # Обработанная операция выходит из частичного индекса: следующая создаёт
    # новую строку, а не перезаписывает обработанную.
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'sent', finished_at = now() "
                "WHERE cat = :cat"
            ),
            {"cat": cat},
        )
    _append(api_engine, cat, point_id, "210.00", user_id, form_key="sent-scope-2")

    rows = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert [row[2] for row in rows] == [
        f"price:{cat}:sent-scope-1",
        f"price:{cat}:sent-scope-2",
    ]

    # Состояние `error` тоже необработано: следующая смена цены его обновляет.
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE integration.outbox SET state = 'error', error_message = 'x' "
                "WHERE cat = :cat AND state = 'queued'"
            ),
            {"cat": cat},
        )
    assert [row[0] for row in _outbox_rows(admin_engine, cat)] == ["sent", "error"]

    _append(api_engine, cat, point_id, "220.00", user_id, form_key="sent-scope-3")

    rows = _outbox_rows(admin_engine, cat)
    assert [row[0] for row in rows] == ["sent", "queued"]
    assert rows[1][2] == f"price:{cat}:sent-scope-3"
    assert rows[1][4] == "220.00"


def test_standalone_enqueue_is_refused_for_app_api(
    api_engine: Engine,
    admin_engine: Engine,
    user_id: int,
    point_id: int,
) -> None:
    """fail-closed: `app_api` не может поставить операцию в очередь напрямую.

    CAT импортируется штатным импортёром снимка, поэтому он существует в
    `core.catalog_items`: отсутствие строки объясняется отказом в правах, а
    не нарушением внешнего ключа. Очередь пополняется только внутри
    `core.save_catalog_change`; отдельная команда — предмет Evotor-плана.
    """
    cat = "CAT-IMPORT-0001"
    import_catalog(
        admin_engine,
        [CatalogRow(cat, "Импортированная позиция", "Хлеб", "шт", "product")],
        [],
    )
    with admin_engine.connect() as connection:
        status = connection.execute(
            text("SELECT status FROM core.catalog_items WHERE cat = :cat"),
            {"cat": cat},
        ).scalar_one()
    assert status == "legacy_imported"

    with pytest.raises(OutboxPermissionError):
        enqueue(
            api_engine,
            cat,
            {"action": "patch_price", "cat": cat},
            "standalone-key-1",
            user_id=user_id,
        )

    with admin_engine.connect() as connection:
        rows = int(
            connection.execute(
                text("SELECT count(*) FROM integration.outbox WHERE cat = :cat"),
                {"cat": cat},
            ).scalar_one()
        )
    assert rows == 0
