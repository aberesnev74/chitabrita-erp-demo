"""Создание карточки: сервис и форма.

Тесты без базы: сервис проверяется на поддельном движке `app_api`, который
запоминает SQL и связанные параметры. Проверяются сборка входа оркестратора,
черновик без очереди, проверки полей и идемпотентность повторной отправки.
Маршруты проверяются на поддельном движке и подменённых функциях чтения.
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
from sqlalchemy.exc import DBAPIError

from chitabrita_erp.app import create_app
from chitabrita_erp.auth.csrf import issue_csrf_token
from chitabrita_erp.catalog import routes, service
from chitabrita_erp.catalog.service import (
    CatalogDraft,
    catalog_code_for_form_key,
    create_catalog_item,
)
from chitabrita_erp.catalog.views import CatalogEditRow, CurrentPrice, GroupRow
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines

UNREACHABLE_URL = "postgresql+psycopg://dev:dev@127.0.0.1:1/none"
SESSION_TOKEN = "session-token"
CSRF_TOKEN = issue_csrf_token(SESSION_TOKEN)
POINT_ROW = {"id": 5, "code": "main", "name": "Основная точка", "is_active": True}


class _Orig:
    """Поддельная ошибка драйвера с кодом SQLSTATE."""

    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate


def _db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("statement", {}, _Orig(sqlstate))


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
    """Движок, отдающий заранее заданные ответы на каждую транзакцию."""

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
    """Движок `app_api`: маршруты читают через него группы и карточки."""

    @contextmanager
    def connect(self) -> Iterator[object]:
        yield object()


def _point_result() -> FakeResult:
    return FakeResult(rows=[POINT_ROW])


def _ok_result() -> FakeResult:
    return FakeResult(row=(1, 10, 20, "outbox-id"))


def _lookup_results(group_id: int | None = 2) -> list[object]:
    """Ответы на чтение точки и, если задана, проверку группы."""
    results: list[object] = [_point_result()]
    if group_id is not None:
        results.append(FakeResult(row=(1,)))
    return results


def _draft(**overrides: Any) -> CatalogDraft:
    values: dict[str, Any] = {
        "name": "Хлеб новый",
        "group_id": 2,
        "unit": "шт",
        "price": Decimal("150.00"),
        "cost_price": Decimal("100.00"),
        "sellable": True,
        "type": "resale",
        "tax": "NONE",
        "measure_name": "шт",
    }
    values.update(overrides)
    return CatalogDraft(**values)


def _payload_from(engine: FakeEngine) -> dict[str, Any]:
    """Разобрать JSON, переданный оркестратору."""
    for statement, params in engine.calls:
        if "core.save_catalog_change" in statement:
            return json.loads(params["payload"])
    raise AssertionError("orchestrator was not called")


# --- Сервис -----------------------------------------------------------------


def test_form_key_cat_is_stable_and_prefixed() -> None:
    first = catalog_code_for_form_key("form-key")
    second = catalog_code_for_form_key("form-key")

    assert first == second
    assert first.startswith("CAT-")
    assert len(first) == len("CAT-") + 12
    assert catalog_code_for_form_key("other-key") != first


def test_create_calls_orchestrator_with_full_payload() -> None:
    engine = FakeEngine([[*_lookup_results(2), _ok_result()]])

    cat = create_catalog_item(engine, _draft(), 7, form_key="form-key")

    assert cat == catalog_code_for_form_key("form-key")
    assert engine.committed == 1
    assert any("core.save_catalog_change" in sql for sql, _ in engine.calls)
    payload = _payload_from(engine)
    assert payload["operation_mode"] == "card_and_price"
    assert payload["cat"] == cat
    assert payload["name"] == "Хлеб новый"
    assert payload["group_id"] == 2
    assert payload["unit"] == "шт"
    assert payload["type"] == "resale"
    assert payload["tax"] == "NONE"
    assert payload["measure_name"] == "шт"
    assert payload["draft"] is False
    assert payload["sellable"] is True
    assert payload["stock_mode"] == "non_stock"
    assert payload["cost_price"] == "100.00"
    assert payload["price"] == "150.00"
    assert payload["expected_version"] is None
    assert payload["point_id"] == 5
    assert payload["channel"] == "касса"
    assert payload["outbox_change_type"] == "create_or_replace"
    assert payload["outbox_store_id"] == "local"
    # Ключ идемпотентности — nonce формы, а не версия и не содержимое.
    assert payload["idempotency_key"] == f"card:{cat}:form-key"


def test_create_without_cost_price_is_draft_and_skips_outbox() -> None:
    engine = FakeEngine([[*_lookup_results(2), _ok_result()]])

    create_catalog_item(engine, _draft(cost_price=None), 7, form_key="draft-key")

    payload = _payload_from(engine)
    assert payload["draft"] is True
    # Ключ нужен и черновику: журнал закрывает повтор формы без очереди.
    assert payload["idempotency_key"].endswith(":draft-key")
    assert "outbox_change_type" not in payload
    assert "outbox_store_id" not in payload
    assert "outbox_payload" not in payload


def test_create_without_group_is_draft() -> None:
    engine = FakeEngine([[*_lookup_results(None), _ok_result()]])

    create_catalog_item(engine, _draft(group_id=None), 7, form_key="draft-key-2")

    assert _payload_from(engine)["draft"] is True


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "   "}, "Название"),
        ({"unit": " "}, "Единица"),
        ({"type": "unknown"}, "Тип"),
        ({"price": Decimal("-1")}, "Продажная цена"),
        ({"cost_price": Decimal("-1")}, "Закупочная цена"),
        ({"group_id": 0}, "Группа"),
    ],
)
def test_create_rejects_invalid_fields(
    overrides: dict[str, Any], message: str
) -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match=message):
        create_catalog_item(engine, _draft(**overrides), 7, form_key="bad")

    assert engine.begins == 0


def test_create_rejects_non_finite_price() -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match="Продажная цена"):
        create_catalog_item(
            engine, _draft(price=Decimal("Infinity")), 7, form_key="bad"
        )


def test_double_submit_same_form_key_returns_same_cat_once() -> None:
    engine = FakeEngine(
        [
            [*_lookup_results(2), _ok_result()],
            [*_lookup_results(2), _db_error(service.SQLSTATE_UNIQUE_VIOLATION)],
        ],
        connect_result_sets=[[FakeResult(rows=[{"user_id": 7}])]],
    )

    first = create_catalog_item(engine, _draft(), 7, form_key="same-form")
    second = create_catalog_item(engine, _draft(), 7, form_key="same-form")

    assert first == second
    assert engine.committed == 1
    assert engine.rolled_back == 1
    assert "audit.change_history" in engine.connect_calls[0][0]


def test_double_submit_from_other_user_is_rejected() -> None:
    engine = FakeEngine(
        [
            [*_lookup_results(2), _ok_result()],
            [*_lookup_results(2), _db_error(service.SQLSTATE_UNIQUE_VIOLATION)],
        ],
        connect_result_sets=[[FakeResult(rows=[{"user_id": 99}])]],
    )

    create_catalog_item(engine, _draft(), 7, form_key="same-form")
    with pytest.raises(ValueError, match="занят"):
        create_catalog_item(engine, _draft(), 7, form_key="same-form")


def test_create_rejects_unknown_group_before_orchestrator() -> None:
    engine = FakeEngine([[_point_result(), FakeResult()]])

    with pytest.raises(ValueError, match="Группа"):
        create_catalog_item(engine, _draft(), 7, form_key="bad-group")

    assert all("save_catalog_change" not in sql for sql, _ in engine.calls)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": "я" * 256}, "Название"),
        ({"unit": "я" * 33}, "Единица"),
        ({"tax": "я" * 65}, "Налог"),
        ({"measure_name": "я" * 65}, "Единица в чеке"),
    ],
)
def test_create_rejects_too_long_fields(
    overrides: dict[str, Any], message: str
) -> None:
    engine = FakeEngine([])

    with pytest.raises(ValueError, match=message):
        create_catalog_item(engine, _draft(**overrides), 7, form_key="long")

    assert engine.begins == 0


def test_create_without_form_key_uses_generated_cat() -> None:
    engine = FakeEngine([[*_lookup_results(2), _ok_result()]])

    cat = create_catalog_item(engine, _draft(), 7)

    assert cat.startswith("CAT-")
    assert cat != catalog_code_for_form_key("")


# --- Маршруты ---------------------------------------------------------------


def _app_with(api_engine: object | None, follow_redirects: bool = False) -> TestClient:
    settings = AppSettings(
        database_url_app_access=UNREACHABLE_URL,
        database_url_app_audit=UNREACHABLE_URL,
        session_secret="x" * 32,
    )
    access = create_engine(UNREACHABLE_URL)
    engines = AppEngines(access=access, audit=access)
    app = create_app(settings, engines, api_engine=api_engine)  # type: ignore[arg-type]
    return TestClient(app, follow_redirects=follow_redirects)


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
        GroupRow(id=2, code="bread", name="Хлеб", parent_id=None, is_active=True)
    ]


def test_new_form_requires_login() -> None:
    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/new")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_new_form_renders_mobile_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/new")

    assert response.status_code == 200
    assert 'name="viewport"' in response.text
    assert 'name="form_key"' in response.text
    assert 'name="name"' in response.text
    assert 'name="cost_price"' in response.text
    assert "черновик" in response.text.lower()


def test_new_form_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog/new")

    assert response.status_code == 403
    assert "cost_price" not in response.text


def test_create_post_forbidden_without_manager_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch, allowed=False)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog", data={"csrf_token": CSRF_TOKEN, "name": "Хлеб"}
        )

    assert response.status_code == 403


def test_create_requires_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)

    with _app_with(DummyApiEngine()) as client:
        response = client.post("/catalog", data={"name": "Хлеб"})

    assert response.status_code == 403


def test_create_redirects_to_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    _login(monkeypatch)
    captured: dict[str, Any] = {}

    def fake_create(api_engine: object, payload: CatalogDraft, user_id: int, **kwargs: Any) -> str:
        captured["payload"] = payload
        captured["user_id"] = user_id
        captured["form_key"] = kwargs.get("form_key")
        return "CAT-NEW"

    monkeypatch.setattr(routes, "create_catalog_item", fake_create)

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog",
            data={
                "csrf_token": CSRF_TOKEN,
                "form_key": "form-key",
                "name": "Хлеб",
                "group_id": "2",
                "unit": "шт",
                "price": "150,50",
                "cost_price": "100",
                "sellable": "1",
                "type": "resale",
                "tax": "NONE",
                "measure_name": "шт",
            },
        )

    assert response.status_code == 303
    assert response.headers["location"] == "/catalog/CAT-NEW/edit?saved=1"
    payload = captured["payload"]
    assert isinstance(payload, CatalogDraft)
    assert payload.price == Decimal("150.50")
    assert payload.cost_price == Decimal("100")
    assert payload.sellable is True
    assert captured["user_id"] == 7
    assert captured["form_key"] == "form-key"


def test_create_validation_error_rerenders_with_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(routes, "_load_groups", lambda engine: _groups())

    with _app_with(DummyApiEngine()) as client:
        response = client.post(
            "/catalog",
            data={
                "csrf_token": CSRF_TOKEN,
                "form_key": "form-key",
                "name": "Хлеб",
                "unit": "шт",
                "price": "",
            },
        )

    assert response.status_code == 400
    assert "Продажная цена" in response.text


def test_create_draft_shows_status_after_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login(monkeypatch)
    monkeypatch.setattr(
        routes, "create_catalog_item", lambda *args, **kwargs: "CAT-DRAFT"
    )
    monkeypatch.setattr(
        routes,
        "get_catalog_edit_item",
        lambda connection, cat: CatalogEditRow(
            cat="CAT-DRAFT",
            name="Хлеб",
            type="resale",
            group_id=None,
            unit="шт",
            status="core_managed",
            draft=True,
            sellable=True,
            stock_mode="non_stock",
            cost_price=None,
            tax=None,
            measure_name=None,
            version=1,
        ),
    )
    monkeypatch.setattr(routes, "list_groups", lambda connection: _groups())
    monkeypatch.setattr(
        routes, "first_active_point", lambda connection: SimpleNamespace(id=5)
    )
    monkeypatch.setattr(
        routes,
        "get_current_price",
        lambda connection, **kwargs: CurrentPrice(
            value=Decimal("150.00"), is_unusual=False
        ),
    )

    with _app_with(DummyApiEngine(), follow_redirects=True) as client:
        response = client.post(
            "/catalog",
            data={
                "csrf_token": CSRF_TOKEN,
                "form_key": "form-key",
                "name": "Хлеб",
                "unit": "шт",
                "price": "150",
            },
        )

    assert response.status_code == 200
    assert "черновик" in response.text.lower()
    assert "Сохранено." in response.text
