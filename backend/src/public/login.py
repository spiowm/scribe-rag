import secrets
import time
import ipaddress
import unicodedata
from html import escape
from urllib.parse import urlsplit

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri

from src.config import settings
from src.db import async_session_maker
from src.public.oauth import CODE_TTL, Pending, provider
from src.repository import login_codes

router = APIRouter()

# Відкриває бота й одразу надсилає /start mcp_login — бот відповідає кодом.
BOT_LINK = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start=mcp_login"

PAGE = """<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Вхід — BEST Lviv</title>
<link rel="icon" type="image/png" href="/icon.png">
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 26rem; margin: 3rem auto;
         padding: 0 1rem; line-height: 1.5; }}
  input, button {{ font-size: 1.2rem; padding: .6rem; width: 100%;
                   box-sizing: border-box; margin-top: .5rem; }}
  input {{ letter-spacing: .2em; text-transform: uppercase; }}
  .error {{ color: #b00020; }}
  .button {{ display: block; text-align: center; padding: .6rem;
             background: #229ed9; color: #fff; text-decoration: none;
             border-radius: .4rem; }}
</style>
</head>
<body>
<h1>Вхід до бази BEST Lviv</h1>
{body}
</body>
</html>"""

FORM = """{client}
<p>Отримай код у Telegram-боті BEST Lviv і встав його сюди.</p>
<p><a class="button" href="{bot_link}" target="_blank" rel="noopener">
Відкрити бота й отримати код</a></p>
{error}
<form method="post">
  <input type="hidden" name="pending" value="{pending}">
  <input name="code" autocomplete="one-time-code" autofocus required>
  <button type="submit">Увійти</button>
</form>"""

EXPIRED = """<p class="error">Посилання для входу застаріло або вже використане.
Почни підключення заново там, звідки прийшов.</p>"""


# Хто просить доступ і куди піде код. Реєстрація клієнтів відкрита (DCR), тож
# без цього зловмисник міг би зареєструвати клієнта зі своїм redirect_uri і
# надіслати людині справжнє посилання на цю сторінку (A5 з аудиту доступів).
CLIENT = """<p>Доступ до бази просить <b>«<bdi>{name}</bdi>»</b>. Після входу
браузер перейде на <b><bdi>{host}</bdi></b>.</p>
<p>Якщо ти зараз нічого не підключаєш, закрий цю сторінку й не вводь код.</p>"""

# Сторінку не можна вбудовувати: у чужому iframe рядок про клієнта легко
# перекрити, лишивши видимими поле коду й кнопку.
HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Cache-Control": "no-store",
}
NAME_MAX = 60


def _local(host: str) -> bool:
    if host.rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _target(redirect_uri: str) -> str:
    """Куди піде код: хост для https і локальних застосунків, інакше зі схемою.

    `http://` на чужий хост чи власна схема застосунку (`app://claude.ai`)
    без схеми виглядали б як звичайний https-домен.
    """
    parts = urlsplit(redirect_uri)
    host = parts.hostname or ""
    if host and _local(host):
        return f"{host} (застосунок на цьому компʼютері)"
    if parts.scheme == "https" and host:
        return host if parts.port in (None, 443) else f"{host}:{parts.port}"
    return f"{parts.scheme}://{host}" if host else f"{parts.scheme}:"


def _name(raw: str | None) -> str:
    """Назву задає сам клієнт: без керівних і невидимих символів (зокрема
    перемикачів напрямку тексту), стиснуті пробіли, не довша за NAME_MAX."""
    text = "".join(c for c in raw or "" if unicodedata.category(c) not in ("Cc", "Cf"))
    text = " ".join(text.split())
    if len(text) > NAME_MAX:
        text = text[: NAME_MAX - 1] + "…"
    return text or "застосунок без назви"


def _client(entry: Pending) -> str:
    return CLIENT.format(
        name=escape(_name(entry.client_name)),
        host=escape(_target(str(entry.params.redirect_uri))),
    )


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(body=body), status_code=status, headers=HEADERS)


def _form(pending: str, entry: Pending, error: str = "") -> HTMLResponse:
    error_html = f'<p class="error">{escape(error)}</p>' if error else ""
    body = FORM.format(
        client=_client(entry),
        pending=escape(pending),
        error=error_html,
        bot_link=BOT_LINK,
    )
    return _page(body)


def _alive(pending: str) -> Pending | None:
    entry = provider.pending.get(pending)
    return entry if entry is not None and entry.expires_at > time.time() else None


@router.get("/login")
async def login_form(pending: str):
    entry = _alive(pending)
    if entry is None:
        return _page(EXPIRED, 400)
    return _form(pending, entry)


@router.post("/login")
async def login_submit(pending: str = Form(), code: str = Form()):
    if _alive(pending) is None:
        return _page(EXPIRED, 400)

    async with async_session_maker() as db:
        user_id = await login_codes.take(db, code)
    # Поки код перевірявся, вхід міг завершитися другим запитом (подвійний
    # клік) або застаріти: тоді pending уже немає, і pop дав би 500.
    entry = _alive(pending)
    if entry is None:
        return _page(EXPIRED, 400)
    if user_id is None:
        return _form(
            pending, entry, "Код не підходить або вже прострочений. Попроси новий."
        )

    provider.pending.pop(pending, None)
    auth_code = secrets.token_urlsafe(32)
    provider.codes[auth_code] = AuthorizationCode(
        code=auth_code,
        scopes=[],
        expires_at=time.time() + CODE_TTL,
        client_id=entry.client_id,
        code_challenge=entry.params.code_challenge,
        redirect_uri=entry.params.redirect_uri,
        redirect_uri_provided_explicitly=entry.params.redirect_uri_provided_explicitly,
        resource=entry.params.resource,
        subject=str(user_id),
    )
    redirect = construct_redirect_uri(
        str(entry.params.redirect_uri), code=auth_code, state=entry.params.state
    )
    return RedirectResponse(redirect, status_code=302)
