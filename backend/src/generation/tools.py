"""Реєстр інструментів моделі: бот, agy і MCP беруть їх звідси."""

from src.generation.knowledge_tools import (
    GET_DOCUMENT_TOOL,
    SEARCH_TOOL,
    run_get_document,
    run_search,
    search_label,
)
from src.generation.mail_tools import SEARCH_MAIL_TOOL, mail_label, run_search_mail
from src.generation.member_tools import (
    FIND_BY_POSITION_TOOL,
    FIND_PERSON_TOOL,
    QUERY_MEMBERS_TOOL,
    members_label,
    run_find_by_position,
    run_find_person,
    run_query_members,
)
from src.generation.tool_spec import ToolSpec


def _by_name(*specs: ToolSpec) -> dict[str, ToolSpec]:
    """Ключ беремо з декларації, щоб реєстр не розійшовся з тим, що бачить модель."""
    registry: dict[str, ToolSpec] = {}
    for spec in specs:
        for decl in spec.declaration.function_declarations or []:
            if decl.name:
                registry[decl.name] = spec
    return registry


TOOLS = _by_name(
    ToolSpec(
        declaration=SEARCH_TOOL,
        run=lambda deps, args, limits, scopes: run_search(
            deps.qdrant, args, limits, scopes
        ),
        label="Пошук в базі",
        icon="🔎",
        describe=search_label,
    ),
    ToolSpec(
        declaration=SEARCH_MAIL_TOOL,
        run=lambda deps, args, limits, _scopes: run_search_mail(
            deps.mail, args, limits.mail, limits.mail_chunks
        ),
        label="Пошук у розсилці",
        icon="📨",
        describe=mail_label,
    ),
    ToolSpec(
        declaration=FIND_PERSON_TOOL,
        run=lambda deps, args, _limits, _scopes: run_find_person(
            deps.mongo, args.get("name", "")
        ),
        label="Перегляд профілю",
        icon="👤",
        arg="name",
    ),
    ToolSpec(
        declaration=FIND_BY_POSITION_TOOL,
        run=lambda deps, args, _limits, _scopes: run_find_by_position(
            deps.mongo, args.get("position", "")
        ),
        label="Пошук за посадою",
        icon="🏷",
        arg="position",
    ),
    ToolSpec(
        declaration=GET_DOCUMENT_TOOL,
        # документ читається з Postgres, залежності тут не потрібні
        run=lambda _deps, args, limits, scopes: run_get_document(
            args.get("source_id", ""),
            args.get("part"),
            limits.document_part,
            scopes,
        ),
        label="Читання документа",
        icon="📄",
    ),
    ToolSpec(
        declaration=QUERY_MEMBERS_TOOL,
        run=lambda deps, args, _limits, _scopes: run_query_members(deps.mongo, args),
        label="Перегляд інфобука",
        icon="📊",
        describe=members_label,
    ),
)

# Те, що йде в модель: порядок збережено, бо dict пам'ятає порядок вставки.
DECLARATIONS = [spec.declaration for spec in TOOLS.values()]
