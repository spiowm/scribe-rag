import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.config import settings
from src.ingestion.schemas import GENERAL
from src.vectorstore.qdrant import QdrantRepository


class FakeEmbedding:
    async def aget_query_embedding(self, query: str) -> list[float]:
        return [1.0, 0.0]


def test_rare_term_threshold_does_not_depend_on_limit():
    """MCP шукає з limit 8, бот з 25: назву однакової частоти беруть обидва."""
    repo = QdrantRepository(settings.QDRANT_URL, "unused", FakeEmbedding())  # pyright: ignore[reportArgumentType]
    repo.qdrant_client = SimpleNamespace(  # pyright: ignore[reportAttributeAccessIssue]
        query_points=AsyncMock(return_value=SimpleNamespace(points=[])),
        count=AsyncMock(return_value=SimpleNamespace(count=60)),
    )
    for limit in (8, 25):
        asyncio.run(
            repo.search("хто такий Тестчук", [GENERAL], terms=["Тестчук"], limit=limit)
        )
    # По два запити на виклик: векторний і з фільтром за назвою.
    assert repo.qdrant_client.query_points.await_count == 4
