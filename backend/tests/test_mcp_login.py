"""Сторінка входу MCP показує, хто просить доступ і куди піде код (A5)."""

import asyncio
import time

from mcp.server.auth.provider import AuthorizationParams
from pydantic import AnyUrl

from src.public import login
from src.public.oauth import Pending, provider


def page(redirect: str, name: str | None, ttl: float = 60) -> tuple[int, str]:
    params = AuthorizationParams(
        state="s",
        scopes=[],
        code_challenge="c",
        redirect_uri=AnyUrl(redirect),
        redirect_uri_provided_explicitly=True,
    )
    provider.pending["p"] = Pending("client", params, time.time() + ttl, name)
    try:
        response = asyncio.run(login.login_form("p"))
    finally:
        provider.pending.pop("p", None)
    return response.status_code, bytes(response.body).decode()


def test_shows_client_name_and_redirect_host():
    status, html = page("https://claude.ai/api/mcp/auth_callback", "Claude")
    assert status == 200
    assert "<b>Claude</b>" in html and "<b>claude.ai</b>" in html


def test_local_client_is_named_and_escaped():
    status, html = page("http://localhost:8080/callback", "<i>Antigravity</i>")
    assert status == 200
    assert "&lt;i&gt;Antigravity&lt;/i&gt;" in html
    assert "localhost (застосунок на цьому компʼютері)" in html


def test_client_without_name():
    _, html = page("https://chatgpt.com/connector/oauth/x", None)
    assert "застосунок без назви" in html and "<b>chatgpt.com</b>" in html


def test_expired_link_shows_no_client():
    status, html = page("https://evil.example/cb", "Claude", ttl=-1)
    assert status == 400
    assert "evil.example" not in html
