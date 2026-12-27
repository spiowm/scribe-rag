"""Збій одного джерела чи файла не губить документи й не зупиняє синк."""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from llama_index.core.schema import TextNode
from notion_client import APIResponseError
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from src.api.routers.sync import sync_gdrive_to_db
from src.connectors.gdrive import GDriveConnector
from src.connectors.notion import NotionConnector, page_title
from src.ingestion import pipeline
from src.ingestion.extractors import pptx_text
from src.ingestion.schemas import GENERAL
from src.ingestion.sheets import sheet_text
from src.vectorstore.qdrant import QdrantRepository
from tests.test_collections import FakeClient
from tests.test_pipeline import f


class Overloaded(Exception):
    code = 429


class Reader:
    async def fetch(self, _gdrive, _fid):
        return b"x"

    async def read(self, _blob):
        return "текст\0 читача \ud83c", 1

    def blob_mime(self, mime):
        return mime


def extract(monkeypatch, **options):
    return asyncio.run(extract_async(monkeypatch, **options))


async def extract_async(monkeypatch, count=1, ocr=None, upsert=None):
    """Синк Drive з `count` нових файлів; повертає підсумок і записані рядки."""
    rows = []

    async def save(_db, batch):
        rows.extend(batch)

    async def files(_gdrive):
        return [{**f(f"F{n}", mime="m"), "scope": GENERAL} for n in range(count)]

    monkeypatch.setattr(pipeline.documents, "meta", AsyncMock(return_value={}))
    monkeypatch.setattr(pipeline.documents, "upsert_documents", upsert or save)
    monkeypatch.setattr(pipeline.documents, "delete_documents", AsyncMock())
    monkeypatch.setattr(pipeline, "gdrive_targets", files)
    monkeypatch.setattr(pipeline, "needs_ocr", lambda *_: ocr is not None)
    monkeypatch.setattr(pipeline, "gemini_text", ocr)
    monkeypatch.setitem(pipeline.READERS, "m", Reader())
    return await pipeline.extract_gdrive(None, None, None), rows  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("error", [Overloaded(), httpx.ConnectError("обрив")])
def test_temporary_ocr_failure_is_retried_by_the_next_sync(monkeypatch, error):
    out, rows = extract(monkeypatch, ocr=AsyncMock(side_effect=error))
    assert (out.failed, out.ocr_failed, rows) == (1, 0, [])


def test_refused_ocr_keeps_the_reader_text(monkeypatch):
    out, rows = extract(
        monkeypatch, ocr=AsyncMock(side_effect=ValueError("RECITATION"))
    )
    assert (out.failed, out.ocr_failed) == (0, 1)
    assert rows[0]["text"] == "текст читача \ufffd"  # придатне для Postgres


def test_failed_write_stops_paying_for_the_rest(monkeypatch):
    calls = 0

    async def ocr(*_args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.001)
        return "текст"

    async def broken(_db, _batch):
        raise RuntimeError("база лежить")

    async def sync():
        with pytest.raises(RuntimeError, match="база лежить"):
            await extract_async(monkeypatch, count=200, ocr=ocr, upsert=broken)
        # Сервер після збою працює далі, тож і незупинені задачі працювали б.
        await asyncio.sleep(0.2)

    asyncio.run(sync())
    assert calls < 40


@pytest.mark.parametrize(
    ("reason", "gone"), [("userRateLimitExceeded", False), ("forbidden", True)]
)
def test_rate_limit_is_not_a_missing_file(reason, gone):
    response = httpx.Response(
        403,
        json={"error": {"errors": [{"reason": reason}]}},
        request=httpx.Request("GET", "https://drive.test"),
    )
    error = httpx.HTTPStatusError("", request=response.request, response=response)
    drive = object.__new__(GDriveConnector)
    drive._get_with_retry = AsyncMock(side_effect=error)
    lookup = drive._shortcut_target("t", "id", ())
    if gone:
        assert asyncio.run(lookup) is None
    else:
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(lookup)


def test_page_missing_from_notion_search_is_checked(monkeypatch):
    known = {sid: pipeline.documents.Meta("t", GENERAL, "", 9) for sid in "abc"}
    page = SimpleNamespace(id="a", last_edited="t")
    notion = SimpleNamespace(
        fetch_all_pages=AsyncMock(return_value=[page]),
        resolve_paths=AsyncMock(),
        fetch_pages_content=AsyncMock(return_value=0),
        raw_pages={"a": {}},
        exists=AsyncMock(side_effect=lambda sid: sid == "b"),
    )
    delete = AsyncMock(return_value=1)
    monkeypatch.setattr(pipeline.documents, "meta", AsyncMock(return_value=known))
    monkeypatch.setattr(pipeline.documents, "upsert_documents", AsyncMock())
    monkeypatch.setattr(pipeline.documents, "delete_documents", delete)
    monkeypatch.setattr(pipeline, "notion_tables", AsyncMock(return_value=([], 0)))
    asyncio.run(pipeline.extract_notion(notion, None))  # pyright: ignore[reportArgumentType]
    delete.assert_awaited_once_with(None, {"c"})


def connector(**api) -> NotionConnector:
    notion = object.__new__(NotionConnector)
    notion.notion = SimpleNamespace(pages=SimpleNamespace(**api))  # pyright: ignore[reportAttributeAccessIssue]
    return notion


