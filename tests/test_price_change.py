"""Смена цены: сервис, флаг необычной цены и форма.

Тесты без базы: поддельный движок `app_api` запоминает вход оркестратора.
Проверяются режим `price_only`, канал по умолчанию, отказ отрицательной
цены, пометка нулевой цены как необычной, отсутствие изменения продажи и
перевод кодов ошибок PostgreSQL. Маршруты проверяются на подменённых
функциях чтения и на том же гейте ролей, что у карточки.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.catalog import routes as catalog_routes
from chitabrita_erp.catalog.service import (
    ConfigurationError,
    ItemNotFound,
    ItemReadOnly,
)
from chitabrita_erp.catalog.views import CatalogEditRow, CurrentPrice
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines
from chitabrita_erp.pricing import routes as pricing_routes
from chitabrita_erp.pricing import service
from chitabrita_erp.pricing.service import (
    DEFAULT_CHANNEL,
    append_price,
    is_unusual_price,
)

UNREACHABLE_URL = "postgresql+psycopg://dev:dev@127.0.0.1:1/none"
SESSION_TOKEN = "session-token"
CSRF_TOKEN = issue_csrf_token(SESSION_TOKEN)
DEFAULT_CURRENT_PRICE = CurrentPrice(value=Decimal("150.00"), is_unusual=False)


class _Orig:
    """Поддельная ошибка драйвера с кодом SQLSTATE."""

    def __init__(self, sqlstate: str, message: str = "") -> None:
        self.sqlstate = sqlstate
        self.diag = SimpleNamespace(message_primary=message) if message else None


def _db_error(sqlstate: str, message: str = "") -> DBAPIError:
    return DBAPIError("statement", {}, _Orig(sqlstate, message))


class FakeMappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class FakeResult:
    def __init__(self, *, row: tuple[Any, ...] | None = None) -> None:
        self._row = row

    def one(self) -> tuple[Any, ...] | None:
        return self._row

    def first(self) -> tuple[Any, ...] | None:
        return self._row


class FakeConnection:
    def __init__(self, results: list[object]) -> None:
        self._results = list(results)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, statement: object, params: dict[str, Any] | None = None
    ) -> FakeResult:
        self.calls.append((str(statement), dict(params or {})))
        if not self._results:
            raise AssertionError("unexpected query")
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, FakeResult)
        return result


class FakeEngine:
    """Движок, отдающий заранее заданные ответы на каждую транзакцию."""

    def __init__(self, result_sets: list[list[object]]) -> None:
        self._result_sets = list(result_sets)
        self.begins = 0
        self.committed = 0
        self.rolled_back = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @contextmanager
    def begin(self) -> Iterator[FakeConnection]:
        self.begins += 1
        connection = FakeConnection(self._result_sets.pop(0))
        try:
            yield connection
        except Exception:
            self.rolled_back += 1
            self.calls.extend(connection.calls)
            raise
        else:
            self.committed += 1
            self.calls.extend(connection.calls)


class DummyApiEngine:
    @contextmanager
    def connect(self) -> Iterator[object]:
        yield object()


class FakeAccessEngine:
    def __init__(self, *, error: bool = False) -> None:
        self.error = error

    @contextmanager
    def connect(self) -> Iterator[object]:
        if self.error:
            raise SQLAlchemyError("access is unavailable")
        yield object()


class FakeEngines:
    def __init__(self, *, error: bool = False) -> None:
        self.access = FakeAccessEngine(error=error)
        self.audit = self.access


def _ok_result() -> FakeResult:
    return FakeResult(row=(None, 11, 21, "outbox-id"))


def _card_result(draft: bool = False) -> FakeResult:
    """Ответ чтения черновика карточки через представление `core.catalog_edit`."""
    return FakeResult(row=(draft,))


def _payload_from(engine: FakeEngine) -> dict[str, Any]:
    for statement, params in engine.calls:
        if "core.save_catalog_change" in statement:
            return json.loads(params["payload"])
    raise AssertionError("orchestrator was not called")


# --- Сервис -----------------------------------------------------------------


def test_default_channel_is_kassa() -> None:
    assert DEFAULT_CHANNEL == "касса"


def test_append_price_sends_price_only_payload() -> None:
    engine = FakeEngine([[_card_result(), _ok_result()]])

    append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("200.00"), 7)

    assert engine.committed == 1
    payload = _payload_from(engine)
    assert payload["operation_mode"] == "price_only"
    assert payload["cat"] == "CAT-1"
    assert payload["point_id"] == 5
    assert payload["channel"] == "касса"
    assert payload["price"] == "200.00"
    assert payload["price_source"]
    assert payload["outbox_change_type"] == "patch_price"
    assert payload["outbox_store_id"]
    assert payload["idempotency_key"]
    # Режим «только цена» не меняет карточку и продажу.
    assert "sellable" not in payload
    assert "expected_version" not in payload


def test_managed_card_price_change_queues_outbox() -> None:
    engine = FakeEngine([[_card_result(False), _ok_result()]])

    append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("200.00"), 7)

    payload = _payload_from(engine)
    assert payload["draft"] is False
    assert payload["outbox_change_type"] == "patch_price"
    assert payload["idempotency_key"]


def test_draft_card_price_change_does_not_queue_outbox() -> None:
    """Черновик: цена и аудит пишутся, запись очереди не создаётся."""
    engine = FakeEngine([[_card_result(True), _ok_result()]])

    append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("200.00"), 7)

    payload = _payload_from(engine)
    assert payload["draft"] is True
    assert "outbox_change_type" not in payload
    assert "outbox_store_id" not in payload
    assert "outbox_payload" not in payload
    # Ключ нужен и черновику: журнал закрывает повтор формы без очереди.
    assert payload["idempotency_key"].startswith("price:CAT-1:")


def test_negative_price_rejected_before_database() -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match="отрицательн"):
        append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("-1"), 7)

    assert engine.begins == 0


@pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal("Infinity")])
def test_non_finite_price_rejected(bad: Decimal) -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError):
        append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, bad, 7)

    assert engine.begins == 0


def test_unknown_channel_rejected_before_database() -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match="канал"):
        append_price(engine, "CAT-1", 5, "телефон", Decimal("10"), 7)

    assert engine.begins == 0


def test_zero_price_allowed_and_marked_unusual() -> None:
    engine = FakeEngine([[_card_result(), _ok_result()]])

    append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("0.00"), 7)

    assert engine.committed == 1
    payload = _payload_from(engine)
    assert payload["price"] == "0.00"
    assert "необычн" in (payload["price_reason"] or "").lower()
    # Продажа не запрещается: поле sellable в режим «только цена» не входит.
    assert "sellable" not in payload


def test_is_unusual_price_flags_only_zero() -> None:
    assert is_unusual_price(Decimal("0")) is True
    assert is_unusual_price(Decimal("0.00")) is True
    assert is_unusual_price(Decimal("0.01")) is False
    assert is_unusual_price(Decimal("150.00")) is False


def test_price_is_quantized_to_kopecks() -> None:
    engine = FakeEngine([[_card_result(), _ok_result()]])

    append_price(
        engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("200.556"), 7,
        form_key="quantized-form",
    )

    payload = _payload_from(engine)
    # Одно квантованное значение уходит в цену и аудит.
    assert payload["price"] == "200.56"
    # Ключ идемпотентности — nonce формы, значение цены в него не попадает.
    assert payload["idempotency_key"] == "price:CAT-1:quantized-form"


def test_rounding_to_zero_marks_unusual() -> None:
    engine = FakeEngine([[_card_result(), _ok_result()]])

    append_price(
        engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("0.004"), 7,
        form_key="rounded-form",
    )

    payload = _payload_from(engine)
    assert payload["price"] == "0.00"
    assert "необычн" in (payload["price_reason"] or "").lower()
    assert "zero price" in payload["audit_reason"].lower()
    assert payload["idempotency_key"] == "price:CAT-1:rounded-form"


def test_tiny_negative_rounds_to_zero_without_minus() -> None:
    engine = FakeEngine([[_card_result(), _ok_result()]])

    append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("-0.001"), 7)

    payload = _payload_from(engine)
    # «-0.00» после округления нормализуется в «0.00», отказ не срабатывает.
    assert payload["price"] == "0.00"
    assert "-0.00" not in payload["price"]
    assert "необычн" in (payload["price_reason"] or "").lower()


def test_legacy_price_change_raises_item_read_only() -> None:
    message = "catalog item CAT-LEGACY is legacy_imported; price is read-only"
    engine = FakeEngine([[_card_result(), _db_error(service.SQLSTATE_READ_ONLY, message)]])

    with pytest.raises(ItemReadOnly):
        append_price(engine, "CAT-LEGACY", 5, DEFAULT_CHANNEL, Decimal("10"), 7)

    assert engine.committed == 0
    assert engine.rolled_back == 1


def test_unknown_cat_raises_item_not_found() -> None:
    engine = FakeEngine([[_card_result(), _db_error(service.SQLSTATE_NOT_FOUND)]])

    with pytest.raises(ItemNotFound):
        append_price(engine, "CAT-MISSING", 5, DEFAULT_CHANNEL, Decimal("10"), 7)


def test_wrong_session_role_is_configuration_error() -> None:
    message = "core.save_catalog_change may only be called by app_api"
    engine = FakeEngine([[_card_result(), _db_error(service.SQLSTATE_READ_ONLY, message)]])

    with pytest.raises(ConfigurationError):
        append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("10"), 7)


def test_append_price_rejects_bad_user_and_cat() -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match="user_id"):
        append_price(engine, "CAT-1", 5, DEFAULT_CHANNEL, Decimal("10"), 0)
    with pytest.raises(ValueError, match="CAT"):
        append_price(engine, "  ", 5, DEFAULT_CHANNEL, Decimal("10"), 7)

    assert engine.begins == 0


# --- Маршруты ---------------------------------------------------------------


def _app_with(api_engine: object | None) -> TestClient:
    settings = AppSettings(
        database_url_app_access=UNREACHABLE_URL,
        database_url_app_audit=UNREACHABLE_URL,
        session_secret="x" * 32,
    )
    access = create_engine(UNREACHABLE_URL)
    engines = AppEngines(access=access, audit=access)
    app = create_app(settings, engines, api_engine=api_engine)  # type: ignore[arg-type]
    return TestClient(app, follow_redirects=False)


def _login(monkeypatch: pytest.MonkeyPatch, *, allowed: bool = True) -> None:
    monkeypatch.setattr(
        pricing_routes,
        "current_session",
        lambda request: (
            SESSION_TOKEN,
            SimpleNamespace(user_id=7, username="tester"),
        ),
    )
    # Гейт ролей — тот же, что у карточки: подменяется его проверка роли.
    monkeypatch.setattr(
        catalog_routes, "_card_role_allowed", lambda engines, user_id: allowed
    )


def _card_row(**overrides: Any) -> CatalogEditRow:
    values: dict[str, Any] = {
        "cat": "CAT-1",
        "name": "Хлеб",
        "type": "resale",
        "group_id": 3,
        "unit": "кг",
        "status": "core_managed",
        "draft": False,
        "sellable": True,
        "stock_mode": "non_stock",
        "cost_price": Decimal("100.00"),
        "tax": "NONE",
        "measure_name": "кг",
        "version": 1,
    }
    values.update(overrides)
    return CatalogEditRow(**values)


def _patch_views(
    monkeypatch: pytest.MonkeyPatch,
    *,
    row: CatalogEditRow | None,
    price: CurrentPrice | None = DEFAULT_CURRENT_PRICE,
) -> None:
    monkeypatch.setattr(
        pricing_routes, "get_catalog_edit_item", lambda connection, cat: row
    )
    monkeypatch.setattr(
        pricing_routes, "first_active_point", lambda connection: SimpleNamespace(id=5)
    )
    monkeypatch.setattr(
        pricing_routes, "get_current_price", lambda connection, **kwargs: price
    )


def test_price_page_requires_login() -> None:
    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/price")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_price_page_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)
    _patch_views(monkeypatch, row=_card_row())

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/price")

    assert response.status_code == 403
    # Цена не должна утекать неуполномоченному пользователю.
    assert "150.00" not in response.text


def test_price_post_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1/price",
            data={"csrf_token": CSRF_TOKEN, "price": "200"},
        )

    assert response.status_code == 403


def test_price_page_shows_current_price_and_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, row=_card_row())

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/price")

    assert response.status_code == 200
    assert "150.00" in response.text
    assert "Хлеб" in response.text
    # Признак необычной цены не показан для обычной цены.
    assert "необычн" not in response.text.lower()
    assert "data-unusual-price" not in response.text
    # Мобильная разметка наследуется от базового шаблона.
    assert 'name="viewport"' in response.text
    assert 'action="/catalog/CAT-1/price"' in response.text
    # Одноразовый nonce формы передаётся в скрытом поле.
    assert 'name="form_key"' in response.text


def test_price_page_zero_price_shows_unusual_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Нулевая цена из представления показывает заметное предупреждение."""
    _login(monkeypatch)
    _patch_views(
        monkeypatch,
        row=_card_row(),
        price=CurrentPrice(value=Decimal("0.00"), is_unusual=True),
    )

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/price")

    assert response.status_code == 200
    assert "необычн" in response.text.lower()
    # Признак виден без JS и помечен для чтения с экрана.
    assert 'data-unusual-price="1"' in response.text
    assert 'role="alert"' in response.text
    # Продажа не запрещается: предупреждение не меняет правило.
    assert "Продажа: разрешена" in response.text


