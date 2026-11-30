"""Протокол локальной приёмки первого бизнес-среза: разделы и отсутствие секретов.

Тест читает только `docs/slice_local_acceptance.md`. Протокол обязан содержать
обязательные разделы в порядке проверки и не содержать секретов: строк
подключения с паролем, `password=`, токенов и приватных ключей.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ERP_ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ERP_ROOT / "docs" / "slice_local_acceptance.md"

REQUIRED_SECTIONS = (
    "## Область",
    "## Окружение",
    "## Результаты тестов",
    "## Миграции",
    "## Восстановление",
    "## Время сохранения",
    "## Критерии §11.1.1–11.1.10 → доказательство",
    "## Известные ограничения",
    "## Решение владельца",
    "## Подпись",
)

CRITERIA = tuple(f"11.1.{number}" for number in range(1, 11))

# Шаблоны высокой достоверности для всего репозитория: реальные форматы
# токенов и приватных ключей. Синтетические значения тестов под них не
# попадают, поэтому ложных срабатываний на фикстурах нет.
HIGH_SIGNAL_PATTERNS = (
    (
        "приватный ключ",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    ),
    (
        "токен GitHub",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    ),
    ("ключ AWS", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    ("токен Slack", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{20,}")),
    ("ключ Google API", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
)

TEXT_SUFFIXES = frozenset(
    {
        ".py",
        ".md",
        ".toml",
        ".yml",
        ".yaml",
        ".json",
        ".sh",
        ".ps1",
        ".html",
        ".example",
        ".cfg",
        ".ini",
        ".txt",
        ".service",
        ".timer",
        ".conf",
    }
)
EXTRA_TEXT_NAMES = frozenset({"Dockerfile", ".gitignore", ".dockerignore"})
SECRET_FILE_SUFFIXES = frozenset({".dump", ".backup", ".pem", ".key", ".p12", ".pfx"})

# Шаблоны секретов: срабатывание любого означает, что протокол нельзя
# публиковать и хранить в Git. Проверяется только текст документа.
SECRET_PATTERNS = (
    ("URL со встроенным паролем", re.compile(r"[a-zA-Z][\w+.-]*://[^/\s:@]+:[^/\s@]+@")),
    ("параметр password=", re.compile(r"(?i)\bpassword\s*=")),
    (
        "токен GitHub",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    ),
    ("токен AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    ("токен Slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Bearer-токен", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}")),
    (
        "приватный ключ",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    ),
)


def _text() -> str:
    assert PROTOCOL.exists(), f"нет протокола приёмки: {PROTOCOL}"
    return PROTOCOL.read_text(encoding="utf-8")


def test_protocol_has_required_sections_in_order() -> None:
    text = _text()
    positions = []
    for heading in REQUIRED_SECTIONS:
        position = text.find(heading)
        assert position != -1, f"нет раздела: {heading}"
        positions.append(position)
    assert positions == sorted(positions), "разделы протокола идут не по порядку"


def test_protocol_has_no_secrets() -> None:
    text = _text()
    for name, pattern in SECRET_PATTERNS:
        match = pattern.search(text)
        assert match is None, f"в протоколе найден секрет ({name}): {match.group(0)}"


def test_protocol_records_measurable_results() -> None:
    text = _text()
    # Числа протокола — фактические: p95, выборка и итог восстановления.
    assert "p95" in text.lower()
    assert "20" in text
    assert "RESTORE_OK" in text
    assert "passed" in text
    assert "сервисный путь" in text.lower()
    assert "HTTP" in text
    assert "ops/scripts/measure_slice_save.py" in text


def test_protocol_p95_is_within_threshold() -> None:
    """p95 проверяется числом: каждое значение в протоколе не больше 2000 мс."""
    text = _text()
    values = [
        float(value.replace(",", "."))
        for value in re.findall(
            r"p95\s*=\s*([0-9]+(?:[.,][0-9]+)?)\s*мс", text
        )
    ]
    assert len(values) >= 2, "в протоколе нет p95 для сервиса и HTTP"
    assert all(value <= 2000 for value in values), values


def test_protocol_has_criteria_matrix() -> None:
    text = _text()
    assert "## Критерии §11.1.1–11.1.10 → доказательство" in text
    for criterion in CRITERIA:
        assert criterion in text, f"в матрице нет критерия {criterion}"


def test_protocol_has_owner_decision_block() -> None:
    text = _text()
    assert "## Решение владельца" in text
    for marker in ("Дата", "Замечания", "Подпись"):
        assert marker in text, f"в блоке решения нет: {marker}"
    statuses = ("принят с замечаниями", "не подписано", "не принят")
    assert any(status in text for status in statuses), "нет статуса решения владельца"
    assert text.count("- [x]") <= 1, "отмечено больше одного варианта решения"


def _repository_files() -> list[Path]:
    """Файлы, отслеживаемые Git: вне Git лежащие `.env` и копии не входят."""
    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ERP_ROOT,
        capture_output=True,
        check=True,
    )
    names = completed.stdout.decode("utf-8").split("\0")
    return [ERP_ROOT / name for name in names if name]


def test_repository_has_no_high_signal_secrets() -> None:
    """Repo-wide поиск токенов и приватных ключей, пока gitleaks недоступен."""
    hits: list[str] = []
    for path in _repository_files():
        if (
            path.suffix.lower() not in TEXT_SUFFIXES
            and path.name not in EXTRA_TEXT_NAMES
        ):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name, pattern in HIGH_SIGNAL_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                relative = path.relative_to(ERP_ROOT)
                hits.append(f"{relative}: {name}: {match.group(0)}")
    assert hits == [], hits


def test_repository_has_no_secret_files() -> None:
    """В Git нет `.env`, дампов, приватных ключей и сертификатов."""
    found = [
        str(path.relative_to(ERP_ROOT))
        for path in _repository_files()
        if path.name == ".env" or path.suffix.lower() in SECRET_FILE_SUFFIXES
    ]
    assert found == [], found
