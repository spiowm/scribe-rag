"""Порожня база зі схемою для тестів, яким потрібен справжній Postgres.

База своя й після тесту видаляється, але сервер усе одно має бути одноразовий,
тож такі тести запускаються лише з `DISPOSABLE_POSTGRES=1`, як у CI.
"""

import os
import pkgutil
import secrets
from contextlib import asynccontextmanager
from importlib import import_module

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import models
from src.config import settings
from src.models.base import Base

needs_postgres = pytest.mark.skipif(
    not os.environ.get("DISPOSABLE_POSTGRES"), reason="немає одноразового Postgres"
)


@asynccontextmanager
async def database():
    for module in pkgutil.iter_modules(models.__path__):
        import_module(f"src.models.{module.name}")  # інакше схема неповна
    name = f"test_{secrets.token_hex(6)}"
    url = make_url(settings.POSTGRES_URL)
    server = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with server.connect() as connection:
        await connection.execute(text(f"create database {name}"))
    engine = create_async_engine(url.set(database=name))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with server.connect() as connection:
            await connection.execute(text(f"drop database {name}"))
        await server.dispose()
