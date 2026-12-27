"""Аргументи інструментів приходять від моделі чи чужого MCP-клієнта: будь-якими."""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.connectors.mongo import MongoConnector
from src.dates import KYIV
from src.generation import knowledge_tools, member_tools, tool_spec


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, []),
        ("SoDeep", ["SoDeep"]),
        (["BTW", 2026, " "], ["BTW", "2026"]),
        (2026, ["2026"]),
    ],
)
def test_terms_in_any_form(value, expected):
    assert tool_spec.name_list(value) == expected
    assert knowledge_tools.search_label({"terms": value}) == ", ".join(expected)


def test_part_that_is_not_a_number_is_an_answer_not_a_crash():
    result = asyncio.run(knowledge_tools.run_get_document("doc", "перша", 100, []))
    assert "part" in result["error"]


def members(args: dict) -> tuple[dict, AsyncMock]:
    query = AsyncMock(return_value={"count": 0})
    mongo = SimpleNamespace(query_members=query)
    return asyncio.run(member_tools.run_query_members(mongo, args)), query


def test_member_query_takes_only_declared_arguments():
    _, query = members({"status": "Full", "limit": 10_000, "state": ""})
    assert "limit" not in query.await_args.kwargs
    assert query.await_args.kwargs["status"] == "Full"
    result, query = members({"group_by": "phone_number"})
    assert "group_by" in result["error"]
    query.assert_not_awaited()


def test_wave_covers_its_last_day():
    _, query = members({"joined_from": "2024-02", "joined_to": "2024-04-15"})
    span = query.await_args.kwargs
    assert span["joined_from"] == datetime(2024, 2, 1, tzinfo=KYIV)
    assert span["joined_before"] == datetime(2024, 4, 16, tzinfo=KYIV)
    result, _ = members({"joined_from": "весна"})
    assert "не розпізнана" in result["error"]


def test_unknown_family_returns_the_real_ones():
    mongo = MongoConnector.__new__(MongoConnector)
    mongo._members = SimpleNamespace(
        count_documents=AsyncMock(return_value=0),
        distinct=AsyncMock(return_value=["", "Білики", "Кролики"]),
        find=lambda *_: _nobody(),
    )
    result = asyncio.run(mongo.query_members(family="Зайці"))
    assert result == {"count": 0, "families": ["Білики", "Кролики"], "people": []}


async def _nobody():
    return
    yield


def test_all_namesakes_are_counted(monkeypatch):
    found = [{"first_name": "Тарас", "last_name": f"Зразок{n}"} for n in range(12)]
    monkeypatch.setattr(member_tools, "_fresh_nick", AsyncMock(return_value={}))
    mongo = SimpleNamespace(search_members=AsyncMock(return_value=found))
    result = asyncio.run(member_tools.run_find_person(mongo, "Тарас"))
    assert (result["matched"], len(result["people"])) == (12, 5)
    assert "із 12" in result["note"]