def test_price_page_uses_view_flag_not_price_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ноль сам по себе не включает предупреждение: признак берётся из view."""
    _login(monkeypatch)
    _patch_views(
        monkeypatch,
        row=_card_row(),
        price=CurrentPrice(value=Decimal("0.00"), is_unusual=False),
    )

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/price")

    assert response.status_code == 200
    assert "0.00" in response.text
    assert "необычн" not in response.text.lower()
    assert "data-unusual-price" not in response.text


def test_price_page_unknown_cat_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, row=None)

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-MISSING/price")

    assert response.status_code == 404


def test_price_post_success_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(
        pricing_routes, "first_active_point", lambda connection: SimpleNamespace(id=5)
    )
    captured: dict[str, Any] = {}

    def fake_append(
        api_engine: object,
        cat: str,
        point_id: int,
        channel: str,
        value: Decimal,
        user_id: int,
        *,
        form_key: str | None = None,
    ) -> None:
        captured.update(
            cat=cat,
            point_id=point_id,
            channel=channel,
            value=value,
            user_id=user_id,
            form_key=form_key,
        )

    monkeypatch.setattr(pricing_routes, "append_price", fake_append)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1/price",
            data={
                "csrf_token": CSRF_TOKEN,
                "price": "200,50",
                "form_key": "price-form-1",
            },
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/catalog/CAT-1/price?saved=1"
    assert captured["cat"] == "CAT-1"
    assert captured["point_id"] == 5
    assert captured["channel"] == "касса"
    assert captured["value"] == Decimal("200.50")
    assert captured["user_id"] == 7
    # Маршрут передаёт nonce формы в сервис и в очередь.
    assert captured["form_key"] == "price-form-1"


def test_price_post_requires_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)

    with _app_with(DummyApiEngine()) as client:
        response = client.post("/catalog/CAT-1/price", data={"price": "200"})

    assert response.status_code == 403


def test_price_post_negative_rerenders_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, row=_card_row())

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1/price",
            data={
                "csrf_token": CSRF_TOKEN,
                "price": "-5",
                "form_key": "price-form-1",
            },
        )

    assert response.status_code == 400
    assert "отрицательн" in response.text.lower()


def test_price_post_missing_form_key_rerenders_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без nonce формы запись не выполняется: форма устарела."""
    _login(monkeypatch)
    _patch_views(monkeypatch, row=_card_row())

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1/price",
            data={"csrf_token": CSRF_TOKEN, "price": "200"},
        )

    assert response.status_code == 400
    assert "устарела" in response.text.lower()
    # Новый рендер снова содержит nonce для следующей попытки.
    assert 'name="form_key"' in response.text


def test_price_post_legacy_rerenders_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, row=_card_row(status="legacy_imported"))

    def read_only(*args: Any, **kwargs: Any) -> None:
        raise ItemReadOnly("CAT-1")

    monkeypatch.setattr(pricing_routes, "append_price", read_only)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1/price",
            data={
                "csrf_token": CSRF_TOKEN,
                "price": "200",
                "form_key": "price-form-1",
            },
        )

    assert response.status_code == 403
    assert "только для чтения" in response.text
