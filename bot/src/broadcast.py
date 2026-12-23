"""Разова розсилка від імені бота за списком telegram_id. Запускає власник руками.

    BOT_TOKEN=… uv run python -m src.broadcast people.csv message.html [--check | --send]

Без прапорців — сухий прогін без мережі: скільки людей і який текст. `--check`
питає Телеграм про досяжність дією «друкує…»: повідомлення й сповіщення немає,
напис на кілька секунд видно лише тому, в кого чат із ботом відкритий саме
зараз. `--send` надсилає.

people.csv: колонка `telegram_id` і необов'язкова `linked` (1 — членство вже
підтверджено; решті під текстом іде кнопка «Поділитись своїм номером»).

Бот не може писати першим: хто його не запускав, для того Телеграм повертає
«chat not found», тож дійде лише до тих, хто колись натиснув Start.

Журнал `<message>.journal.csv` лежить поруч із текстом і пишеться після кожної
людини. Повторний запуск із тим самим текстом нікому не пише вдруге; ще раз
пробує лише `error`. `unknown` — обрив зв'язку, коли повідомлення могло й дійти:
щоб повторити й таких, треба прибрати їхні рядки з журналу.
"""

import argparse
import asyncio
import csv
import os
import sys
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

# Телеграм дозволяє близько 30 повідомлень на секунду, а цим же токеном
# паралельно відповідає сам бот.
PAUSE = 0.1
LIMIT = 4096
FIELDS = ["time", "action", "telegram_id", "result", "detail"]
RETRY = "error"
CONTACT = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Поділитись своїм номером", request_contact=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


def read_people(path: Path) -> dict[int, bool]:
    """telegram_id → чи членство вже підтверджено; повтори зливаються."""
    people: dict[int, bool] = {}
    with path.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            chat_id = int(row["telegram_id"])
            people[chat_id] = people.get(chat_id, False) or row.get("linked") == "1"
    return people


def already_sent(journal: Path) -> set[int]:
    if not journal.exists():
        return set()
    with journal.open(newline="", encoding="utf-8") as file:
        return {
            int(row["telegram_id"])
            for row in csv.DictReader(file)
            if row["action"] == "send" and row["result"] != RETRY
        }


async def attempt(call: Callable[[], Awaitable[object]]) -> tuple[str, str]:
    """Один виклик Телеграма → (підсумок, пояснення). Помилка в самому тексті
    піднімається далі: вона однакова для всіх, і розсилку треба зупинити."""
    while True:
        try:
            await call()
            return "ok", ""
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
        except TelegramForbiddenError as exc:
            text = exc.message
            if "blocked" in text:
                return "blocked", text
            return ("not_started" if "initiate" in text else "unreachable"), text
        except TelegramBadRequest as exc:
            text = exc.message
            if "chat not found" in text:
                return "not_started", text
            if "parse" in text or "too long" in text or "empty" in text:
                raise
            return RETRY, text
        except (TelegramNetworkError, TelegramServerError) as exc:
            return "unknown", exc.message


async def run(
    bot: Bot, people: dict[int, bool], text: str, journal: Path, action: str
) -> Counter:
    done = already_sent(journal) if action == "send" else set()
    results: Counter = Counter()
    fresh = not journal.exists()
    with journal.open("a", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS)
        if fresh:
            writer.writeheader()
        for chat_id, linked in people.items():
            if chat_id in done:
                results["уже було"] += 1
                continue
            if action == "send":
                result, detail = await attempt(
                    lambda: bot.send_message(
                        chat_id,
                        text,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=None if linked else CONTACT,
                    )
                )
            else:
                result, detail = await attempt(
                    lambda: bot.send_chat_action(chat_id, "typing")
                )
            results[result] += 1
            writer.writerow(
                {
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "action": action,
                    "telegram_id": chat_id,
                    "result": result,
                    "detail": detail,
                }
            )
            # Обрив посередині не має губити, кому вже написано.
            file.flush()
            await asyncio.sleep(PAUSE)
    return results


async def main() -> None:
    parser = argparse.ArgumentParser(description="Розсилка від імені бота")
    parser.add_argument("people", type=Path)
    parser.add_argument("message", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_const", const="check", dest="action")
    mode.add_argument("--send", action="store_const", const="send", dest="action")
    args = parser.parse_args()

    people = read_people(args.people)
    text = args.message.read_text(encoding="utf-8").strip()
    journal = args.message.with_suffix(".journal.csv")
    if not text or len(text) > LIMIT:
        sys.exit(f"Текст порожній або довший за {LIMIT} символів")
    left = len(people.keys() - already_sent(journal))
    print(
        f"Людей: {len(people)}, з них підтверджених {sum(people.values())}; "
        f"ще не писали: {left}\nЖурнал: {journal}\n\n{text}\n"
    )
    if args.action is None:
        print("Сухий прогін. Далі: --check (досяжність) або --send.")
        return

    async with Bot(token=os.environ["BOT_TOKEN"]) as bot:
        username = (await bot.me()).username
        what = "НАДІСЛАТИ" if args.action == "send" else "перевірити досяжність"
        if input(f"{what} від @{username}? Введи нік бота: ").strip() != username:
            sys.exit("Скасовано")
        print(dict(await run(bot, people, text, journal, args.action)))


if __name__ == "__main__":
    asyncio.run(main())
