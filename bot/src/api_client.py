import json
import logging
from contextvars import ContextVar

import httpx

from src.config import settings

from src.schemas import (
    ChatRequest,
    ChatResponse,
    DocumentSearchResponse,
    LinkRequest,
    StickerSearchResponse,
    UserResponse,
)

logger = logging.getLogger(__name__)

# Нік того, чий апдейт зараз обробляється: за ним бекенд упізнає нову людину,
# з якої б команди вона не почала. Ставить `Sender`, None — ніхто конкретний.
SENDER_NICK: ContextVar[str | None] = ContextVar("sender_nick", default=None)


async def _add_nick(request: httpx.Request) -> None:
    nick = SENDER_NICK.get()
    if nick is not None:
        request.headers["X-Telegram-Username"] = nick


class ApiClient:
    def __init__(self, base_url: str, timeout: float = 180.0):
        # AsyncClient тримає пул з'єднань, створюється один раз
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(10.0, read=timeout),
            headers={"X-Internal-Token": settings.INTERNAL_API_TOKEN},
            event_hooks={"request": [_add_nick]},
        )

    async def started(self, telegram_id: int, source: str | None) -> None:
        """Записує натискання Start, навіть якщо номера людина не дасть."""
        response = await self._client.post(
            "/auth/start", json={"telegram_id": telegram_id, "source": source}
        )
        response.raise_for_status()

    async def link(
        self, telegram_id: int, telegram_username: str, phone: str
    ) -> UserResponse | None:
        request = LinkRequest(
            telegram_id=telegram_id,
            telegram_username=telegram_username,
            phone=phone,
        )
        response = await self._client.post("/auth/link", json=request.model_dump())
        if response.status_code == 403:
            return None
        response.raise_for_status()

        return UserResponse.model_validate(response.json())

    async def me(
        self, telegram_id: int, telegram_username: str
    ) -> UserResponse | None:
        """None — бекенд не впізнав людину, потрібен номер. Нік він запам'ятовує."""
        response = await self._client.post(
            "/auth/me",
            json={"telegram_id": telegram_id, "telegram_username": telegram_username},
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return UserResponse.model_validate(response.json())

    async def new_session(self, telegram_id: int) -> bool:
        """False — номер не підтверджено."""
        response = await self._client.post(
            "/chat/session/new", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return False
        response.raise_for_status()
        return True

    async def rate(self, telegram_id: int, message_id: int, value: int) -> bool:
        """Вертає False, якщо бекенд не знайшов такої відповіді в цього юзера."""
        response = await self._client.post(
            "/chat/rate",
            json={
                "telegram_id": telegram_id,
                "message_id": message_id,
                "value": value,
            },
        )
        if response.status_code == 404:
            return False
        response.raise_for_status()
        return True

    async def stats(self, telegram_id: int) -> dict | None:
        """Зведення для власника. None — бекенд не визнав цей id адміном."""
        response = await self._client.post(
            "/admin/stats", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()

    async def admin_call(self, path: str, telegram_id: int, **body) -> dict:
        """Виклик адмінського API. Помилку бекенда вертає як {"error": detail}."""
        response = await self._client.post(
            f"/admin/{path}", json={"telegram_id": telegram_id, **body}
        )
        if response.is_error:
            # 5xx (збій Drive API) теж доходить до власника, а не губиться в лозі
            try:
                detail = response.json().get("detail")
            except ValueError:  # 500 від FastAPI — простий текст
                detail = None
            return {"error": detail or str(response.status_code)}
        return response.json()

    async def drives(self, telegram_id: int) -> dict | None:
        """Де бот шукає для людини (`drive_view` бекенда). None — номер ще не
        підтверджено."""
        response = await self._client.post(
            "/drives/", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()

    async def toggle_drive(self, telegram_id: int, drive_id: str) -> dict | None:
        """Те саме, що `drives`, після перемикання. None — доступу до диска
        немає (або номер не підтверджено)."""
        response = await self._client.post(
            "/drives/toggle", json={"telegram_id": telegram_id, "drive_id": drive_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()

    async def toggle_stickers(self, telegram_id: int) -> bool | None:
        """Перемикає стікер чи мем перед відповіддю; новий стан. None — номер
        не підтверджено."""
        response = await self._client.post(
            "/chat/stickers", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()["enabled"]

    async def card_question(self, telegram_id: int, key: str) -> str:
        """Питання про людину з картки інфобук-бота. HTTPStatusError 403 —
        номер ще не підтверджено, 404 — такої людини в довіднику немає."""
        response = await self._client.post(
            "/chat/card", json={"telegram_id": telegram_id, "key": key}
        )
        response.raise_for_status()
        return response.json()["question"]

    async def digest(self, telegram_id: int) -> dict | None:
        """Тижневий звіт (`report`) і чи ввімкнена розсилка (`enabled`). None —
        номер не підтверджено."""
        response = await self._client.post(
            "/digest/", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()

    async def set_digest(self, telegram_id: int, enabled: bool) -> bool | None:
        response = await self._client.post(
            "/digest/set", json={"telegram_id": telegram_id, "enabled": enabled}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()["enabled"]

    async def next_digest(self) -> dict:
        """Кому зараз надіслати звіт за розкладом; `telegram_id` None — нікому."""
        response = await self._client.post("/digest/next")
        response.raise_for_status()
        return response.json()

    async def chat_stream(
        self,
        message: str,
        telegram_id: int,
        telegram_username: str,
        bot_id: int | None = None,
        source: str | None = None,
    ):
        """Віддає події одна за одною: статуси, потім відповідь. Нік бекенд
        запам'ятовує: в інфобуці він застаріває."""
        payload = {
            "telegram_id": telegram_id,
            "telegram_username": telegram_username,
            "message": message,
            "bot_id": bot_id,
            "source": source,
        }
        async with self._client.stream("POST", "/chat/stream", json=payload) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.strip():
                    yield json.loads(line)

    async def chat(self, message: str, telegram_id: int) -> str | None:
        request = ChatRequest(telegram_id=telegram_id, message=message)
        response = await self._client.post("/chat/", json=request.model_dump())
        if response.status_code == 403:
            return None
        response.raise_for_status()
        data = ChatResponse.model_validate(response.json())

        return data.reply

    async def search_stickers(
        self,
        telegram_id: int,
        query: str,
        offset: int,
        bot_id: int,
        chat_type: str | None = None,
    ) -> StickerSearchResponse | None:
        response = await self._client.post(
            "/stickers/search",
            json={
                "telegram_id": telegram_id,
                "query": query,
                "offset": offset,
                "bot_id": bot_id,
                "chat_type": chat_type,
            },
            timeout=3.0,
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return StickerSearchResponse.model_validate(response.json())

    async def search_documents(
        self, telegram_id: int, query: str, chat_type: str | None = None
    ) -> DocumentSearchResponse | None:
        """Документи із загального доступу для інлайн-режиму. None — номер
        ще не підтверджено."""
        response = await self._client.post(
            "/documents/inline",
            json={"telegram_id": telegram_id, "query": query, "chat_type": chat_type},
            timeout=3.0,
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return DocumentSearchResponse.model_validate(response.json())

    async def inline_chosen(
        self, telegram_id: int, kind: str, query: str, result_id: str
    ) -> None:
        """Що людина надіслала з інлайн-видачі; лише для журналу."""
        response = await self._client.post(
            "/inline/chosen",
            json={
                "telegram_id": telegram_id,
                "kind": kind,
                "query": query,
                "result_id": result_id,
            },
            timeout=3.0,
        )
        if response.status_code != 403:
            response.raise_for_status()

    async def login_code(self, telegram_id: int) -> str | None:
        """Код входу для MCP. None — людина ще не підтвердила номер."""
        response = await self._client.post(
            "/auth/login-code", json={"telegram_id": telegram_id}
        )
        if response.status_code == 403:
            return None
        response.raise_for_status()
        return response.json()["code"]

    async def close(self) -> None:
        await self._client.aclose()