def test_notion_page_exists():
    def missing(status):
        return APIResponseError(
            code="x",
            status=status,
            message="",
            headers=httpx.Headers(),
            raw_body_text="",
        )

    def check(**result):
        return asyncio.run(connector(retrieve=AsyncMock(**result)).exists("p"))

    assert check(return_value={"in_trash": False})
    assert not check(return_value={"in_trash": True})
    assert not check(side_effect=missing(404))
    with pytest.raises(APIResponseError):
        check(side_effect=missing(503))


def test_notion_block_is_asked_again_after_a_failure_and_by_the_next_sync(monkeypatch):
    page = {"type": "page_id", "page_id": "P1"}
    moved = {"type": "page_id", "page_id": "P2"}
    retrieve = AsyncMock(
        side_effect=[ConnectionError(), {"parent": page}, {"parent": moved}]
    )
    notion = NotionConnector("token")
    monkeypatch.setattr(
        notion,
        "notion",
        SimpleNamespace(blocks=SimpleNamespace(retrieve=retrieve), search=None),
    )
    monkeypatch.setattr(
        "src.connectors.notion.async_collect_paginated_api", AsyncMock(return_value=[])
    )
    block = {"type": "block_id", "block_id": "B"}

    async def parents():
        first = [await notion._parent_page_id(block) for _ in range(3)]
        await notion.fetch_all_pages()
        return [*first, await notion._parent_page_id(block)]

    assert asyncio.run(parents()) == [None, "P1", "P1", "P2"]


def test_notion_page_text_keeps_braces_that_are_content():
    markdown = (
        '<callout icon="💡">Привіт, {name}!</callout> {color="pink_bg"}<br>'
        '`{"key": 1}` <database url="x">рядки</database>'
    )
    notion = connector(retrieve_markdown=AsyncMock(return_value={"markdown": markdown}))
    text = asyncio.run(notion.get_page_markdown("p"))
    assert text == 'Привіт, {name}! \n`{"key": 1}`'


def test_notion_title_is_joined_from_all_parts():
    parts = [{"plain_text": "Хендбук "}, {"plain_text": "HACK"}]
    page = {"properties": {"Назва": {"type": "title", "title": parts}}}
    assert page_title(page) == "Хендбук HACK"


def test_failed_embedding_creates_no_collection():
    client = FakeClient(["general_20261101_120000", "general_20261110_155116_533"],
                        {"general": "general_20261110_155116_533"})  # fmt: skip
    repo = QdrantRepository.__new__(QdrantRepository)
    repo.alias, repo.qdrant_client = "general", client  # pyright: ignore[reportAttributeAccessIssue]
    repo.embedding_model = SimpleNamespace(  # pyright: ignore[reportAttributeAccessIssue]
        aget_text_embedding_batch=AsyncMock(side_effect=Overloaded())
    )
    with pytest.raises(Overloaded):  # create_collection у FakeClient немає взагалі
        asyncio.run(repo.reindex([TextNode(text="х")], set()))
    assert client.deleted == ["general_20261101_120000"]  # решта від убитого синку


def test_document_without_fragments_does_not_rebuild_the_index(monkeypatch):
    meta = {"scan": pipeline.documents.Meta("t", GENERAL, "", 59)}
    doc = SimpleNamespace(
        source="gdrive", source_id="scan", title="", url="", last_edited="t",
        path="", scope=GENERAL, text="\n" * 59, summary=None,
    )  # fmt: skip
    monkeypatch.setattr(pipeline.documents, "meta", AsyncMock(return_value=meta))
    monkeypatch.setattr(pipeline.documents, "load", AsyncMock(return_value=[doc]))
    qdrant = SimpleNamespace(
        index_state=AsyncMock(return_value={}), reindex=AsyncMock()
    )
    assert asyncio.run(pipeline.index(qdrant, None, "gdrive")) == 0  # pyright: ignore[reportArgumentType]
    qdrant.reindex.assert_not_awaited()


def saved(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def workbook(*rows):
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for row in rows:
        sheet.append(row)
    return book, sheet


def test_sheet_without_a_header_is_read():
    book, _ = workbook(["Список на вечірку"], ["Оля"], ["Петро"])
    text, _ = sheet_text(saved(book))
    assert all(word in text for word in ("Список на вечірку", "Оля", "Петро"))


def test_formatted_cell_in_the_last_row_costs_nothing(monkeypatch):
    book, sheet = workbook(["Товар", "Ціна"], ["худі", 450])
    sheet.cell(row=1_048_576, column=12).number_format = "0.00"
    seen = []
    read = type(sheet).iter_rows

    def spy(self, **kwargs):
        seen.append(kwargs["max_row"])
        return read(self, **kwargs)

    monkeypatch.setattr(type(sheet), "iter_rows", spy)
    text, _ = sheet_text(saved(book))
    assert "худі — Ціна: 450" in text
    assert max(seen) <= 400


def test_grouped_shapes_on_a_slide_are_read():
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    group = slide.shapes.add_group_shape()
    box = group.shapes.add_textbox(Inches(1), Inches(1), Inches(1), Inches(1))
    box.text_frame.text = "Текст у групі"
    assert "Текст у групі" in pptx_text(saved(deck))[0]


def test_drive_failure_names_its_reason(monkeypatch):
    failure = AsyncMock(side_effect=RuntimeError("сервісний акаунт не бачить дисків"))
    monkeypatch.setattr(pipeline, "extract_gdrive", failure)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(sync_gdrive_to_db(gdrive=None, qdrant_repository=None, db=None))  # pyright: ignore[reportArgumentType]
    assert caught.value.status_code == 502
    assert "не бачить дисків" in caught.value.detail
