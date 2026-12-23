from aiogram import BaseMiddleware

from src.api_client import SENDER_NICK


class Sender(BaseMiddleware):
    """Запам'ятовує нік того, хто пише, для всіх запитів до бекенда."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        token = SENDER_NICK.set((user.username or "") if user else None)
        try:
            return await handler(event, data)
        finally:
            SENDER_NICK.reset(token)
