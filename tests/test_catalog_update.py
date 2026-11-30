"""Изменение карточки: сервис, конфликт версий и форма.

Тесты без базы: поддельный движок `app_api` запоминает вход оркестратора;
коды ошибок PostgreSQL переводятся в `EditConflict`, `ItemReadOnly` и
`ItemNotFound`. Маршруты проверяются на подменённых функциях чтения.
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
from chitabrita_erp.catalog import routes, service
from chitabrita_erp.catalog.service import (
    CatalogDraft,
    ConfigurationError,
    EditConflict,
    ItemNotFound,
    ItemReadOnly,
    update_catalog_item,
)
from chitabrita_erp.catalog.views import CatalogEditRow, CurrentPrice, GroupRow
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines

UNREACHABLE_URL = "postgresql+psycopg://dev:dev@127.0.0.1:1/none"
SESSION_TOKEN = "session-token"
CSRF_TOKEN = issue_csrf_token(SESSION_TOKEN)
POINT_ROW = {"id": 5, "code": "main", "name": "Основная точка", "is_active": True}


class _Orig:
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
    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        row: tuple[Any, ...] | None = None,
    ) -> None:
        self._rows = rows or []
        self._row = row

    def mappings(self) -> FakeMappings:
        return FakeMappings(self._rows)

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
    def __init__(
        self,
        result_sets: list[list[object]],
        connect_result_sets: list[list[object]] | None = None,
    ) -> None:
        self._result_sets = list(result_sets)
        self._connect_result_sets = list(connect_result_sets or [])
        self.begins = 0
        self.committed = 0
        self.rolled_back = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connect_calls: list[tuple[str, dict[str, Any]]] = []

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

    @contextmanager
    def connect(self) -> Iterator[FakeConnection]:
        connection = FakeConnection(self._connect_result_sets.pop(0))
        yield connection
        self.connect_calls.extend(connection.calls)


class DummyApiEngine:
    @contextmanager
    def connect(self) -> Iterator[object]:
        yield object()


class FakeAccessEngine:
    """Подключение к `access`: либо отдаёт соединение, либо падает."""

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


def _point_result() -> FakeResult:
    return FakeResult(rows=[POINT_ROW])


def _ok_result() -> FakeResult:
    return FakeResult(row=(2, 11, 21, "outbox-id"))


def _lookup_results(group_id: int | None = 3) -> list[object]:
    """Ответы на чтение точки и, если задана, проверку группы."""
    results: list[object] = [_point_result()]
    if group_id is not None:
        results.append(FakeResult(row=(1,)))
    return results


def _draft(**overrides: Any) -> CatalogDraft:
    values: dict[str, Any] = {
        "name": "Хлеб изменённый",
        "group_id": 3,
        "unit": "кг",
        "price": Decimal("200.00"),
        "cost_price": Decimal("120.00"),
        "sellable": False,
        "type": "produced",
        "tax": "VAT20",
        "measure_name": "кг",
    }
    values.update(overrides)
    return CatalogDraft(**values)


def _payload_from(engine: FakeEngine) -> dict[str, Any]:
    for statement, params in engine.calls:
        if "core.save_catalog_change" in statement:
            return json.loads(params["payload"])
    raise AssertionError("orchestrator was not called")


# --- Сервис -----------------------------------------------------------------


def test_update_sends_every_allowed_field() -> None:
    engine = FakeEngine([[*_lookup_results(3), _ok_result()]])

    update_catalog_item(engine, "CAT-1", _draft(), 3, 7, form_key="edit-form")

    assert engine.committed == 1
    payload = _payload_from(engine)
    assert payload["operation_mode"] == "card_and_price"
    assert payload["cat"] == "CAT-1"
    assert payload["name"] == "Хлеб изменённый"
    assert payload["group_id"] == 3
    assert payload["unit"] == "кг"
    assert payload["type"] == "produced"
    assert payload["tax"] == "VAT20"
    assert payload["measure_name"] == "кг"
    assert payload["sellable"] is False
    assert payload["cost_price"] == "120.00"
    assert payload["price"] == "200.00"
    assert payload["expected_version"] == 3
    assert payload["draft"] is False
    assert payload["point_id"] == 5
    assert payload["channel"] == "касса"
    assert payload["idempotency_key"] == "card:CAT-1:edit-form"


def test_update_stale_version_raises_edit_conflict() -> None:
    engine = FakeEngine(
        [[*_lookup_results(3), _db_error(service.SQLSTATE_EDIT_CONFLICT)]]
    )

    with pytest.raises(EditConflict):
        update_catalog_item(engine, "CAT-1", _draft(), 1, 7)

    assert engine.committed == 0
    assert engine.rolled_back == 1


def test_update_legacy_raises_item_read_only() -> None:
    message = "catalog item CAT-LEGACY is legacy_imported and read-only"
    engine = FakeEngine(
        [[*_lookup_results(3), _db_error(service.SQLSTATE_READ_ONLY, message)]]
    )

    with pytest.raises(ItemReadOnly):
        update_catalog_item(engine, "CAT-LEGACY", _draft(), 1, 7)

    assert engine.committed == 0
    assert engine.rolled_back == 1


def test_wrong_session_role_is_configuration_error() -> None:
    message = "core.save_catalog_change may only be called by app_api"
    engine = FakeEngine(
        [[*_lookup_results(3), _db_error(service.SQLSTATE_READ_ONLY, message)]]
    )

    with pytest.raises(ConfigurationError):
        update_catalog_item(engine, "CAT-1", _draft(), 1, 7)


def test_update_unknown_cat_raises_item_not_found() -> None:
    engine = FakeEngine([[*_lookup_results(3), _db_error(service.SQLSTATE_NOT_FOUND)]])

    with pytest.raises(ItemNotFound):
        update_catalog_item(engine, "CAT-MISSING", _draft(), 1, 7)


def test_update_rejects_unknown_group() -> None:
    engine = FakeEngine([[_point_result(), FakeResult()]])

    with pytest.raises(ValueError, match="Группа"):
        update_catalog_item(engine, "CAT-1", _draft(), 1, 7)

    assert all("save_catalog_change" not in sql for sql, _ in engine.calls)


def test_update_rejects_bad_versions_and_empty_cat() -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match="Версия"):
        update_catalog_item(engine, "CAT-1", _draft(), 0, 7)
    with pytest.raises(ValueError, match="CAT"):
        update_catalog_item(engine, "  ", _draft(), 1, 7)

    assert engine.begins == 0


def test_update_to_draft_omits_outbox() -> None:
    engine = FakeEngine([[*_lookup_results(3), _ok_result()]])

    update_catalog_item(engine, "CAT-1", _draft(cost_price=None), 1, 7)

    payload = _payload_from(engine)
    assert payload["draft"] is True
    # Ключ нужен и черновику: журнал закрывает повтор формы без очереди.
    assert payload["idempotency_key"].startswith("card:CAT-1:")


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
        routes,
        "current_session",
        lambda request: (
            SESSION_TOKEN,
            SimpleNamespace(user_id=7, username="tester"),
        ),
    )
    monkeypatch.setattr(
        routes, "_card_role_allowed", lambda engines, user_id: allowed
    )


def _groups() -> list[GroupRow]:
    return [
        GroupRow(id=3, code="bread", name="Хлеб", parent_id=None, is_active=True)
    ]


def _edit_row(**overrides: Any) -> CatalogEditRow:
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
        "version": 3,
    }
    values.update(overrides)
    return CatalogEditRow(**values)


_DEFAULT_CURRENT_PRICE = CurrentPrice(
    value=Decimal("150.00"), is_unusual=False
)


def _patch_views(
    monkeypatch: pytest.MonkeyPatch,
    row: CatalogEditRow | None,
    *,
    price: CurrentPrice | None = _DEFAULT_CURRENT_PRICE,
) -> None:
    monkeypatch.setattr(routes, "get_catalog_edit_item", lambda connection, cat: row)
    monkeypatch.setattr(routes, "list_groups", lambda connection: _groups())
    monkeypatch.setattr(
        routes, "first_active_point", lambda connection: SimpleNamespace(id=5)
    )
    monkeypatch.setattr(
        routes, "get_current_price", lambda connection, **kwargs: price
    )


def test_edit_requires_login() -> None:
    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


@pytest.mark.parametrize("role", ["manager", "owner"])
def test_card_role_allowed_accepts_manager_and_owner(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setattr(
        routes,
        "user_has_role",
        lambda connection, user_id, name: name == role,
    )

    assert routes._card_role_allowed(FakeEngines(), 7) is True


def test_card_role_allowed_rejects_other_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        routes, "user_has_role", lambda connection, user_id, name: False
    )

    assert routes._card_role_allowed(FakeEngines(), 7) is False


def test_card_role_allowed_returns_none_when_access_unavailable() -> None:
    assert routes._card_role_allowed(FakeEngines(error=True), 7) is None


def test_edit_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 403
    assert "cost_price" not in response.text


def test_update_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1", data={"csrf_token": CSRF_TOKEN, "name": "Хлеб"}
        )

    assert response.status_code == 403


def test_edit_unavailable_when_role_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_card_role_allowed", lambda engines, user_id: None)

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 503


def test_edit_prefills_all_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, _edit_row())

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 200
    assert 'name="expected_version" value="3"' in response.text
    # Форма правки несёт одноразовый nonce для защиты от повтора.
    assert 'name="form_key"' in response.text
    assert 'value="Хлеб"' in response.text
    assert 'value="100.00"' in response.text
    assert 'value="150.00"' in response.text
    assert 'selected' in response.text
    assert 'checked' in response.text
    assert "Карточка CAT-1" in response.text
    # Обычная цена не показывает признак необычной.
    assert "необычн" not in response.text.lower()
    assert "data-unusual-price" not in response.text


def test_edit_shows_unusual_price_warning_for_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Карточка с действующей нулевой ценой показывает предупреждение."""
    _login(monkeypatch)
    _patch_views(
        monkeypatch,
        _edit_row(),
        price=CurrentPrice(value=Decimal("0.00"), is_unusual=True),
    )

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 200
    assert 'value="0.00"' in response.text
    assert "необычн" in response.text.lower()
    assert 'data-unusual-price="1"' in response.text
    # Продажа не запрещается: флажок остаётся доступным.
    assert 'name="sellable"' in response.text


