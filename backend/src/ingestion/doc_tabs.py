"""Google Doc з кількома вкладками: текст кожної вкладки під її назвою.

Експорт Drive (markdown, text/plain, HTML) склеює вкладки підряд і губить їхні
назви. У звітностях координаторів вкладка — це посада («Grants», «Wiki»),
а сам текст посади не називає, тож фрагмент «що зроблено» нічий, і пошук його
не знаходить. Тому такий документ читається через Docs API
(`documents.get?includeTabsContent=true`) і збирається в markdown тут.
"""

import re

# Заголовок вкладки в тексті документа. Нарізка ріже по ньому й кладе назву
# в `section` кожного фрагмента (`chunker.split_tabs`).
TAB_HEAD = "# Вкладка «{}»"
TAB_RE = re.compile(r"^# Вкладка «(.+)»$", re.MULTILINE)
# Шлях вкладеної вкладки: «Батьківська › Дочірня».
TAB_SEP = " › "

HEADINGS = {"TITLE": 1, "SUBTITLE": 2} | {f"HEADING_{n}": n for n in range(1, 7)}
# Нумерований список має glyphType, маркований — glyphSymbol.
UNNUMBERED = {"", "NONE", "GLYPH_TYPE_UNSPECIFIED"}


def tab_count(tabs: list[dict]) -> int:
    """Скільки вкладок разом із вкладеними."""
    return sum(1 + tab_count(t.get("childTabs", [])) for t in tabs)


def _all_tabs(tabs: list[dict], parents: tuple[str, ...] = ()):
    """(шлях назв, вкладка) у порядку інтерфейсу: дочірні одразу після батьківської."""
    for tab in tabs:
        path = (*parents, tab.get("tabProperties", {}).get("title", "").strip())
        yield path, tab
        yield from _all_tabs(tab.get("childTabs", []), path)


def _inline(el: dict) -> str:
    if run := el.get("textRun"):
        text = run.get("content", "")
        url = run.get("textStyle", {}).get("link", {}).get("url")
        core = text.rstrip("\n")
        if url and core.strip() and core.strip() != url:
            return f"[{core}]({url})" + text[len(core) :]
        return text
    # «розумні чипи»: людина, файл Drive, дата
    if person := el.get("person"):
        props = person.get("personProperties", {})
        return props.get("name") or props.get("email", "")
    if link := el.get("richLink"):
        props = link.get("richLinkProperties", {})
        return f"[{props.get('title', '')}]({props.get('uri', '')})"
    if date := el.get("dateElement"):
        return date.get("dateElementProperties", {}).get("displayText", "")
    return ""  # картинки, виноски, розриви сторінок тексту не мають


def _bullet(bullet: dict, lists: dict, counters: dict) -> str:
    """Маркер пункту: «- » або номер, як у документі («3. »), з відступом рівня."""
    list_id, depth = bullet.get("listId", ""), bullet.get("nestingLevel", 0)
    props = lists.get(list_id, {}).get("listProperties", {})
    levels = props.get("nestingLevels", [])
    level = levels[depth] if depth < len(levels) else {}
    # пункт вищого рівня починає нумерацію глибших заново
    for key in [k for k in counters if k[0] == list_id and k[1] > depth]:
        del counters[key]
    n = counters.get((list_id, depth), level.get("startNumber", 1) - 1) + 1
    counters[(list_id, depth)] = n
    mark = "- " if level.get("glyphType", "") in UNNUMBERED else f"{n}. "
    return "  " * depth + mark


def _paragraph(p: dict, lists: dict, counters: dict) -> str:
    text = "".join(_inline(el) for el in p.get("elements", []))
    # \v — перенос рядка всередині абзацу (Shift+Enter)
    text = text.replace("\v", "\n").strip()
    # номер рахується й для порожнього пункту: так нумерує сам документ
    mark = _bullet(p["bullet"], lists, counters) if "bullet" in p else ""
    if not text:
        return ""
    style = p.get("paragraphStyle", {}).get("namedStyleType", "")
    if level := HEADINGS.get(style):
        return "#" * level + " " + text
    return mark + text


def _table(table: dict, lists: dict, counters: dict) -> str:
    rows = []
    for row in table.get("tableRows", []):
        cells = [
            " ".join(b for b in _blocks(c.get("content", []), lists, counters) if b)
            .replace("\n", " ")
            .replace("|", "\\|")
            for c in row.get("tableCells", [])
        ]
        rows.append("| " + " | ".join(cells) + " |")
        if len(rows) == 1:
            rows.append("|" + " --- |" * len(cells))
    return "\n".join(rows)


def _blocks(content: list[dict], lists: dict, counters: dict) -> list[str]:
    """Рядки markdown; `counters` — поточні номери пунктів {(список, рівень): n}."""
    out = []
    for el in content:
        if "paragraph" in el:
            out.append(_paragraph(el["paragraph"], lists, counters))
        elif "table" in el:
            out += ["", _table(el["table"], lists, counters), ""]
        # tableOfContents лише повторює заголовки, sectionBreak тексту не має
    return out


def _tab_text(tab: dict) -> str:
    doc = tab.get("documentTab") or {}
    lines = _blocks(doc.get("body", {}).get("content", []), doc.get("lists", {}), {})
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def tabs_markdown(document: dict) -> str:
    """Відповідь `documents.get?includeTabsContent=true` → markdown з вкладками."""
    parts = []
    for path, tab in _all_tabs(document.get("tabs", [])):
        body = _tab_text(tab)
        head = TAB_HEAD.format(TAB_SEP.join(path))
        parts.append(f"{head}\n\n{body}" if body else head)
    return "\n\n".join(parts)
