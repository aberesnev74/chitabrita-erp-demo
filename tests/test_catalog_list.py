"""Список каталога: поиск, фильтры, пагинация, пустой результат и шаблон.

Тесты без базы: чтение проверяется на поддельном соединении, которое
запоминает SQL и связанные параметры. Отдельно проверяется маршрут `GET
/catalog` на поддельном движке `app_api` и мобильная разметка шаблона.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.app import create_app
from chitabrita_erp.catalog import routes
from chitabrita_erp.catalog.views import (
    CatalogPage,
    CatalogRow,
    GroupRow,
    PointRow,
    list_catalog,
    list_groups,
    list_points,
)
from chitabrita_erp.config import AppSettings
from chitabrita_erp.db import AppEngines

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIRECTORY = PROJECT_ROOT / "src" / "chitabrita_erp" / "templates"
UNREACHABLE_URL = "postgresql+psycopg://dev:dev@127.0.0.1:1/none"


class FakeMappings:
    """Результат `.mappings()`: только `.all()`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class FakeResult:
    """Ответ соединения: либо скаляр, либо строки представления."""

    def __init__(
        self, *, scalar: int | None = None, rows: list[dict[str, Any]] | None = None
    ) -> None:
        self._scalar = scalar
        self._rows = rows or []

    def scalar_one(self) -> int | None:
        return self._scalar

    def mappings(self) -> FakeMappings:
        return FakeMappings(self._rows)


class FakeConnection:
    """Соединение, запоминающее запросы и отдающее заготовленные ответы."""

    def __init__(self, results: list[FakeResult]) -> None:
        self._results = list(results)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: object, params: dict[str, Any] | None = None) -> FakeResult:
        self.calls.append((str(statement), dict(params or {})))
        return self._results.pop(0)


def _catalog_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 1,
        "cat": "CAT-0001",
        "name": "Хлеб пшеничный",
        "type": "resale",
        "group_id": 2,
        "group_name": "Хлеб",
        "unit": "шт",
        "status": "legacy_imported",
        "draft": False,
        "sellable": True,
        "stock_mode": "non_stock",
        "tax": "NONE",
        "measure_name": "шт",
        "version": 1,
        "created_at": datetime(2026, 5, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 5, 2, tzinfo=UTC),
    }
    row.update(overrides)
    return row


def _catalog_item(**overrides: Any) -> CatalogRow:
    values: dict[str, Any] = {
        "id": 1,
        "cat": "CAT-0001",
        "name": "Хлеб пшеничный",
        "type": "resale",
        "group_id": 2,
        "group_name": "Хлеб",
        "unit": "шт",
        "status": "legacy_imported",
        "draft": False,
        "sellable": True,
        "stock_mode": "non_stock",
        "tax": "NONE",
        "measure_name": "шт",
        "version": 1,
        "created_at": datetime(2026, 5, 1, tzinfo=UTC),
        "updated_at": datetime(2026, 5, 2, tzinfo=UTC),
    }
    values.update(overrides)
    return CatalogRow(**values)


class DummyApiEngine:
    """Движок `app_api`: маршрут получает соединение, запросы подменены."""

    @contextmanager
    def connect(self) -> Iterator[object]:
        yield object()


class FailingApiEngine:
    """Движок `app_api`, который не может открыть соединение."""

    def connect(self) -> object:
        raise SQLAlchemyError("database is unavailable")


def test_search_by_name_uses_bound_parameter() -> None:
    connection = FakeConnection(
        [FakeResult(scalar=1), FakeResult(rows=[_catalog_row()])]
    )

    page = list_catalog(connection, search="  Хлеб  ")

    count_sql, count_params = connection.calls[0]
    assert "ILIKE" in count_sql
    assert "Хлеб" not in count_sql
    assert count_params["search"] == "%Хлеб%"
    assert page.items[0].cat == "CAT-0001"
    assert page.items[0].name == "Хлеб пшеничный"


def test_search_by_cat_uses_same_bound_parameter() -> None:
    connection = FakeConnection(
        [FakeResult(scalar=1), FakeResult(rows=[_catalog_row()])]
    )

    list_catalog(connection, search="CAT-0001")

    count_sql, count_params = connection.calls[0]
    assert "cat ILIKE :search" in count_sql
    assert count_params["search"] == "%CAT-0001%"


