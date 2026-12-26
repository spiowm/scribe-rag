import asyncio
import logging
import re

from notion_client import APIResponseError, AsyncClient
from notion_client.helpers import async_collect_paginated_api

from src.connectors.schemas import NotionPage

logger = logging.getLogger(__name__)

ROOT_TITLES = {"Home", ""}

# Атрибути, які Notion дописує в markdown: `{color="pink_bg"}`. Інші фігурні
# дужки — вміст сторінки: шаблони листів, код.
ATTRIBUTES = re.compile(r'\{\w+="[^"]*"[^}]*\}')
S3_IMAGE = re.compile(r"!\[.*?\]\(https://prod-files-secure\.s3\.[^)]+\)")
TAGS = re.compile(
    r"</?(?:empty-block|columns|column|table_of_contents|mention-user|callout|span)"
    r"\b[^>]*>"
)
DATABASE = re.compile(r"<database[^>]*>.*?</database>", re.DOTALL)


def plain(rich: list | None) -> str:
    return "".join(r.get("plain_text", "") for r in rich or []).strip()


def page_title(page: dict) -> str:
    """Назва сторінки чи рядка: у рядках бази title-властивість зветься як завгодно."""
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") == "title":
            return plain(prop["title"])
    return plain(page.get("title"))


class NotionConnector:
    def __init__(self, token: str):
        self.notion = AsyncClient(
            auth=token,
            log_level=logging.DEBUG,
        )
        self._raw: dict[str, dict] = {}  # id -> сира сторінка з API
        self._block_parents: dict[str, dict] = {}  # id блока -> його parent

    async def _parent_page_id(self, parent: dict) -> str | None:
        """Піднімається блоками, поки не дійде до сторінки.

        Сторінка в колонці дає child_page -> column -> column_list -> page,
        тобто 2-3 стрибки. Кеш робить спільних предків безкоштовними.
        """
        for _ in range(5):
            kind = parent.get("type")
            if kind == "page_id":
                return parent["page_id"]
            if kind != "block_id":
                return None

            block_id = parent["block_id"]
            if block_id not in self._block_parents:
                try:
                    block = await self.notion.blocks.retrieve(block_id)
                    self._block_parents[block_id] = block.get("parent") or {}
                except Exception as e:
                    logger.warning("не вдалось дістати блок %s: %s", block_id, e)
                    return None  # без кешу: наступний синк спробує ще раз
            parent = self._block_parents[block_id]
            if not parent:
                return None
        return None

    async def _path(self, parent: dict) -> str:
        """Назва батьківської сторінки; корінь workspace — порожній шлях."""
        parent_id = await self._parent_page_id(parent)
        page = self._raw.get(parent_id or "")
        title = page_title(page) if page else ""
        return "" if title in ROOT_TITLES else title

    async def resolve_paths(self, pages: list[NotionPage]) -> None:
        """Ставить path = назва батьківської сторінки.

        Викликати лише для тих, що йдуть на переіндексацію: на всі 323
        сторінки це ~720 запитів blocks.retrieve.
        """
        for page in pages:
            raw = self._raw.get(page.id) or {}
            page.path = await self._path(raw.get("parent") or {})

    @property
    def raw_pages(self) -> dict[str, dict]:
        """Усі сторінки з останнього `fetch_all_pages`, і рядки баз теж:
        з них relation у базах розв'язуються в назви без зайвих запитів."""
        return self._raw

    async def fetch_database(self, database_id: str) -> tuple[dict, list[dict], str]:
        """База, усі її рядки (з усіх джерел даних) і шлях.

        Запитів — 1 + рядків/100 (+ 1–3 на шлях); на 429 клієнт сам чекає й
        повторює. Тіла рядків не беруться: у CRM вони порожні.
        """
        database = await self.notion.databases.retrieve(database_id)
        rows: list[dict] = []
        for source in database.get("data_sources") or []:
            rows += await async_collect_paginated_api(
                self.notion.data_sources.query, data_source_id=source["id"]
            )
        path = await self._path(database.get("parent") or {})
        return database, rows, path

    async def fetch_all_pages(self) -> list[NotionPage]:
        """Бере всі сторінки з Notion (без сторінок з баз данних)"""

        pages = await async_collect_paginated_api(
            self.notion.search,
            filter={
                "property": "object",
                "value": "page",
            },
        )

        # Батьком може бути будь-яка сторінка, у тому числі з бази даних.
        self._raw = {p["id"]: p for p in pages}
        self._block_parents.clear()  # блоки між синками переносять

        regular_pages = [p for p in pages if p["parent"]["type"] != "data_source_id"]

        results: list[NotionPage] = []
        for page in regular_pages:
            notion_page = NotionPage(
                id=page["id"],
                title=page_title(page) or "Без назви",
                url=page.get("url", ""),
                last_edited=page.get("last_edited_time", ""),
            )
            results.append(notion_page)
        return results

    async def exists(self, page_id: str) -> bool:
        """Чи сторінка ще є: 404 — видалена або доступ до неї забрано."""
        try:
            page = await self.notion.pages.retrieve(page_id)
        except APIResponseError as exc:
            if exc.status == 404:
                return False
            raise
        return not (page.get("in_trash") or page.get("archived"))

    async def get_page_markdown(self, page_id: str) -> str:
        """Markdown сторінки без розмітки, яку розуміє лише Notion."""
        response = await self.notion.pages.retrieve_markdown(page_id)
        text = response.get("markdown", "")
        for noise in (S3_IMAGE, TAGS, ATTRIBUTES):
            text = noise.sub("", text)
        text = re.sub(r"<br\s*/?>", "\n", text)
        text = DATABASE.sub("", text)
        return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()

    async def fetch_pages_content(self, pages: list[NotionPage]) -> int:
        """Завантажує тексти сторінок і повертає кількість невдач."""
        sem = asyncio.Semaphore(5)

        async def load(page: NotionPage) -> bool:
            async with sem:
                try:
                    page.content = await self.get_page_markdown(page.id)
                    return True
                except Exception as e:
                    logger.error("не вдалось завантажити сторінку %s: %s", page.id, e)
                    return False

        return (await asyncio.gather(*(load(page) for page in pages))).count(False)
