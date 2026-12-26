"""`changed_after`: пошук серед свіжо змінених документів і їх перелік."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from src.dates import period_edge
from src.generation import knowledge_tools
from src.generation.tool_spec import Limits
from src.ingestion.schemas import GENERAL, ChunkPayload, SearchHit
from src.generation.render import changed_as_text, search_as_text
from src.repository import documents
from src.vectorstore.qdrant import QdrantRepository

DRIVE = "BTW_DRIVE"
LIMITS = Limits()


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def document(**kw):
    base = dict(
        source_id="d1",
        title="Протокол",
        url="https://example.com/d1",
        path="BTW/2026",
        last_edited="2026-12-16T22:30:00.000Z",  # уже 17.12 за Києвом
    )
    return SimpleNamespace(**{**base, **kw})


def search(repo, args, scopes=(GENERAL,)):
    return asyncio.run(knowledge_tools.run_search(repo, args, LIMITS, list(scopes)))


def repo_returning(*points):
    repo = QdrantRepository("http://127.0.0.1:1", "unused", None)  # pyright: ignore[reportArgumentType]
    repo.embedding_model = SimpleNamespace(  # pyright: ignore[reportAttributeAccessIssue]
        aget_query_embedding=AsyncMock(return_value=[1.0])
    )
    repo.qdrant_client = SimpleNamespace(  # pyright: ignore[reportAttributeAccessIssue]
        query_points=AsyncMock(return_value=SimpleNamespace(points=list(points))),
        count=AsyncMock(return_value=SimpleNamespace(count=5)),
    )
    return repo


def conditions(call) -> dict:
    return {c.key: c for c in call.kwargs["query_filter"].must if hasattr(c, "key")}


def test_date_and_scope_filter_every_query():
    """І векторний запит, і окремий за назвою обмежені датою й правами."""
    repo = repo_returning()
    since = datetime(2026, 12, 16, tzinfo=UTC)
    asyncio.run(
        repo.search("збори", [GENERAL, DRIVE], terms=["Тестчук"], changed_after=since)
    )
    calls = repo.qdrant_client.query_points.await_args_list  # pyright: ignore[reportAttributeAccessIssue]
    assert len(calls) == 2
    for call in calls:
        found = conditions(call)
        assert found["last_edited"].range.gte == since
        assert found["scope"].match.any == [GENERAL, DRIVE]
    counted = repo.qdrant_client.count.await_args.kwargs["count_filter"]  # pyright: ignore[reportAttributeAccessIssue]
    assert {"scope", "last_edited"} <= {getattr(c, "key", None) for c in counted.must}


def test_plain_search_has_no_date_filter():
    repo = repo_returning()
    asyncio.run(repo.search("збори", [GENERAL]))
    assert set(conditions(repo.qdrant_client.query_points.await_args)) == {"scope"}  # pyright: ignore[reportAttributeAccessIssue]


def test_last_edited_is_shown_only_with_the_filter():
    chunk = ChunkPayload(
        source="gdrive",
        scope=GENERAL,
        text="текст",
        **{k: v for k, v in vars(document()).items()},
    )

    class Repo:
        async def search(self, query, scopes, terms, limit, changed_after):
            Repo.since = changed_after
            return [SearchHit(score=0.7, chunk=chunk)]

    (plain,) = search(Repo(), {"query": "збори"})["results"]
    assert Repo.since is None and "last_edited" not in plain
    assert "last_edited" not in search_as_text([plain])

    (recent,) = search(Repo(), {"query": "збори", "changed_after": "2026-12-16"})[
        "results"
    ]
    assert Repo.since.isoformat() == "2026-12-16T00:00:00+02:00"
    assert recent["last_edited"] == "2026-12-17 00:30"
    assert 'last_edited="2026-12-17 00:30"' in search_as_text([recent])


def test_without_query_lists_changed_documents(monkeypatch):
    async def changed(db, since, scopes, limit):
        assert since.isoformat() == "2026-12-16T00:00:00+02:00"
        assert scopes == [GENERAL, DRIVE] and limit == LIMITS.changed
        return [document(), document(source_id="d2", path="")], 130

    monkeypatch.setattr(knowledge_tools, "async_session_maker", FakeSession)
    monkeypatch.setattr(knowledge_tools.documents, "changed", changed)
    result = search(None, {"changed_after": "2026-12-16"}, [GENERAL, DRIVE])
    assert result["total"] == 130
    assert result["results"][0] == {
        "source_id": "d1",
        "title": "Протокол",
        "url": "https://example.com/d1",
        "last_edited": "2026-12-17 00:30",
        "path": "BTW/2026",
    }
    assert "path" not in result["results"][1]
    text = changed_as_text(result)
    assert text.startswith("Змінених документів: 130, показано 2.")
    assert text.count("<document ") == 2
    assert changed_as_text({"total": 0, "results": []}) == ""


@pytest.mark.parametrize("args", [{}, {"query": " "}, {"changed_after": "тиждень"}])
def test_bad_arguments_are_an_error_for_the_model(args):
    assert "error" in search(None, args)


def test_list_is_limited_to_allowed_scopes_and_utc_edge():
    statements = []

    class Db:
        async def scalars(self, stmt):
            statements.append(stmt)
            return []

        async def scalar(self, stmt):
            statements.append(stmt)
            return 0

    since = period_edge("2026-12-16", end=False)
    assert since is not None
    assert asyncio.run(documents.changed(Db(), since, [GENERAL], 5)) == ([], 0)  # pyright: ignore[reportArgumentType]
    for stmt in statements:
        sql = str(
            stmt.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "last_edited >= '2026-12-15T22:00:00.000Z'" in sql
        assert "scope IN ('general')" in sql


@pytest.mark.parametrize(
    ("args", "label"),
    [
        ({"query": "збори"}, "збори"),
        ({"query": "збори", "changed_after": "2026-12"}, "збори (зміни з 2026-12)"),
        ({"changed_after": "2026-12-16"}, "зміни з 2026-12-16"),
    ],
)
def test_label_shows_the_filter(args, label):
    assert knowledge_tools.search_label(args) == label