def test_search_escapes_like_wildcards() -> None:
    connection = FakeConnection([FakeResult(scalar=0)])

    list_catalog(connection, search="100%_")

    _, params = connection.calls[0]
    assert params["search"] == "%100\\%\\_%"
    assert "ESCAPE" in connection.calls[0][0]


def test_group_and_status_filters_are_bound_and_combined() -> None:
    connection = FakeConnection(
        [FakeResult(scalar=0)]
    )

    list_catalog(connection, group_id=7, status="core_managed")

    count_sql, params = connection.calls[0]
    assert "group_id = :group_id" in count_sql
    assert "status = :status" in count_sql
    assert params == {"group_id": 7, "status": "core_managed"}


def test_unknown_status_is_ignored() -> None:
    connection = FakeConnection([FakeResult(scalar=0)])

    list_catalog(connection, status="unknown")

    count_sql, params = connection.calls[0]
    assert "status = :status" not in count_sql
    assert params == {}


def test_empty_result_returns_first_page_without_item_query() -> None:
    connection = FakeConnection([FakeResult(scalar=0)])

    page = list_catalog(connection, search="нет такого", page=5)

    assert page.items == []
    assert page.total == 0
    assert page.page == 1
    assert page.total_pages == 1
    assert len(connection.calls) == 1


def test_pagination_uses_limit_and_offset() -> None:
    connection = FakeConnection(
        [FakeResult(scalar=120), FakeResult(rows=[_catalog_row()])]
    )

    page = list_catalog(connection, page=3, page_size=50)

    item_sql, item_params = connection.calls[1]
    assert "LIMIT :limit OFFSET :offset" in item_sql
    assert item_params["limit"] == 50
    assert item_params["offset"] == 100
    assert (page.page, page.total_pages) == (3, 3)
    assert page.has_prev is True
    assert page.has_next is False


def test_page_beyond_last_is_clamped() -> None:
    connection = FakeConnection(
        [FakeResult(scalar=120), FakeResult(rows=[_catalog_row()])]
    )

    page = list_catalog(connection, page=99, page_size=50)

    assert page.page == 3
    assert connection.calls[1][1]["offset"] == 100


def test_page_size_is_capped() -> None:
    connection = FakeConnection([FakeResult(scalar=0)])

    page = list_catalog(connection, page_size=10_000)

    assert page.page_size == 200


def test_list_groups_and_points_map_view_rows() -> None:
    groups_connection = FakeConnection(
        [
            FakeResult(
                rows=[
                    {
                        "id": 2,
                        "code": "bread",
                        "name": "Хлеб",
                        "parent_id": None,
                        "is_active": True,
                        "created_at": datetime(2026, 5, 1, tzinfo=UTC),
                        "updated_at": datetime(2026, 5, 1, tzinfo=UTC),
                    }
                ]
            )
        ]
    )
    points_connection = FakeConnection(
        [
            FakeResult(
                rows=[
                    {
                        "id": 4,
                        "code": "main",
                        "name": "Основная точка",
                        "is_active": True,
                        "created_at": datetime(2026, 5, 1, tzinfo=UTC),
                        "updated_at": datetime(2026, 5, 1, tzinfo=UTC),
                    }
                ]
            )
        ]
    )

    groups = list_groups(groups_connection)
    points = list_points(points_connection)

    assert groups == [GroupRow(id=2, code="bread", name="Хлеб", parent_id=None, is_active=True)]
    assert points == [
        PointRow(id=4, code="main", name="Основная точка", is_active=True)
    ]


def _render_catalog(page: CatalogPage, groups: list[GroupRow] | None = None) -> str:
    environment = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIRECTORY)),
        autoescape=select_autoescape(["html"]),
    )
    template = environment.get_template("catalog_list.html")
    return template.render(
        username="tester",
        page=page,
        groups=groups or [],
        search="",
        selected_group_id=None,
        selected_status=None,
        status_options=(("legacy_imported", "Импортирована"), ("core_managed", "Управляемая")),
        prev_url=None,
        next_url=None,
    )


