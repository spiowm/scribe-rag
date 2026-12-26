import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from src.config import settings
from src.models.access import Drive, DriveOptOut, GroupMember  # noqa: F401
from src.models.base import Base
from src.models.bot_start import BotStart  # noqa: F401
from src.models.chat_session import ChatSession  # noqa: F401
from src.models.document import Document  # noqa: F401
from src.models.inline_log import InlineChoice, InlineSearch  # noqa: F401
from src.models.mail import MailMessage  # noqa: F401
from src.models.mcp_call import McpCall  # noqa: F401
from src.models.message import Message  # noqa: F401
from src.models.oauth import LoginCode, OAuthClient, OAuthToken  # noqa: F401
from src.models.setting import Setting  # noqa: F401
from src.models.user import User  # noqa: F401

config = context.config
# `%` в ini-файлі — підстановка, а в URL — закодований символ пароля
config.set_main_option("sqlalchemy.url", settings.POSTGRES_URL.replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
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
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
