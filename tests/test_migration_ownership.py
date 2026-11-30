"""Обе миграции среза используют один общий шаг временного членства.

Дублирование helper-кода в 0010 и 0011 уже приводило к расхождению сообщений
и логики. Импорт одного модуля `chitabrita_erp.migration_ownership` держит
поведение общим; тест фиксирует это по идентичности функций.
"""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType

import pytest

from chitabrita_erp import migration_ownership

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
MIGRATION_FILES: tuple[str, ...] = (
    "0010_slice_functions.py",
    "0011_slice_views.py",
)


def _load_migration(filename: str) -> ModuleType:
    path = MIGRATIONS / filename
    spec = spec_from_file_location("slice_migration_" + path.stem, path)
    if spec is None or spec.loader is None:
        pytest.fail(f"не удалось загрузить {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("filename", MIGRATION_FILES)
def test_migration_imports_shared_ownership_toggle(filename: str) -> None:
    module = _load_migration(filename)

    assert module.membership_set_true is migration_ownership.membership_set_true
    assert module.ensure_can_set_role is migration_ownership.ensure_can_set_role
