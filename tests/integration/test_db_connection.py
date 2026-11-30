"""Тестовая PostgreSQL: подключение и раздельные движки по процессам."""

import dataclasses

import pytest
from sqlalchemy import create_engine

from chitabrita_erp.config import AppSettings, BackupSettings, MigrationSettings
from chitabrita_erp.db import (
    AppEngines,
    build_app_engines,
    check_connection,
    create_migration_engine,
    create_restore_engine,
)


def test_migration_engine_connects(migration_settings: MigrationSettings) -> None:
    engine = create_migration_engine(migration_settings)
    try:
        assert check_connection(engine) is True
    finally:
        engine.dispose()


def test_broken_engine_reports_false() -> None:
    broken = create_engine("postgresql+psycopg://dev:dev@127.0.0.1:1/none")
    try:
        assert check_connection(broken) is False
    finally:
        broken.dispose()


def test_app_engines_do_not_expose_admin(settings: AppSettings) -> None:
    engines: AppEngines = build_app_engines(settings)
    try:
        assert set(f.name for f in dataclasses.fields(engines)) == {"access", "audit"}
    finally:
        engines.access.dispose()
        engines.audit.dispose()


def test_restore_engine_targets_restore_database(backup_settings: BackupSettings) -> None:
    engine = create_restore_engine(backup_settings)
    try:
        assert engine.url.database == "chitabrita_restore"
    finally:
        engine.dispose()


def test_check_connection_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    broken = create_engine("postgresql+psycopg://dev:dev@127.0.0.1:1/none")
    try:
        assert check_connection(broken) is False
    finally:
        broken.dispose()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
