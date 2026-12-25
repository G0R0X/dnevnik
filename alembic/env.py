from db.session import Base
import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from dotenv import load_dotenv

# .env лежит в корне проекта, env.py — в alembic/
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

import db.models.associations     # noqa: F401  — эти импорты регистрируют таблицы
import db.models.account_subjects  # noqa: F401
import db.models.homeworks        # noqa: F401
import db.models.homework_files   # noqa: F401
import db.models.homework_links   # noqa: F401
import db.models.homework_tasks   # noqa: F401
import db.models.schedule         # noqa: F401
import db.models.solution_revisions  # noqa: F401
import db.models.subjects         # noqa: F401
import db.models.study_groups     # noqa: F401
import db.models.users            # noqa: F401
import db.models.group_textbooks  # noqa: F401
import db.models.telegram_files   # noqa: F401
import db.models.classes          # noqa: F401
import db.models.accounts         # noqa: F401

config = context.config

database_url = os.getenv("DATABASE_URL")
if not database_url:
    raise RuntimeError("DATABASE_URL не задан — заполни .env в корне проекта")
config.set_main_option("sqlalchemy.url", database_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