def test_edit_unknown_cat_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, None)

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-MISSING/edit")

    assert response.status_code == 404


def test_edit_legacy_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    _patch_views(monkeypatch, _edit_row(status="legacy_imported"))

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/CAT-1/edit")

    assert response.status_code == 200
    assert "только для чтения" in response.text
    assert "Сохранить" not in response.text


def test_update_requires_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)

    with _app_with(DummyApiEngine()) as client:
        response = client.post("/catalog/CAT-1", data={"name": "Хлеб"})

    assert response.status_code == 403


def test_update_redirects_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    captured: dict[str, Any] = {}

    def fake_update(
        api_engine: object,
        cat: str,
        payload: CatalogDraft,
        expected_version: int,
        user_id: int,
        *,
        form_key: str | None = None,
    ) -> None:
        captured.update(
            cat=cat,
            payload=payload,
            expected_version=expected_version,
            user_id=user_id,
            form_key=form_key,
        )

    monkeypatch.setattr(routes, "update_catalog_item", fake_update)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "3",
                "form_key": "edit-form",
                "name": "Хлеб",
                "group_id": "3",
                "unit": "кг",
                "price": "200",
                "cost_price": "120",
                "sellable": "1",
                "type": "produced",
                "tax": "VAT20",
                "measure_name": "кг",
            },
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/catalog/CAT-1/edit?saved=1"
    assert captured["cat"] == "CAT-1"
    assert captured["expected_version"] == 3
    assert captured["user_id"] == 7
    # Маршрут передаёт nonce формы в сервис.
    assert captured["form_key"] == "edit-form"
    payload = captured["payload"]
    assert isinstance(payload, CatalogDraft)
    assert payload.name == "Хлеб"
    assert payload.type == "produced"
    assert payload.sellable is True
    assert payload.price == Decimal("200")


