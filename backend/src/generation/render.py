"""Інструменти та їхні результати для моделі: спільне для бота й MCP."""

import json

from mcp import types

from src.generation.tool_spec import Limits
from src.generation.tools import TOOLS


def mcp_tools(extra: dict[str, str] | None = None) -> list[types.Tool]:
    """Реєстр інструментів у формі MCP; `extra` — дописати до опису за назвою."""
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
                    description=(decl.description or "") + (extra or {}).get(name, ""),
                    input_schema=schema,
                    # Інструменти лише читають. Gemini без цієї позначки
                    # просить підтвердження на кожен виклик.
                    annotations=types.ToolAnnotations(read_only_hint=True),
                )
            )
    return tools


def _attrs(**values) -> str:
    # Екранується лише лапка: читає це модель, а не парсер, і `&amp;` з
    # посилання (`&` є в кожному четвертому) пішло б дослівно у відповідь.
    return " ".join(
        '{}="{}"'.format(k, str(v).replace('"', "&quot;"))
        for k, v in values.items()
        if v is not None and v != ""
    )


def _fragment(item: dict) -> str:
    # Фрагмент чи лист уже був у цій розмові (`journal.drop_seen_chunks`)
    if "note" in item:
        return f"[{item['note']}]"
    # Назва розділу мінетсів — рядком над текстом: сам фрагмент її здебільшого
    # не містить, а без неї не видно, чиї це вибори чи звітність.
    if item.get("section"):
        return f"[розділ: {item['section']}]\n{item['text']}"
    return item["text"]


def search_as_text(results: list[dict]) -> str:
    """Фрагменти, згруповані за документом, у тегах <document>.

    Теги на кожен документ радять і Anthropic, і Google. У JSON модель бачила б
    екрановані переноси й лапки, а title, url і path — у кожному фрагменті знову:
    на 8 фрагментах текст коротший на 13–19%. Markdown-роздільники не годяться:
    сторінки Notion самі повні `#` і `---`.
    """
    docs: dict[str, list[dict]] = {}
    for item in results:
        docs.setdefault(item["source_id"], []).append(item)
    blocks = []
    for index, (source_id, items) in enumerate(docs.items(), 1):
        # Перший фрагмент буває приміткою про повтор, без посилання й шляху.
        first = next((item for item in items if "url" in item), items[0])
        head = _attrs(
            index=index,
            title=first["title"],
            url=first.get("url"),
            path=first.get("path"),
            source_id=source_id,
            last_edited=first.get("last_edited"),
        )
        # Фрагменти одного документа не обовʼязково сусідні — розрив позначено.
        body = "\n\n[…]\n\n".join(_fragment(item) for item in items)
        blocks.append(f"<document {head}>\n{body}\n</document>")
    return "\n\n".join(blocks)


def changed_as_text(result: dict) -> str:
    """Перелік змінених документів: по порожньому тегу на документ."""
    results = result["results"]
    if not results:
        return ""
    lines = [f"Змінених документів: {result['total']}, показано {len(results)}."]
    for item in results:
        head = _attrs(
            title=item["title"],
            url=item["url"],
            path=item.get("path"),
            source_id=item["source_id"],
            last_edited=item["last_edited"],
        )
        lines.append(f"<document {head}/>")
    return "\n".join(lines)


def mail_as_text(result: dict, per_page: int) -> str:
    """Листи розсилки в тегах <letter>: дата, автор і відповіді — атрибутами."""
    results = result["results"]
    if not results:
        return ""
    blocks = []
    # `skip` — скільки листів цієї сторінки вже віддано (`agent_mcp.pages`)
    first = (result.get("page", 1) - 1) * per_page + result.get("skip", 0)
    shown = f"показано {first + 1}–{first + len(results)}"
    if "total" in result:
        blocks.append(f"Усього листів: {result['total']}, {shown}.")
    elif first:
        blocks.append(f"Сторінка {result.get('page', 1)}, {shown}.")
    for index, item in enumerate(results, first + 1):
        head = _attrs(
            index=index,
            title=item["title"],
            url=item.get("url"),
            date=item.get("date"),
            author=item.get("author"),
            replies=item.get("replies"),
            attachments=item.get("attachments"),
            source_id=item["source_id"],
        )
        blocks.append(f"<letter {head}>\n{_fragment(item)}\n</letter>")
    return "\n\n".join(blocks)


def document_as_text(result: dict, source_id: str) -> str:
    head = _attrs(
        title=result["title"],
        url=result["url"],
        path=result.get("path"),
        source_id=source_id,
        last_edited=result.get("last_edited"),
        part=f"{result['part']} з {result['parts_total']}",
    )
    return f"<document {head}>\n{result['text']}\n</document>"


def result_text(tool: str, args: dict, result: dict, limits: Limits) -> str:
    """Результат інструмента так, як його бачить модель; решта — JSON."""
    if tool == "search_knowledge_base" and "results" in result:
        # `total` є лише в переліку змін, у пошуку його немає
        listed = "total" in result
        text = changed_as_text(result) if listed else search_as_text(result["results"])
        return text or "Нічого не знайдено."
    if tool == "search_mail" and "results" in result:
        return mail_as_text(result, limits.mail) or "Нічого не знайдено."
    if tool == "get_document" and "text" in result:
        return document_as_text(result, args.get("source_id", ""))
    return json.dumps(result, ensure_ascii=False, default=str)
