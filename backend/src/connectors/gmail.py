"""Скринька бота в Gmail: лише читання (`gmail.readonly`).

Токен — OAuth користувача `assistant.bot@`, а не сервісний акаунт: делегування
на домен дало б доступ до пошти всіх скриньок домену. Отримати токен:

    python -m src.connectors.gmail authorize client.json gmail-token.b64

`client.json` — OAuth-клієнт типу Desktop app з проєкту Google Cloud у
Workspace (екран згоди Internal: зовнішній застосунок у режимі Testing
видає refresh-токен на 7 днів). Вміст `gmail-token.b64` іде в `GMAIL_TOKEN_JSON`.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials

from src.connectors.gdrive import _retryable

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GmailConnector:
    MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"

    def __init__(self, token: dict):
        self._creds = Credentials.from_authorized_user_info(token, scopes=SCOPES)
        self._client = httpx.AsyncClient(timeout=60)
        self._lock = asyncio.Lock()

    async def _get(self, url: str, params: dict) -> dict:
        attempts = 5
        for attempt in range(attempts):
            try:
                async with self._lock:
                    if not self._creds.valid:
                        await asyncio.to_thread(self._creds.refresh, GoogleRequest())
                headers = {"Authorization": f"Bearer {self._creds.token}"}
                response = await self._client.get(url, headers=headers, params=params)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPStatusError, httpx.TransportError) as e:
                retryable = isinstance(e, httpx.TransportError) or _retryable(
                    e.response
                )
                if not retryable or attempt == attempts - 1:
                    raise
                await asyncio.sleep(2**attempt)
        raise RuntimeError("Не вдалося виконати запит після кількох спроб")

    async def list_ids(self, query: str) -> list[str]:
        """Id листів скриньки за пошуковим запитом Gmail, усі сторінки."""
        params = {"q": query, "maxResults": 500}
        ids: list[str] = []
        while True:
            data = await self._get(self.MESSAGES_URL, params)
            ids.extend(m["id"] for m in data.get("messages", []))
            token = data.get("nextPageToken")
            if not token:
                return ids
            params["pageToken"] = token

    async def get_raw(self, gmail_id: str) -> tuple[bytes, str]:
        """Лист цілим (RFC 822) і id його треду в цій скриньці."""
        data = await self._get(f"{self.MESSAGES_URL}/{gmail_id}", {"format": "raw"})
        return base64.urlsafe_b64decode(data["raw"]), data["threadId"]

    async def close(self) -> None:
        await self._client.aclose()


def authorize(client_file: str, out_file: str) -> None:
    """Вхід у браузері, refresh-токен у файл (base64 JSON `authorized_user`)."""
    client = json.load(open(client_file))["installed"]
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(16)
    received: dict[str, list[str]] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.update(parse_qs(urlparse(self.path).query))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Готово, вкладку можна закрити.".encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    url = f"{AUTH_URL}?" + urlencode(
        {
            "client_id": client["client_id"],
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    print(f"Увійдіть як скринька бота:\n{url}")
    webbrowser.open(url)
    while "code" not in received and "error" not in received:
        server.handle_request()
    server.server_close()
    if received.get("state", [""])[0] != state or "code" not in received:
        raise SystemExit(f"Вхід не вдався: {received.get('error', ['state'])[0]}")
    token = httpx.post(
        TOKEN_URL,
        data={
            "code": received["code"][0],
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=30,
    ).json()
    if "refresh_token" not in token:
        raise SystemExit(f"Google не видав refresh-токен: {token.get('error')}")
    info = {
        "type": "authorized_user",
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "refresh_token": token["refresh_token"],
    }
    fd = os.open(out_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(base64.b64encode(json.dumps(info).encode()).decode())
    print(f"Токен записано в {out_file}: його вміст — значення GMAIL_TOKEN_JSON.")


def _main() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.connectors.gmail")
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("authorize", help="отримати refresh-токен скриньки")
    auth.add_argument("client", help="JSON OAuth-клієнта типу Desktop app")
    auth.add_argument("out", help="куди записати токен (base64)")
    args = parser.parse_args()
    authorize(args.client, args.out)


if __name__ == "__main__":
    _main()