def test_update_stale_version_renders_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())
    monkeypatch.setattr(routes, "_load_price_unusual", lambda engine, cat: False)

    def conflict(*args: Any, **kwargs: Any) -> None:
        raise EditConflict("CAT-1")

    monkeypatch.setattr(routes, "update_catalog_item", conflict)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "1",
                "form_key": "edit-form",
                "name": "Хлеб",
                "group_id": "3",
                "unit": "кг",
                "price": "200",
            },
        )

    assert response.status_code == 409
    assert "изменил другой пользователь" in response.text


@pytest.mark.parametrize(
    ("error", "http_status", "message"),
    [
        (EditConflict("CAT-1"), 409, "изменил другой пользователь"),
        (ItemNotFound("CAT-1"), 404, "не найдена"),
    ],
)
def test_failed_group_lookup_does_not_mask_status(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    http_status: int,
    message: str,
) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: None)
    monkeypatch.setattr(routes, "_load_price_unusual", lambda engine, cat: False)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(routes, "update_catalog_item", fail)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "1",
                "form_key": "edit-form",
                "name": "Хлеб",
                "group_id": "3",
                "unit": "кг",
                "price": "200",
            },
        )

    assert response.status_code == http_status
    assert message in response.text


def test_update_validation_error_rerenders(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())
    monkeypatch.setattr(routes, "_load_price_unusual", lambda engine, cat: False)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "1",
                "form_key": "edit-form",
                "name": "Хлеб",
                "unit": "кг",
                "price": "",
            },
        )

    assert response.status_code == 400
    assert "Продажная цена" in response.text


def test_update_validation_error_keeps_unusual_price_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После ошибки валидации предупреждение о нулевой цене не исчезает."""
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())
    _patch_views(
        monkeypatch,
        _edit_row(),
        price=CurrentPrice(value=Decimal("0.00"), is_unusual=True),
    )

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "1",
                "form_key": "edit-form",
                "name": "Хлеб",
                "unit": "кг",
                "price": "",
            },
        )

    assert response.status_code == 400
    assert "Продажная цена" in response.text
    assert "необычн" in response.text.lower()
    assert 'data-unusual-price="1"' in response.text


def test_update_missing_form_key_rerenders_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без nonce формы правка не выполняется: форма устарела."""
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())
    monkeypatch.setattr(routes, "_load_price_unusual", lambda engine, cat: False)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog/CAT-1",
            data={
                "csrf_token": CSRF_TOKEN,
                "expected_version": "1",
                "name": "Хлеб",
                "unit": "кг",
                "price": "200",
            },
        )

    assert response.status_code == 400
    assert "устарела" in response.text.lower()
    # Новый рендер снова содержит nonce следующей попытки.
    assert 'name="form_key"' in response.text
