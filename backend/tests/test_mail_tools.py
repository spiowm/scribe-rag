"""Архів розсилки: `search_mail` і тред у `get_document`."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.dates import period_edge
from src.generation import agy_protocol, knowledge_tools, mail_tools, tools
from src.generation.render import mail_as_text
from src.ingestion import mail
from src.ingestion.chunker import Chunker
from src.vectorstore.mail import Letter

THREAD = "1771234567890"


def letter(**kw):
    base = dict(
        message_id="m1@x",
        thread_id=THREAD,
        date=datetime(2025, 3, 9, 23, 30, tzinfo=UTC),  # уже 10.03 за Києвом
        from_name="Іван Вигадко",
        from_email="ivan@example.com",
        subject="[МВ] Запрошення",
        text="Запрошуємо на Motivational Weekend. " * 3,
        attachments=["Програма.pdf"],
    )
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize(
    ("value", "end", "expected"),
    [
        ("2019", False, "2019-01-01"),
        ("2019", True, "2020-01-01"),
        ("2019-12", True, "2020-01-01"),
        ("2019-09", False, "2019-09-01"),
        ("2019-09-15", True, "2019-09-16"),
    ],
)
def test_period_edges_are_kyiv_days(value, end, expected):
    edge = period_edge(value, end)
    assert edge is not None
    assert edge.date().isoformat() == expected
    assert edge.utcoffset() is not None
    assert period_edge(" ", end) is None


@pytest.mark.parametrize(
    "value", ["вересень 2019", "2019-13", "2019-02-30", "2019-00", "2019-01-00"]
)
def test_bad_period_is_an_error_for_the_model(value):
    with pytest.raises(ValueError, match="2019-09-15"):
        period_edge(value, False)


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def session(monkeypatch):
    for module in (mail_tools, knowledge_tools):
        monkeypatch.setattr(module, "async_session_maker", FakeSession)


def mail_payload(message_id="m1@x", chunk=0):
    nodes = mail.letter_nodes(letter(message_id=message_id), Chunker())
    return {"text": nodes[chunk].text, **nodes[chunk].metadata}


def test_search_mail_with_query_returns_letters_with_replies(monkeypatch, session):
    class Repo:
        async def search(self, query, terms, since, until, limit, max_chunks, skip):
            Repo.args = (query, terms, since, until, limit, max_chunks, skip)
            return [Letter(payload=mail_payload(), chunks={0: "текст"})]

        async def term_total(self, terms, since, until):
            return 14

    async def reply_counts(db, thread_ids):
        assert thread_ids == {THREAD}
        return {THREAD: 2}

    monkeypatch.setattr(mail_tools.mail_rows, "reply_counts", reply_counts)
    result = asyncio.run(
        mail_tools.run_search_mail(Repo(), {"terms": ["МВ"], "date_to": "2025"}, 10, 20)  # pyright: ignore[reportArgumentType]
    )
    # без query шукається за назвами
    assert Repo.args[0] == "МВ" and Repo.args[3].year == 2026 and Repo.args[6] == 0
    assert result["total"] == 14 and result["page"] == 1
    (item,) = result["results"]
    assert item == {
        "source_id": f"mail:{THREAD}",
        "title": "[МВ] Запрошення",
        "url": mail.message_url("m1@x"),
        "date": "2025-03-10 01:30",
        "author": "Іван Вигадко <ivan@example.com>",
        "replies": 2,
        "attachments": "Програма.pdf",
        "text": "текст",
    }


def test_search_mail_without_query_lists_the_period(monkeypatch, session):
    async def latest(db, since, until, limit, skip):
        assert skip == 10
        assert since.isoformat().startswith("2025-03-01")
        assert until.isoformat().startswith("2025-04-01")
        return [(letter(text="x" * 600, attachments=[]), 0)], 37

    monkeypatch.setattr(mail_tools.mail_rows, "latest", latest)
    args = {"date_from": "2025-03", "date_to": "2025-03", "page": 2}
    result = asyncio.run(mail_tools.run_search_mail(None, args, 10, 20))  # pyright: ignore[reportArgumentType]
    assert result["total"] == 37 and result["page"] == 2
    (item,) = result["results"]
    assert "attachments" not in item
    assert len(item["text"]) == mail_tools.MAIL_PREVIEW + 1 and item["text"].endswith("…")
    text = mail_as_text(result, 10)
    assert text.startswith("Усього листів: 37, показано 11–11.")
    assert '<letter index="11"' in text
    assert f'source_id="mail:{THREAD}"' in text and 'replies="0"' in text
    assert mail_as_text({"total": 0, "results": []}, 10) == ""


def test_search_mail_bad_date_is_reported_not_raised():
    result = asyncio.run(mail_tools.run_search_mail(None, {"date_from": "вчора"}, 10, 20))  # pyright: ignore[reportArgumentType]
    assert "не розпізнана" in result["error"]
    result = asyncio.run(mail_tools.run_search_mail(None, {"date_to": "9999-12-31"}, 10, 20))  # pyright: ignore[reportArgumentType]
    assert "не розпізнана" in result["error"]
    swapped = {"date_from": "2025-05", "date_to": "2025-03"}
    result = asyncio.run(mail_tools.run_search_mail(None, swapped, 10, 20))  # pyright: ignore[reportArgumentType]
    assert result == {"error": "date_from пізніше за date_to"}
    for page in (0, "друга"):
        result = asyncio.run(mail_tools.run_search_mail(None, {"page": page}, 10, 20))  # pyright: ignore[reportArgumentType]
        assert result == {"error": "page — ціле число від 1"}


def test_get_document_reads_mail_thread_in_parts(monkeypatch, session):
    messages = [letter(), letter(message_id="m2@x", text="Буду!", attachments=[])]

    async def thread(db, thread_id):
        return messages if thread_id == THREAD else []

    async def get_document(*_):
        raise AssertionError("тред не шукається серед документів")

    monkeypatch.setattr(mail_tools.mail_rows, "thread", thread)
    monkeypatch.setattr(knowledge_tools.documents, "get_document", get_document)
    result = asyncio.run(knowledge_tools.run_get_document(f"mail:{THREAD}", 1, 60_000, []))
    assert result["title"] == "[МВ] Запрошення"
    assert result["url"] == mail.message_url("m1@x")
    assert result["parts_total"] == 1
    assert result["text"] == mail.thread_text(messages)
    missing = asyncio.run(knowledge_tools.run_get_document("mail:nope", 1, 60_000, []))
    assert "error" in missing


def test_search_mail_is_declared_for_bot_and_agy():
    assert "search_mail" in tools.TOOLS
    schema = agy_protocol.build_schema(tools.DECLARATIONS)
    names = schema["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"]
    assert "search_mail" in names
    assert "`date_from`" in agy_protocol.render_tools_doc(tools.DECLARATIONS)
    label = tools.TOOLS["search_mail"].describe
    assert label is not None
    assert label({"date_from": "2025-03"}) == "листи 2025-03 — …"
    assert label({"query": "МВ", "date_to": "2019"}) == "МВ (… — 2019)"
