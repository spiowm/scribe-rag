"""agy веде цикл сам, а інструменти бота бере через внутрішній MCP.

Вмикає `AGY_MCP_URL`. На кожну відповідь створюється власний агент agy
(штатний файл `agents/<імʼя>.md`): промпт бота, жодного вбудованого інструмента
і цей MCP-сервер з випадковим токеном у заголовку. За токеном сервер знаходить,
для кого йде відповідь, тож права на диски, журнал і прогрес ті самі, що й у
власному циклі: виклик виконує `RagChain._dispatch`.
"""

import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from mcp import types
from mcp.server.lowlevel.server import Server

from src.config import settings
from src.generation.render import mcp_tools, result_text
from src.generation.tool_spec import Limits

logger = logging.getLogger(__name__)

# Довший результат інструмента agy ріже до ~10 тис. байтів і пише решту у файл,
# якого агент не читає. Межа не налаштовується (заміряно на 1.2.10 і 1.6.3), тож
# пошук віддається сторінками, а документ — меншими частинами. Кирилиця — 2 байти.
PAGE_BYTES = 9_500
LIMITS = Limits(search=15, document_part=4_600)
SEARCHES = ("search_knowledge_base", "search_mail")
PAGE_RULE = (
    "\nРезультат приходить сторінками, найвлучніше — на першій. Одразу клич "
    "`part` 1, 2 і 3 того самого запиту одним кроком, а не по черзі."
)

SERVER = "scribe"
HEADER = "X-Scribe-Run"
PREFIX = "scribe-run-"
ALLOW = (f"mcp({SERVER}/*)",)


@dataclass
class Session:
    """Одна відповідь: хто виконує виклики і чи дійшов agy до сервера."""

    # (інструмент, аргументи) -> текст для моделі; права вже всередині
    call: Callable[[str, dict], Awaitable[str]]
    connected: bool = False


# Живе в памʼяті: backend — один процес, а сесія не довша за відповідь.
SESSIONS: dict[str, Session] = {}


def _session(ctx) -> Session:
    session = SESSIONS.get(ctx.request.headers.get(HEADER, ""))
    if session is None:
        raise PermissionError("невідомий або завершений запуск")
    return session


def agent_tools() -> list[types.Tool]:
    tools = mcp_tools(dict.fromkeys(SEARCHES, PAGE_RULE))
    for tool in tools:
        # у get_document своя `part`
        tool.input_schema["properties"].setdefault(
            "part", {"type": "integer", "description": "Сторінка результату, від 1"}
        )
    return tools


def pages(tool: str, args: dict, result: dict) -> list[str]:
    """Результат текстом, порізаний на сторінки до PAGE_BYTES."""

    def render(items: list[dict], skip: int) -> str:
        part = {**result, "results": items, "skip": skip}
        return result_text(tool, args, part, LIMITS)

    if tool in SEARCHES and result.get("results"):
        # по цілих фрагментах, щоб кожен лишався зі своїм посиланням
        batches: list[tuple[int, list[dict]]] = [(0, [])]
        for n, item in enumerate(result["results"]):
            skip, batch = batches[-1]
            if batch and len(render([*batch, item], skip).encode()) > PAGE_BYTES:
                batches.append((n, []))
            batches[-1][1].append(item)
        return [render(batch, skip) for skip, batch in batches]
    text = result_text(tool, args, result, LIMITS)
    if len(text.encode()) <= PAGE_BYTES:
        return [text]
    size = PAGE_BYTES // 2
    return [text[i : i + size] for i in range(0, len(text), size)]


async def _list_tools(ctx, _params) -> types.ListToolsResult:
    _session(ctx).connected = True
    return types.ListToolsResult(tools=agent_tools())


async def _call_tool(ctx, params) -> types.CallToolResult:
    text = await _session(ctx).call(params.name, params.arguments or {})
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


def agents_dir() -> Path:
    return Path(settings.AGY_HOME) / ".gemini" / "config" / "agents"


def agent_file(name: str, token: str, system: str) -> str:
    """Опис агента agy. Заголовок — JSON: він же й коректний YAML."""
    head = {
        "name": name,
        "description": "Асистент BEST Lviv",
        # без стандартного промпту (~12 тис. токенів) і вбудованих інструментів
        "excludeDefaultComponents": True,
        "tools": [],
        "mcpServers": [
            {
                "name": SERVER,
                "serverUrl": settings.AGY_MCP_URL,
                "headers": {HEADER: token},
                # інакше модель бачить лише назви й читає схеми з файлів
                "tools": {tool.name: {"eager": True} for tool in mcp_tools()},
            }
        ],
    }
    return f"---\n{json.dumps(head, ensure_ascii=False, indent=1)}\n---\n\n{system}\n"


@contextmanager
def session(
    system: str, call: Callable[[str, dict], Awaitable[str]]
) -> Iterator[tuple[str, Session]]:
    """Реєструє запуск і кладе файл агента; наприкінці токен і файл зникають."""
    token = secrets.token_urlsafe(32)
    name = f"{PREFIX}{secrets.token_hex(6)}"
    # Глобальна тека, а не робоча: у headless агентів з робочої теки agy бачить
    # лише з 1.2.11 (changelog).
    path = agents_dir() / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.write_text(agent_file(name, token, system), encoding="utf-8")
    SESSIONS[token] = current = Session(call)
    try:
        yield name, current
    finally:
        SESSIONS.pop(token, None)
        path.unlink(missing_ok=True)


server = Server(SERVER, on_list_tools=_list_tools, on_call_tool=_call_tool)
# Дефолтний захист SDK пускає лише Host 127.0.0.1 і localhost, тож з мережі
# compose сюди не звернутися навіть із токеном.
app = server.streamable_http_app(
    streamable_http_path="/mcp", stateless_http=True, json_response=True
)


@asynccontextmanager
async def running() -> AsyncIterator[None]:
    """Менеджер сесій SDK на час роботи застосунку; вимкнено — нічого."""
    if not settings.AGY_MCP_URL:
        yield
        return
    # Перезапуск посеред відповіді лишає файл агента з профілем співрозмовника
    for path in agents_dir().glob(f"{PREFIX}*.md"):
        path.unlink(missing_ok=True)
    async with server.session_manager.run():
        yield
