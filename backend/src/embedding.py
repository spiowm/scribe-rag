from google.genai import types
from llama_index.embeddings.google_genai import GoogleGenAIEmbedding

from src.config import settings

VECTOR_SIZE = 3072  # gemini-embedding-2


def embedding_model() -> GoogleGenAIEmbedding:
    """Модель ембедингу для запитів, синку й розсилки — з однаковими повторами."""
    return GoogleGenAIEmbedding(
        model_name=settings.GEMINI_EMBEDDING_MODEL,
        api_key=settings.GEMINI_API_KEY,
        num_workers=2,
        embed_batch_size=10,
        retries=6,
        retry_min_seconds=2,
        retry_max_seconds=60,
        # Поле `timeout` самої обгортки до клієнта не доходить, а запит без межі
        # тримав би блокування синку до рестарту. Мілісекунди.
        http_options=types.HttpOptions(timeout=60_000),
    )
