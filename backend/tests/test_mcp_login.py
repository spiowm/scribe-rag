"""Сторінка входу MCP показує, хто просить доступ і куди піде код (A5)."""

import asyncio
import time

from mcp.server.auth.provider import AuthorizationParams
from pydantic import AnyUrl

from src.public import login
from src.public.oauth import Pending, provider


def page(redirect: str, name: str | None, ttl: float = 60) -> tuple[int, str, dict]:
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
    return response.status_code, bytes(response.body).decode(), dict(response.headers)


def test_shows_client_name_and_redirect_host():
    status, html, headers = page("https://claude.ai/api/mcp/auth_callback", "Claude")
    assert status == 200
    assert "«<bdi>Claude</bdi>»" in html and "<bdi>claude.ai</bdi>" in html
    assert headers["x-frame-options"] == "DENY"


def test_local_client_is_named_and_escaped():
    status, html, _ = page("http://localhost:8080/callback", "<i>Antigravity</i>")
    assert status == 200
    assert "&lt;i&gt;Antigravity&lt;/i&gt;" in html
    assert "localhost (застосунок на цьому компʼютері)" in html


def test_client_without_name():
    _, html, _ = page("https://chatgpt.com/connector/oauth/x", " \u200b ")
    assert "застосунок без назви" in html and "<bdi>chatgpt.com</bdi>" in html


def test_expired_link_shows_no_client():
    status, html, _ = page("https://evil.example/cb", "Claude", ttl=-1)
    assert status == 400
    assert "evil.example" not in html


def test_target_does_not_pass_for_an_https_domain():
    cases = {
        "http://claude.ai/cb": "http://claude.ai",
        "evilapp://claude.ai/cb": "evilapp://claude.ai",
        "https://claude.ai@evil.example/cb": "evil.example",
        "https://claude.ai:8443/cb": "claude.ai:8443",
        "http://127.0.0.2:9/cb": "127.0.0.2 (застосунок на цьому компʼютері)",
    }
    for url, shown in cases.items():
        assert f"<bdi>{shown}</bdi>" in page(url, "Claude")[1], url


def test_name_without_direction_overrides_and_bounded():
    _, html, _ = page("https://claude.ai/cb", "\u202e" + "x" * 200)
    assert "\u202e" not in html
    assert "x" * 59 + "…" in html and "x" * 60 not in html
