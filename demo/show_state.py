"""Показать последние записи аудита и очереди без доступа к интерфейсу."""

from __future__ import annotations

from sqlalchemy import create_engine, text

from chitabrita_erp.config import load_backup_settings


def main() -> int:
    engine = create_engine(
        load_backup_settings().backup_admin_database_url, pool_pre_ping=True
    )
    try:
        with engine.connect() as connection:
            audit = connection.execute(
                text(
                    "SELECT occurred_at, action, entity_table, entity_key, reason "
                    "FROM audit.change_log ORDER BY id DESC LIMIT 10"
                )
            ).all()
            outbox = connection.execute(
                text(
                    "SELECT created_at, cat, change_type, state "
                    "FROM integration.outbox ORDER BY created_at DESC LIMIT 10"
                )
            ).all()
    finally:
        engine.dispose()

    print("Последние записи аудита:")
    for row in audit:
        print(f"  {row[0]}  {row[1]:<12} {row[2]}.{row[3]}  {row[4] or ''}")
    print("Последние записи очереди:")
    for row in outbox:
        print(f"  {row[0]}  {row[1]}  {row[2]:<16} {row[3]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