def test_template_is_mobile_friendly_and_renders_rows() -> None:
    page = CatalogPage(
        items=[_catalog_item()], total=1, page=1, page_size=50
    )

    html = _render_catalog(page)

    assert 'name="viewport"' in html
    assert "width=device-width" in html
    assert "Каталог" in html
    assert "Поиск по названию или CAT" in html
    assert "CAT-0001" in html
    assert "Хлеб пшеничный" in html
    assert "Импортирована" in html
    assert "Найдено: <strong>1</strong>" in html


def test_template_shows_empty_state() -> None:
    html = _render_catalog(CatalogPage(items=[], total=0, page=1, page_size=50))

    assert "Ничего не найдено." in html
    assert "Найдено: <strong>0</strong>" in html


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


def test_route_redirects_without_cookie() -> None:
    """Без cookie реальный `current_session` не трогает базу и ведёт на вход."""
    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_route_reports_unavailable_on_database_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        routes,
        "current_session",
        lambda request: ("token", SimpleNamespace(user_id=1, username="tester")),
    )

    with _app_with(FailingApiEngine()) as client:
        response = client.get("/catalog")

    assert response.status_code == 503


def test_route_without_api_engine_reports_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        routes,
        "current_session",
        lambda request: ("token", SimpleNamespace(user_id=1, username="tester")),
    )

    with _app_with(None) as client:
        response = client.get("/catalog")

    assert response.status_code == 503


def test_route_passes_filters_and_renders_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_list_catalog(connection: object, **kwargs: Any) -> CatalogPage:
        captured.update(kwargs)
        return CatalogPage(
            items=[_catalog_item()],
            total=120,
            page=2,
            page_size=50,
        )

    monkeypatch.setattr(
        routes,
        "current_session",
        lambda request: ("token", SimpleNamespace(user_id=1, username="tester")),
    )
    monkeypatch.setattr(routes, "list_catalog", fake_list_catalog)
    monkeypatch.setattr(routes, "list_groups", lambda connection: [])

    with _app_with(DummyApiEngine()) as client:
        response = client.get(
            "/catalog", params={"q": "хлеб", "group_id": "2", "status": "core_managed", "page": "2"}
        )

    assert response.status_code == 200
    assert "Хлеб пшеничный" in response.text
    assert "Страница 2 из 3" in response.text
    assert "Назад" in response.text
    assert "Вперёд" in response.text
    assert captured == {
        "search": "хлеб",
        "group_id": 2,
        "status": "core_managed",
        "page": 2,
        "page_size": 50,
    }


@pytest.mark.parametrize("group_value", ["", "abc", "0", "-3"])
def test_route_treats_empty_or_invalid_group_as_all_groups(
    monkeypatch: pytest.MonkeyPatch, group_value: str
) -> None:
    captured: dict[str, Any] = {}

    def fake_list_catalog(connection: object, **kwargs: Any) -> CatalogPage:
        captured.update(kwargs)
        return CatalogPage(items=[], total=0, page=1, page_size=50)

    monkeypatch.setattr(
        routes,
        "current_session",
        lambda request: ("token", SimpleNamespace(user_id=1, username="tester")),
    )
    monkeypatch.setattr(routes, "list_catalog", fake_list_catalog)
    monkeypatch.setattr(routes, "list_groups", lambda connection: [])

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog", params={"group_id": group_value})

    assert response.status_code == 200
    assert captured["group_id"] is None


def test_route_ignores_unknown_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_list_catalog(connection: object, **kwargs: Any) -> CatalogPage:
        captured.update(kwargs)
        return CatalogPage(items=[], total=0, page=1, page_size=50)

    monkeypatch.setattr(
        routes,
        "current_session",
        lambda request: ("token", SimpleNamespace(user_id=1, username="tester")),
    )
    monkeypatch.setattr(routes, "list_catalog", fake_list_catalog)
    monkeypatch.setattr(routes, "list_groups", lambda connection: [])

    with _app_with(DummyApiEngine()) as client:
        response = client.get("/catalog", params={"status": "unknown"})

    assert response.status_code == 200
    assert captured["status"] is None
