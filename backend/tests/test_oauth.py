"""Вхід MCP-клієнта від реєстрації до відкликання — на справжньому Postgres.

Тести створюють і видаляють власну базу, тож сервер має бути одноразовий:
запускаються лише з `DISPOSABLE_POSTGRES=1`, як у CI.
"""

import asyncio
import base64
import hashlib
import os
import secrets
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.config import settings
from src.models.base import Base
from src.models.user import User
from src.public import login, mcp_server, oauth
from src.public.app import app
from src.repository import login_codes

pytestmark = pytest.mark.skipif(
    not os.environ.get("DISPOSABLE_POSTGRES"), reason="немає одноразового Postgres"
)

CALLBACK = "https://client.example/callback"
HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


@asynccontextmanager
async def database():
    """Порожня база зі схемою; після тесту видаляється."""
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


class Client:
    """MCP-клієнт: реєструється, проводить людину через вхід і тримає токени."""

    def __init__(self, http: httpx.AsyncClient, sessions, user_id: int):
        self.http, self.sessions, self.user_id = http, sessions, user_id

    async def connect(self) -> dict:
        registered = await self.http.post(
            "/register",
            json={
                "redirect_uris": [CALLBACK],
                "client_name": "Тест",
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        self.id = registered.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(verifier.encode()).digest()
        page = await self.http.get(
            "/authorize",
            params={
                "client_id": self.id,
                "redirect_uri": CALLBACK,
                "response_type": "code",
                "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
                "code_challenge_method": "S256",
                "state": "s",
            },
        )
        async with self.sessions() as db:
            code = await login_codes.create(db, self.user_id)
        back = await self.http.post(
            "/login", data={"pending": self._query(page, "pending"), "code": code}
        )
        reply = await self.http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": self.id,
                "code": self._query(back, "code"),
                "redirect_uri": CALLBACK,
                "code_verifier": verifier,
            },
        )
        assert reply.status_code == 200, reply.text
        return reply.json()

    @staticmethod
    def _query(response: httpx.Response, name: str) -> str:
        return parse_qs(urlsplit(response.headers["location"]).query)[name][0]

    async def refresh(self, token: str) -> httpx.Response:
        return await self.http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": self.id,
                "refresh_token": token,
            },
        )

    async def mcp_status(self, token: str) -> int:
        reply = await self.http.post(
            "/mcp",
            json=INITIALIZE,
            headers={**HEADERS, "Authorization": f"Bearer {token}"},
        )
        return reply.status_code


def test_login_refresh_and_revoke(monkeypatch):
    async def main():
        async with database() as sessions:
            for module in (login, mcp_server, oauth):
                monkeypatch.setattr(module, "async_session_maker", sessions)
            async with sessions() as db:
                user = User(
                    telegram_id=7,
                    telegram_username="olena",
                    first_name="Олена",
                    last_name="Прикладенко",
                    phone_number="0671234567",
                )
                db.add(user)
                await db.commit()
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=transport, base_url=settings.PUBLIC_URL
                ) as http,
            ):
                client = Client(http, sessions, user.id)
                first = await client.connect()
                assert await client.mcp_status(first["access_token"]) == 200
                assert await client.mcp_status("вигаданий".encode().hex()) == 401

                # Клієнти оновлюють токен кількома запитами водночас: працює рівно
                # один, решта дістають зрозумілу відмову, а не мертві токени.
                replies = await asyncio.gather(
                    *(client.refresh(first["refresh_token"]) for _ in range(4))
                )
                assert sorted(r.status_code for r in replies) == [200, 400, 400, 400]
                second = next(r.json() for r in replies if r.status_code == 200)
                assert await client.mcp_status(first["access_token"]) == 401
                assert await client.mcp_status(second["access_token"]) == 200

                revoked = await http.post(
                    "/revoke",
                    data={
                        "client_id": client.id,
                        "client_secret": "",
                        "token": second["access_token"],
                    },
                )
                assert revoked.status_code == 200
                assert await client.mcp_status(second["access_token"]) == 401

    asyncio.run(main())
