"""Таблицы доступа: пользователи, сессии, попытки входа и роли.

Пароли в миграции не хранятся: `password_hash` заполняет команда
`python -m chitabrita_erp.auth.create_user`. Рабочей роли `app_access` выдаются
`USAGE` на схему, права на последовательности и права на таблицы; последние —
в той же транзакции функцией `grant_table_privileges`, которая исполняется на
соединении миграции и видит только что созданные таблицы до коммита. На чистой
базе это единственный источник доступа к схеме: провижининг ролей выполняется
до миграций, когда схемы ещё нет.

Откат удаляет таблицы в обратном порядке. Права ролей исчезают вместе
с таблицами; права на последовательности — вместе с последовательностями.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "app_access"

# Таблицы с полным набором прав: приложение читает и меняет их под сессией.
CRUD_TABLES: tuple[str, ...] = ("users", "sessions", "login_attempts", "user_roles")

# Справочник ролей: приложению достаточно читать и добавлять новые роли.
ROLES_TABLE = "roles"
ROLES_TABLE_PRIVILEGES: tuple[str, ...] = ("SELECT", "INSERT")


def _grant_access_privileges() -> None:
    """Выдать права `app_access` на таблицы доступа.

    Импорт `ops` не гарантирован при запуске `alembic` консольной командой:
    `prepend_sys_path` указывает только на `src`. Поэтому корень проекта
    добавляется в путь локально, в момент миграции.
    """
    project_root = Path(__file__).resolve().parents[2]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    from ops.scripts.provision_roles import grant_table_privileges

    connection = op.get_bind()
    for table in CRUD_TABLES:
        grant_table_privileges(
            connection,
            "access",
            table,
            APP_ROLE,
            ("SELECT", "INSERT", "UPDATE", "DELETE"),
        )
    grant_table_privileges(
        connection,
        "access",
        ROLES_TABLE,
        APP_ROLE,
        ROLES_TABLE_PRIVILEGES,
    )


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE access.users (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name text NOT NULL UNIQUE,
            password_hash text NOT NULL,
            is_active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE access.sessions (
            token_hash text PRIMARY KEY,
            user_id bigint NOT NULL REFERENCES access.users (id) ON DELETE CASCADE,
            created_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            revoked_at timestamptz
        )
        """
    )
    op.execute(
        "CREATE INDEX sessions_user_id_idx ON access.sessions (user_id)"
    )
    op.execute(
        """
        CREATE TABLE access.login_attempts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            username text NOT NULL,
            attempted_at timestamptz NOT NULL DEFAULT now(),
            succeeded boolean NOT NULL DEFAULT false
        )
        """
    )
    op.execute(
        "CREATE INDEX login_attempts_username_attempted_at_idx "
        "ON access.login_attempts (username, attempted_at)"
    )
    op.execute(
        """
        CREATE TABLE access.roles (
            name text PRIMARY KEY
        )
        """
    )
    op.execute(
        """
        CREATE TABLE access.user_roles (
            user_id bigint NOT NULL REFERENCES access.users (id) ON DELETE CASCADE,
            role text NOT NULL REFERENCES access.roles (name) ON DELETE CASCADE,
            PRIMARY KEY (user_id, role)
        )
        """
    )

    # USAGE на схему — часть прав модуля: на чистой базе провижининг ролей
    # выполняется до создания схем и не может выдать его заранее.
    op.execute("GRANT USAGE ON SCHEMA access TO app_access")

    # Идентификаторы выдаются последовательностями: без USAGE на них вставка
    # в users и login_attempts невозможна даже при праве INSERT на таблицу.
    op.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA access TO app_access")

    _grant_access_privileges()


def downgrade() -> None:
    op.execute("DROP TABLE access.user_roles")
    op.execute("DROP TABLE access.roles")
    op.execute("DROP TABLE access.login_attempts")
    op.execute("DROP TABLE access.sessions")
    op.execute("DROP TABLE access.users")
