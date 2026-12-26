"""Журнал однієї відповіді: кроки, виклики інструментів, токени й помилки."""

import contextvars
import logging

from src.config import settings
from src.generation.render import result_text
from src.generation.tool_spec import Limits

logger = logging.getLogger(__name__)

# Чим відповіли на цей запит — для інформаційного рядка під повідомленням.
# Контекстна змінна, а не поле класу: RagChain один на застосунок, і два
# одночасні запити перемішали б дані.
LAST_RUN: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "last_run", default=None
)


def current_run() -> dict:
    """Запис про поточний запит. Поза запитом створюємо власний, щоб не писати
    у спільний словник за замовчуванням."""
    run = LAST_RUN.get()
    if run is None:
        run = {}
        LAST_RUN.set(run)
    return run


def new_attempt(run: dict) -> None:
    """Скидає те, що належить одній розмові з моделлю.

    Кожна спроба — нова розмова: «результат вище» в ній ще не існує, а кроки
    невдалої спроби не мають потрапити в «Думання» під відповіддю.
    """
    run.update(steps=0, tools=[], calls=[], seen_calls={}, seen_chunks={})


def add_tokens(run: dict, result: dict) -> None:
    """Складає токени ходу. `delta` — ціна саме цього кроку: лічильник usage
    в agy накопичувальний на розмову, тож різницю рахує AgyProcess."""
    delta = result.get("delta") or {}
    tokens = run.setdefault("tokens", {"input": 0, "cache": 0, "output": 0})
    tokens["input"] += delta.get("input_tokens", 0)
    tokens["cache"] += delta.get("cache_read_tokens", 0)
    tokens["output"] += delta.get("output_tokens", 0)


def note_result(entry: dict, result: dict, limits: Limits) -> None:
    """Що з результату лишається в журналі: розмір, знайдені документи, помилка.

    Сам текст не зберігається — це обсяг і зайві копії персональних даних.
    """
    entry["chars"] = len(result_text(entry["tool"], entry["args"], result, limits))
    if "results" in result:
        # кілька фрагментів одного документа — один source_id
        entry["source_ids"] = list(
            dict.fromkeys(r["source_id"] for r in result["results"])
        )
    if "error" in result:
        entry["error"] = result["error"]


def drop_seen_chunks(run: dict, result: dict) -> int:
    """Фрагменти, які модель уже бачила в цій розмові, замінює посиланням на крок.

    Другий і третій пошук однієї відповіді часто повертають ті самі фрагменти:
    у наскрізній перевірці 06.12 це 0–36% тексту пошуку у відповідях з кількома
    пошуками. Назва й source_id лишаються, щоб модель могла дочитати документ.
    """
    if not isinstance(result.get("results"), list):
        return 0
    shown = run.setdefault("seen_chunks", {})
    step = run.get("steps", 0)
    repeated = 0
    for pos, item in enumerate(result["results"]):
        key = (item.get("source_id"), item.get("text"))
        if key[1] is None:
            continue
        if key in shown:
            repeated += 1
            result["results"][pos] = {
                "source_id": item.get("source_id"),
                "title": item.get("title"),
                "note": f"той самий фрагмент уже є в результатах кроку {shown[key]}",
            }
        else:
            shown[key] = step
    return repeated


def run_record(run: dict, seconds: float) -> dict:
    """Що зберегти біля відповіді, щоб потім розібрати 👎 без повторного прогону."""
    record = {
        "provider": run.get("provider"),
        "model": run.get("model"),
        "fallback": run.get("fallback", False),
        "steps": run.get("steps", 0),
        "seconds": round(seconds, 1),
        "calls": run.get("journal") or [],
    }
    # токени й застарілий вивід бувають лише в agy, помилки — рідкість
    for key in ("tokens", "errors", "stale"):
        if run.get(key):
            record[key] = run[key]
    return record


def log_agy(run: dict, seconds: float) -> None:
    tokens = run.get("tokens") or {}
    logger.info(
        "agy %s: %.1f с, кроків %d, інструменти [%s], токени вхід %d кеш %d вихід %d",
        settings.AGY_MODEL,
        seconds,
        run.get("steps", 0),
        ", ".join(run.get("tools") or []),
        tokens.get("input", 0),
        tokens.get("cache", 0),
        tokens.get("output", 0),
    )
