"""Вибір реакції (стікер чи фото-мем) мовною моделлю з пулу кандидатів.

Формула схожості впізнає тему й імена, але не жарт: «Роборейс» → «ЄБАТЬ
МАРСОХІД» вона не знайде. Модель читає описи кандидатів і обирає один.
На 371 реальному запиті оцінка судді: прийнятна реакція в 84% запитів
проти 25% у формули, яка мовчить, коли не впевнена.
"""

import asyncio
import json
import logging

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

# Довгий опис не додає сенсу, а лише токени: 45 кандидатів по 400 символів.
DESCRIPTION_LIMIT = 400
# Основна модель влучніша, але інколи думає понад 10 с. Запасна стартує
# одночасно з нею, і її вибір береться, якщо основна не встигла.
PRIMARY_WAIT = 4.5

PROMPT = """Ти добираєш реакцію для Telegram-бота BEST Lviv (студентська організація при Львівській політехніці; свій жаргон: борд, фули, бейбі, кортіма, ІЯК, бек, ефар, лейжер, мінетси). Користувач написав боту повідомлення. Поки бот готує текстову відповідь, він надсилає один стікер або фото-мем. Усе зроблено з внутрішніх мемів осередку, на багатьох обличчя конкретних людей.

Обери з кандидатів один, який найкраще пасує як реакція саме на це повідомлення: тема, людина, настрій або жарт, який людина з BEST Lviv зрозуміє. Перевага очевидному зв'язку: якщо згадано людину, її стікер чи мем зазвичай найкращий. Фото-мем обирай, коли він влучніший за стікери. Загальну реакцію (розділ «Загальні реакції») бери лише тоді, коли нічого конкретного не пасує. -1 став лише тоді, коли кожен кандидат був би дивним, оманливим чи образливим.

Повідомлення: {question}

{candidates}"""

SCHEMA = {
    "type": "object",
    "properties": {"pick": {"type": "integer"}},
    "required": ["pick"],
}


class MediaPicker:
    def __init__(self, client: genai.Client, models: list[tuple[str, str]]) -> None:
        """models — пари (модель, рівень думання): основна, далі запасні."""
        self.client = client
        self.models = [
            (
                model,
                types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_json_schema=SCHEMA,
                    temperature=0,
                    thinking_config=types.ThinkingConfig(thinking_level=thinking),
                ),
            )
            for model, thinking in models
        ]

    async def _ask(
        self, model: str, config: types.GenerateContentConfig, prompt: str, total: int
    ) -> int | None:
        response = await self.client.aio.models.generate_content(
            model=model, contents=prompt, config=config
        )
        pick = json.loads(response.text)["pick"]
        if not isinstance(pick, int) or not 0 <= pick < total:
            return None
        return pick

    async def choose(
        self, question: str, sections: list[tuple[str, list[str]]]
    ) -> int | None:
        """Наскрізний номер обраного опису серед усіх розділів або None."""
        lines, total = [], 0
        for title, descriptions in sections:
            if not descriptions:
                continue
            lines.append(f"## {title}")
            for text in descriptions:
                flat = " ".join(text.split())[:DESCRIPTION_LIMIT]
                lines.append(f"{total}. {flat}")
                total += 1
        if not total:
            return None
        prompt = PROMPT.format(question=question, candidates="\n".join(lines))
        tasks = [
            asyncio.create_task(self._ask(model, config, prompt, total))
            for model, config in self.models
        ]
        try:
            await asyncio.wait(tasks[:1], timeout=PRIMARY_WAIT)
            for model, task in zip([m for m, _ in self.models], tasks, strict=True):
                if task is tasks[0] and not task.done():
                    logger.info("%s не встигла за %.1f с", model, PRIMARY_WAIT)
                    continue
                try:
                    pick = await task
                except Exception as exc:
                    logger.warning("%s не відповіла (%s)", model, type(exc).__name__)
                    continue
                if pick is not None:
                    return pick
            return None
        finally:
            for task in tasks:
                task.cancel()
