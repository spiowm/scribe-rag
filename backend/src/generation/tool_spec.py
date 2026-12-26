"""Спільне для всіх інструментів: опис інструмента, ліміти, розбір аргументів."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from google.genai import types


@dataclass(frozen=True)
class Limits:
    """Скільки інструменти віддають за раз — залежить від того, хто питає.

    Бот викидає результати інструментів після кожної відповіді, а MCP-клієнт
    тримає їх у контексті всю розмову, тож йому потрібні менші порції.
    """

    search: int = 25  # фрагментів на основний запит і на кожен термін окремо
    document_part: int = 60_000  # символів у частині документа, ~20 тис. токенів
    changed: int = 100  # документів у переліку змін: за тиждень їх 25–150
    mail: int = 10  # листів розсилки
    mail_chunks: int = 20  # фрагментів у цих листах разом


@dataclass(frozen=True)
class ToolSpec:
    """Усе про один інструмент в одному місці.

    Раніше це знання було розкидане: декларація тут, маршрутизація й назва для
    людини в chain.py, емодзі в роутері. Додати інструмент означало чотири
    правки в трьох файлах — і одну з них ми справді забули, отримавши дубль
    декларації, на якому впав API.
    """

    declaration: types.Tool
    # (залежності, аргументи, ліміти, scopes) -> результат. Залежності — будь-що
    # з .qdrant, .mail і .mongo: у бота це RagChain, у MCP — app.state. scopes —
    # що користувачу можна бачити в базі знань; довідника й розсилки не стосується.
    run: Callable[[Any, dict, Limits, list[str]], Awaitable[dict]]
    label: str  # як дія зветься для людини: «Пошук в базі»
    icon: str  # для згорнутого блока в повідомленні
    arg: str | None = None  # який аргумент показати поруч із назвою
    # Коли одного аргумента мало (у query_members їх вісім), опис збирається так.
    describe: Callable[[dict], str] | None = None


def name_list(value: Any) -> list[str]:
    """`terms` від моделі: замість списку буває один рядок, а в списку — числа."""
    if value is None:
        return []
    items = value if isinstance(value, list | tuple) else [value]
    return [str(item) for item in items if str(item).strip()]
