"""Общий шаг временного членства для миграций 0010 и 0011.

Передача владения функциями и представлениями требует, чтобы `erp_migrator`
мог выполнить `SET ROLE` на owner-роль. Постоянное членство выдаётся
`WITH INHERIT FALSE, SET FALSE`; на время шага оно поднимается до `SET TRUE`
и возвращается обратно.

В локальном контуре и тестах членство переключается административным
подключением из `BACKUP_ADMIN_DATABASE_URL`. В бою сценарий `migrate.sh`
поднимает его до `alembic upgrade head` и возвращает после; без этого шага
миграция останавливается с явной ошибкой.

Ошибки административного подключения подменяются фиксированным текстом:
строка подключения не должна попасть в traceback.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

# Административное подключение есть только в локальном контуре и тестах.
ADMIN_URL_ENV = "BACKUP_ADMIN_DATABASE_URL"


def _create_admin_engine(admin_url: str, label: str) -> Engine:
    """Создать административный движок без строки URL в тексте ошибки."""
    try:
        return create_engine(admin_url, pool_pre_ping=True)
    except Exception:  # noqa: BLE001 - фиксированный текст вместо URL
        raise RuntimeError(
            f"{label} ownership toggle failed: "
            "administrative database engine is unavailable"
        ) from None


def _admin_grant_membership(
    engine: Engine,
    value: str,
    owner_roles: tuple[str, ...],
    migrator_role: str,
    label: str,
) -> None:
    """Поднять или вернуть членство мигратора во всех owner-ролях."""
    if value not in {"TRUE", "FALSE"}:
        raise ValueError("membership SET value must be TRUE or FALSE")
    try:
        with engine.begin() as connection:
            for role in owner_roles:
                connection.execute(
                    text(
                        f"GRANT {role} TO {migrator_role} "
                        f"WITH INHERIT FALSE, SET {value}"
                    )
                )
    except SQLAlchemyError:
        raise RuntimeError(
            f"{label} ownership toggle failed: "
            "administrative membership query failed"
        ) from None


def _admin_role_with_set_true(
    engine: Engine,
    owner_roles: tuple[str, ...],
    migrator_role: str,
    label: str,
) -> str | None:
    """Найти owner-роль, у которой остался `SET TRUE` от прошлого сбоя."""
    try:
        with engine.connect() as connection:
            for role in owner_roles:
                still_set = connection.execute(
                    text("SELECT pg_has_role(:migrator, :role, 'SET')"),
                    {"migrator": migrator_role, "role": role},
                ).scalar()
                if still_set:
                    return role
    except SQLAlchemyError:
        raise RuntimeError(
            f"{label} ownership toggle failed: "
            "administrative membership query failed"
        ) from None
    return None


def _verify_membership_reset(
    admin_url: str,
    owner_roles: tuple[str, ...],
    migrator_role: str,
    label: str,
) -> None:
    """Проверить на свежем подключении, что `SET TRUE` не остался."""
    engine = _create_admin_engine(admin_url, label)
    try:
        try:
            with engine.connect() as connection:
                for role in owner_roles:
                    still_set = connection.execute(
                        text("SELECT pg_has_role(:migrator, :role, 'SET')"),
                        {"migrator": migrator_role, "role": role},
                    ).scalar()
                    if still_set:
                        raise RuntimeError(
                            f"{label} ownership toggle failed: "
                            f"SET TRUE was not reset for {role}"
                        )
        except SQLAlchemyError:
            raise RuntimeError(
                f"{label} ownership toggle failed: "
                "reset verification query failed"
            ) from None
    finally:
        engine.dispose()


@contextmanager
def membership_set_true(
    owner_roles: tuple[str, ...],
    migrator_role: str,
    label: str,
) -> Iterator[None]:
    """Временно разрешить `SET ROLE` на owner-роли и вернуть `SET FALSE`."""
    admin_url = os.environ.get(ADMIN_URL_ENV)
    if not admin_url:
        yield
        return
    engine = _create_admin_engine(admin_url, label)
    try:
        stuck = _admin_role_with_set_true(engine, owner_roles, migrator_role, label)
        if stuck is not None:
            raise RuntimeError(
                f"{label} ownership toggle refused: "
                f"{stuck} still has SET TRUE from a previous run; run: "
                f"GRANT {stuck} TO {migrator_role} "
                "WITH INHERIT FALSE, SET FALSE"
            )
        _admin_grant_membership(engine, "TRUE", owner_roles, migrator_role, label)
        try:
            yield
        finally:
            _admin_grant_membership(engine, "FALSE", owner_roles, migrator_role, label)
            _verify_membership_reset(
                admin_url, owner_roles, migrator_role, label
            )
    finally:
        engine.dispose()


def ensure_can_set_role(
    connection: Connection,
    owner_roles: tuple[str, ...],
    migrator_role: str,
    label: str,
) -> None:
    """Проверить, что временное членство действует до передачи владения."""
    for role in owner_roles:
        can_set = connection.execute(
            text("SELECT pg_has_role(current_user, :role, 'SET')"),
            {"role": role},
        ).scalar()
        if not can_set:
            raise RuntimeError(
                f"{label} ownership transfer needs SET TRUE on owner roles: "
                "set BACKUP_ADMIN_DATABASE_URL or run the migrate.sh "
                "membership step before alembic upgrade"
            )


__all__ = [
    "ADMIN_URL_ENV",
    "ensure_can_set_role",
    "membership_set_true",
]
