#!/usr/bin/env bash
# Проверка локальной копии и восстановления R0-local (Task 10).
#
# Порядок: копия текущей тестовой базы, восстановление в chitabrita_restore,
# сверка схем, таблиц, числа строк, хеша канонического содержимого каждой
# таблицы и контрольной записи. Печатает RESTORE_OK или RESTORE_FAILED.
# Файлы копий не удаляются: путь печатается в stderr.
#
# Запуск из каталога ERP/ (или из любого места: скрипт сам переходит в корень)
# внутри контейнера dev, где заданы строки подключений и есть pg_dump/pg_restore:
#   docker compose -f ops/docker-compose.yml run --rm dev bash ops/scripts/backup_check.sh
#
# Миграции применяются до копии: проверка идёт на согласованной схеме, а не на
# пустой базе после тестов. Исходные данные при этом не удаляются.

set -u
if ! cd "$(dirname "$0")/../.."; then
    echo "RESTORE_FAILED: cannot change to project root" >&2
    exit 1
fi

if ! alembic -c alembic.ini upgrade head >/dev/null 2>&1; then
    echo "RESTORE_FAILED: alembic upgrade head" >&2
    exit 1
fi

python - <<'PY'
"""Копия, восстановление и сверка; печать RESTORE_OK или RESTORE_FAILED."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from chitabrita_erp.backup import (
    BackupError,
    dump_database,
    restore_database,
    verify_restore,
)
from chitabrita_erp.config import load_backup_settings, load_migration_settings
from chitabrita_erp.db import (
    RESTORE_DATABASE_NAME,
    create_migration_engine,
    create_restore_engine,
)

BACKUP_DIR = Path("var/backups")
STATUS_FILE = BACKUP_DIR / "last_backup.json"


def write_status(status: str, dump: Path | None = None) -> None:
    """Записать состояние последней проверки для страницы `/status`.

    Файл не содержит строк подключения, паролей и текста ошибок: только
    статус, имя файла копии и время. Ошибка записи не меняет итог проверки.
    """
    payload = {
        "status": status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    if dump is not None:
        payload["dump"] = dump.name
        payload["created_at"] = datetime.fromtimestamp(
            dump.stat().st_mtime, timezone.utc
        ).isoformat()
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        STATUS_FILE.write_text(
            json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except OSError:
        pass


def main() -> int:
    try:
        # Копированию и восстановлению нужно только административное
        # подключение; сверка читает базу миграционной ролью.
        backup_settings = load_backup_settings()
        migration_settings = load_migration_settings()
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
        target = BACKUP_DIR / f"chitabrita_test_{stamp}.dump"

        dump = dump_database(backup_settings, target)
        restore_database(backup_settings, dump, RESTORE_DATABASE_NAME)
        source = create_migration_engine(migration_settings)
        restored = create_restore_engine(backup_settings)
        try:
            report = verify_restore(source, restored)
        finally:
            source.dispose()
            restored.dispose()
    except BackupError as exc:
        # Сообщения BackupError не содержат строк подключения и паролей.
        write_status("RESTORE_FAILED")
        print(f"RESTORE_FAILED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - статус вместо traceback
        # Настройки и пересоздание базы могут дать ошибку вне BackupError:
        # печатается только класс, без текста с возможными секретами.
        write_status("RESTORE_FAILED")
        print(f"RESTORE_FAILED: {exc.__class__.__name__}", file=sys.stderr)
        return 1

    if not report.ok:
        write_status("RESTORE_FAILED", dump)
        print(
            "RESTORE_FAILED: verification mismatch "
            f"(schemas={report.schemas_equal}, tables={report.tables_equal}, "
            f"rows={report.row_counts_equal}, hashes={report.content_hashes_equal}, "
            f"control={report.control_record_equal})",
            file=sys.stderr,
        )
        return 1

    write_status("RESTORE_OK", dump)
    print(f"dump: {dump}", file=sys.stderr)
    print("RESTORE_OK")
    return 0


raise SystemExit(main())
PY
