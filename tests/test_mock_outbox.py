"""Mock-адаптер Эвотора и постановка операции в очередь без сети.

Тесты без базы проверяют три вещи:

- адаптер не тянет сетевые модули: разбор исходника через AST не находит
  `socket`, `http`, `requests`, `httpx`, `urllib`, `aiohttp` (сетевого вызова
  нет по построению);
- mock-адаптер возвращает предсказуемый результат: статус, код и внешний id,
  детерминированный для одной и той же карточки;
- `enqueue` пишет только через существующую функцию `integration.enqueue_outbox`
  и не делает прямых `INSERT`/`UPDATE` в таблицу очереди.

Черновик не создаёт запись в очереди: это поведение проверяется в тестах
сервиса цены и на живой базе.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from chitabrita_erp.integration.adapter import (
    EvotorAdapter,
    ExternalResult,
    MockEvotorAdapter,
    external_id_for,
)
from chitabrita_erp.integration.outbox import enqueue

INTEGRATION_PACKAGE = (
    Path(__file__).resolve().parents[1] / "src" / "chitabrita_erp" / "integration"
)
PACKAGE_MODULES = sorted(INTEGRATION_PACKAGE.glob("*.py"))

# Сетевые модули, которых не должно быть в пакете интеграции.
FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {"socket", "ssl", "http", "requests", "httpx", "urllib", "urllib3", "aiohttp"}
)


def _imported_roots(path: Path) -> set[str]:
    """Корневые имена всех импортов исходника."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
            else:
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
    return roots


@pytest.mark.parametrize("module_path", PACKAGE_MODULES, ids=lambda path: path.name)
def test_integration_package_has_no_network_imports(module_path: Path) -> None:
    """Сетевых импортов нет ни в одном модуле пакета, включая `__init__.py`."""
    assert _imported_roots(module_path).isdisjoint(FORBIDDEN_IMPORTS)


def test_mock_adapter_satisfies_protocol() -> None:
    assert isinstance(MockEvotorAdapter(), EvotorAdapter)


def test_mock_adapter_create_or_replace_returns_result() -> None:
    adapter = MockEvotorAdapter()

    result = adapter.create_or_replace({"cat": "CAT-1", "store_id": "local"})

    assert isinstance(result, ExternalResult)
    assert result.status == "sent"
    assert result.code == 200
    assert result.external_id == external_id_for("CAT-1", "local", "product")
    assert adapter.calls == [("create_or_replace", {"cat": "CAT-1", "store_id": "local"})]


def test_mock_adapter_patch_price_returns_result() -> None:
    adapter = MockEvotorAdapter()

    result = adapter.patch_price({"cat": "CAT-1", "price": "200.00"})

    assert result.status == "sent"
    assert result.code == 200
    assert result.external_id == external_id_for("CAT-1", "local", "price")


def test_mock_adapter_external_id_is_deterministic() -> None:
    first = MockEvotorAdapter().create_or_replace({"cat": "CAT-1", "store_id": "local"})
    second = MockEvotorAdapter().create_or_replace({"cat": "CAT-1", "store_id": "local"})
    other = MockEvotorAdapter().create_or_replace({"cat": "CAT-2", "store_id": "local"})

    assert first.external_id == second.external_id
    assert first.external_id != other.external_id


def test_external_id_for_rejects_empty_cat() -> None:
    with pytest.raises(ValueError):
        external_id_for("", "local", "product")


# --- enqueue без базы -------------------------------------------------------


class _FakeResult:
    """Результат запроса: строка-словарь для представления и кортеж для функции."""

    def __init__(
        self,
        *,
        mapping_first: dict[str, Any] | None = None,
        row: tuple[Any, ...] | None = None,
    ) -> None:
        self._mapping_first = mapping_first
        self._row = row

    def mappings(self) -> _FakeResult:
        return self

    def first(self) -> dict[str, Any] | None:
        return self._mapping_first

    def one(self) -> tuple[Any, ...] | None:
        return self._row


class _FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, statement: object, params: dict[str, Any] | None = None
    ) -> _FakeResult:
        sql = str(statement)
        self.calls.append((sql, dict(params or {})))
        if "core.point_list" in sql:
            return _FakeResult(
                mapping_first={"id": 5, "code": "p", "name": "Точка", "is_active": True}
            )
        return _FakeResult(row=("00000000-0000-0000-0000-000000000001",))


class _FakeEngine:
    def __init__(self) -> None:
        self.connection = _FakeConnection()
        self.begins = 0

    @contextmanager
    def begin(self) -> Iterator[_FakeConnection]:
        self.begins += 1
        yield self.connection


def test_enqueue_uses_existing_function_without_direct_dml() -> None:
    engine = _FakeEngine()

    enqueue(engine, "CAT-1", {"action": "patch_price"}, "key-1", user_id=7)

    assert engine.begins == 1
    sql, params = engine.connection.calls[-1]
    upper = sql.upper()
    assert "INTEGRATION.ENQUEUE_OUTBOX" in upper
    # Прямой записи в таблицу очереди нет: только вызов функции.
    assert "INSERT INTO INTEGRATION.OUTBOX" not in upper
    assert "UPDATE INTEGRATION.OUTBOX" not in upper
    assert params["cat"] == "CAT-1"
    assert params["point_id"] == 5
    assert params["store_id"] == "local"
    assert params["change_type"] == "patch_price"
    assert params["user_id"] == 7
    assert params["idempotency_key"] == "key-1"
    assert json.loads(params["payload"]) == {"action": "patch_price"}


def test_enqueue_change_type_can_be_given_explicitly() -> None:
    engine = _FakeEngine()

    enqueue(
        engine,
        "CAT-1",
        {"cat": "CAT-1"},
        "key-1",
        user_id=7,
        change_type="create_or_replace",
    )

    assert engine.connection.calls[-1][1]["change_type"] == "create_or_replace"


def test_enqueue_rejects_bad_input_before_database() -> None:
    engine = _FakeEngine()

    with pytest.raises(ValueError, match="CAT"):
        enqueue(engine, "  ", {"action": "patch_price"}, "key", user_id=7)
    with pytest.raises(ValueError, match="payload"):
        enqueue(engine, "CAT-1", [], "key", user_id=7)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="idempotency"):
        enqueue(engine, "CAT-1", {"action": "patch_price"}, "  ", user_id=7)
    with pytest.raises(ValueError, match="user_id"):
        enqueue(engine, "CAT-1", {"action": "patch_price"}, "key", user_id=0)

    assert engine.begins == 0
