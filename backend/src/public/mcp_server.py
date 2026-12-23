import logging
import time

from mcp import types
from mcp.server.lowlevel.server import Server

from src.config import settings
from src.db import async_session_maker
from src.generation.prompts import (
    MCP_ABOUT,
    MCP_INSTRUCTIONS,
    MCP_SEARCH_RULES,
    drive_context,
    user_context,
)
from src.generation.render import result_text
from src.generation.tools import TOOLS, Limits
from src.ingestion.schemas import GENERAL
from src.models.mcp_call import McpCall
from src.models.user import User
from src.repository import access

logger = logging.getLogger(__name__)

# Клієнти MCP тримають результати в контексті всю розмову, а Claude Code
# відкидає відповідь інструмента понад ~25 тис. токенів. Із заміру: 37 тис.
# символів пройшло, 64 тис. — ні; фрагмент у середньому ~1 360 символів.
# Фрагмент листа розсилки — до 3,4 тис. символів (медіана 1,1 тис.), тож
# 10 фрагментів — щонайбільше ~34 тис.
LIMITS = Limits(search=8, document_part=30_000, mail_chunks=10)


async def list_tools(_ctx, _params) -> types.ListToolsResult:
    tools = []
    for name, spec in TOOLS.items():
        for decl in spec.declaration.function_declarations or []:
            schema = (
                decl.parameters.json_schema.model_dump(mode="json", exclude_none=True)
                if decl.parameters
                else {"type": "object"}
            )
            tools.append(
                types.Tool(
                    name=name,
                    title=spec.label,
                    description=(decl.description or "")
                    + (MCP_SEARCH_RULES if name == "search_knowledge_base" else ""),
                    input_schema=schema,
                    # Інструменти лише читають. Gemini без цієї позначки
                    # просить підтвердження на кожен виклик.
                    annotations=types.ToolAnnotations(read_only_hint=True),
                )
            )
    tools.append(WHO_AM_I)
    return types.ListToolsResult(tools=tools)


# Лише для MCP (M8): бот кладе картку співрозмовника в системний промпт, а
# веб-чат її не має, і «хто мій ангел» там не працював. Боту ж інструмент
# коштував би опису в кожному запиті без жодної користі.
WHO_AM_I = types.Tool(
    name="who_am_i",
    title="Хто я",
    description=(
        "Картка людини, яка зараз питає, з довідника BEST Lviv: імʼя, статус, "
        "посади, родина, ангел, дата вступу. Клич на питання про «мене»: «хто "
        "мій ангел», «які в мене посади», «у якій я родині», «коли я вступив» — "
        "і щоб звертатись на імʼя. Тут же — у яких дисках BEST Lviv шукає "
        "search_knowledge_base для цієї людини: на «до чого в тебе доступ», «які "
        "диски». Аргументів не має."
    ),
    input_schema={"type": "object", "properties": {}},
    annotations=types.ToolAnnotations(read_only_hint=True),
)


async def save_call(
    ctx, tool: str, args: dict, result: dict, text: str, ms: int
) -> None:
    """Журнал не має ламати відповідь: не записалось — лише рядок у лог.

    MCP-сервіс міграцій не запускає (це робить backend на старті), тож
    одразу після деплою таблиці ще може не бути.
    """
    # Хто питає — з токена, який уже перевірив OAuth-шар SDK.
    token = ctx.request.user.access_token
    try:
        async with async_session_maker() as db:
            db.add(
                McpCall(
                    user_id=int(token.subject),
                    client_id=token.client_id,
                    tool=tool,
                    args=args,
                    # Кілька фрагментів одного документа — один source_id.
                    source_ids=list(
                        dict.fromkeys(r["source_id"] for r in result.get("results", []))
                    ),
                    result_chars=len(text),
                    error=result.get("error"),
                    ms=ms,
                )
            )
            await db.commit()
    except Exception:
        logger.exception("mcp_calls: виклик %s не записано", tool)


async def caller(ctx) -> tuple[dict | None, list[str]]:
    """Те саме, що в боті: користувач токена → запис довідника й доступи."""
    user_id = int(ctx.request.user.access_token.subject)
    async with async_session_maker() as db:
        user = await db.get(User, user_id)
        if user is None:
            return None, [GENERAL]
        return await access.caller(db, ctx.request.app.state.mongo, user)


async def who_am_i(ctx) -> str:
    """Картка людини й її диски — те саме, що бот кладе в системний промпт."""
    user_id = int(ctx.request.user.access_token.subject)
    async with async_session_maker() as db:
        user = await db.get(User, user_id)
        member = None
        if user is not None:
            member, _ = await access.caller(db, ctx.request.app.state.mongo, user)
        drives = await access.drive_facts(db, user_id, member, settings.GOOGLE_DRIVES)
    return f"{user_context(member)}\n\n{drive_context(drives)}"


async def call_tool(ctx, params) -> types.CallToolResult:
    if params.name == WHO_AM_I.name:
        started = time.monotonic()
        text = await who_am_i(ctx)
        ms = round((time.monotonic() - started) * 1000)
        await save_call(ctx, params.name, {}, {}, text, ms)
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])
    spec = TOOLS[params.name]
    deps = ctx.request.app.state
    args = params.arguments or {}
    started = time.monotonic()
    try:
        _, scopes = await caller(ctx)
        result = await spec.run(deps, args, LIMITS, scopes)
    except Exception as exc:
        # Клієнту помилку віддасть SDK, а в журнал вона йде тут.
        ms = round((time.monotonic() - started) * 1000)
        await save_call(ctx, params.name, args, {"error": repr(exc)}, "", ms)
        raise
    ms = round((time.monotonic() - started) * 1000)
    text = result_text(params.name, args, result, LIMITS)
    await save_call(ctx, params.name, args, result, text, ms)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        is_error="error" in result,
    )


mcp = Server(
    # Назва, за якою агент вирішує, чи кликати сервер: «scribe» нічого не каже
    # про BEST, і питання про жаргон осередку йшли повз базу.
    "best-lviv",
    title="BEST Lviv",
    website_url="https://best-lviv.org.ua",
    icons=[
        types.Icon(
            src=f"{settings.PUBLIC_URL}/icon.png",
            mime_type="image/png",
            sizes=["512x512"],
        )
    ],
    description=MCP_ABOUT,
    instructions=MCP_INSTRUCTIONS,
    on_list_tools=list_tools,
    on_call_tool=call_tool,
)
