"""Проверка проекта Python: пакет импортируется, инструменты настроены."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_package_importable():
    import chitabrita_erp

    assert isinstance(chitabrita_erp.__version__, str)


def test_tooling_configured():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for key in ("[tool.ruff]", "[tool.mypy]", "[tool.pytest.ini_options]"):
        assert key in text
