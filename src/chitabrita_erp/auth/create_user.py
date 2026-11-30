"""Создание пользователя ERP из командной строки.

Пароль не принимается аргументом: он вводится скрыто через `getpass` дважды
и сразу хешируется. В аргументах командной строки, журналах и сообщениях
остаётся только имя пользователя. Роль задаётся ключом `--role`; запись роли
создаётся при первом упоминании.

Запуск: `python -m chitabrita_erp.auth.create_user --name <имя> [--role <роль>]`.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from chitabrita_erp.auth.passwords import hash_password
from chitabrita_erp.config import load_app_settings


def create_user(
    connection: Connection,
    name: str,
    password: str,
    role: str | None = None,
) -> int:
    """Создать пользователя и, если задана, назначить роль.

    Транзакцией управляет вызывающий код. В базу попадает только хеш пароля.
    """
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("имя пользователя обязательно")
    if not password:
        raise ValueError("пароль обязателен")

    user_id = connection.execute(
        text(
            "INSERT INTO access.users (name, password_hash) "
            "VALUES (:name, :password_hash) RETURNING id"
        ),
        {"name": clean_name, "password_hash": hash_password(password)},
    ).scalar_one()

    if role:
        connection.execute(
            text(
                "INSERT INTO access.roles (name) VALUES (:role) "
                "ON CONFLICT (name) DO NOTHING"
            ),
            {"role": role},
        )
        connection.execute(
            text(
                "INSERT INTO access.user_roles (user_id, role) VALUES (:user_id, :role) "
                "ON CONFLICT DO NOTHING"
            ),
            {"user_id": int(user_id), "role": role},
        )

    return int(user_id)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа командной строки; пароль читается только скрыто."""
    parser = argparse.ArgumentParser(description="Создать пользователя ChitaBrita ERP.")
    parser.add_argument("--name", required=True, help="Имя пользователя")
    parser.add_argument("--role", default=None, help="Роль пользователя")
    args = parser.parse_args(argv)

    password = getpass.getpass("Пароль: ")
    confirmation = getpass.getpass("Повторите пароль: ")
    if password != confirmation:
        print("Пароли не совпадают.", file=sys.stderr)
        return 1

    # Создание пользователя идёт под рабочей ролью backend: используются
    # настройки приложения, а не административное подключение.
    settings = load_app_settings()
    engine = create_engine(settings.database_url_app_access, pool_pre_ping=True)
    try:
        with engine.begin() as connection:
            create_user(connection, args.name, password, args.role)
    except ValueError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        # Текст ошибки драйвера не печатается: в нём может быть SQL.
        print("Ошибка базы данных: пользователь не создан.", file=sys.stderr)
        return 1
    finally:
        engine.dispose()

    print(f"Пользователь {args.name} создан.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
