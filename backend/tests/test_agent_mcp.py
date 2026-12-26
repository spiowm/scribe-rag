"""agy + внутрішній MCP: чиї права діють, що лишається після відповіді."""

import asyncio
import json

import httpx
import pytest

from src.config import settings
from src.generation import agent_mcp, tools
from src.generation import chain as chain_mod
from src.generation.agy_process import AgyError

SCOPES = ["drive-a"]


class Agent:
    """Замість agy: читає файл свого агента й ходить у MCP його токеном."""

    script = None  # async (agent) -> текст відповіді

    def __init__(self, agent, **_):
        text = (agent_mcp.agents_dir() / f"{agent}.md").read_text(encoding="utf-8")
        self.head, _ = json.JSONDecoder().raw_decode(text.removeprefix("---\n"))
        self.system = text

    async def start(self):
        pass

    async def close(self):
        pass

    async def send(self, text, on_step):
        self.text, self.on_step = text, on_step
        return {"response": await type(self).script(self), "delta": {}}

    async def rpc(self, method, params=None, token=None, host="127.0.0.1:8000"):
        token = token or self.head["mcpServers"][0]["headers"][agent_mcp.HEADER]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, raise_app_exceptions=False),
            base_url=f"http://{host}",
        ) as client:
            return await client.post(
                "/mcp",
                headers={
                    agent_mcp.HEADER: token,
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": method,
                    "params": params or {},
                },
            )

    async def call(self, name, **args):
        self.on_step("agent_response")
        reply = await self.rpc("tools/call", {"name": name, "arguments": args})
        self.on_step("tool")
        return reply.json()["result"]["content"][0]["text"]


@pytest.fixture
def reply(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "AGY_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "AGY_MCP_URL", "http://127.0.0.1:8000/agent/mcp")
    monkeypatch.setattr(chain_mod, "AgyProcess", Agent)
    monkeypatch.setattr(chain_mod.models_check, "agy_missing", lambda: None)
    monkeypatch.setattr(chain_mod.RagChain, "_system_instruction", lambda *_: "ПРОМПТ")

    def run(script):
        Agent.script = staticmethod(script)
        run.journal = {"provider": "agy"}

        async def main():
            # менеджер сесій SDK запускається лише раз, тож застосунок свій
            Agent.app = agent_mcp.server.streamable_http_app(
                streamable_http_path="/mcp", stateless_http=True, json_response=True
            )
            chain_mod.LAST_RUN.set(run.journal)
            async with agent_mcp.running():
                rag = object.__new__(chain_mod.RagChain)
                try:
                    return await rag._reply_via_mcp("питання", [], None, SCOPES)
                except AgyError as exc:
                    return exc  # інакше SDK загорне помилку в ExceptionGroup

        result = asyncio.run(main())
        if isinstance(result, AgyError):
            raise result
        return result

    return run


def fake_search(monkeypatch, run):
    spec = tools.TOOLS["search_knowledge_base"]
    monkeypatch.setitem(
        tools.TOOLS,
        "search_knowledge_base",
        tools.ToolSpec(**{**spec.__dict__, "run": run}),
    )


def test_search_runs_with_the_asker_scopes_and_is_paged(monkeypatch, reply):
    seen = []

    async def search(deps, args, limits, scopes):
        seen.append((args, scopes))
        return {
            "results": [
                {
                    "source_id": f"doc-{n}",
                    "title": f"Д{n}",
                    "url": "",
                    "text": "ї" * 2000,
                }
                for n in range(6)
            ]
        }

    fake_search(monkeypatch, search)

    async def script(agent):
        assert "ПРОМПТ" in agent.system and "[користувач] питання" in agent.text
        listed = (await agent.rpc("tools/list")).json()["result"]["tools"]
        assert {tool["name"] for tool in listed} == set(tools.TOOLS)
        pages = await asyncio.gather(
            *(
                agent.call("search_knowledge_base", query="q", part=n)
                for n in (1, 2, 3, 4)
            )
        )
        # agy ріже все, що довше ~10 тис. байтів
        assert all(len(page.encode()) < 10_000 for page in pages)
        assert [page.count("<document ") for page in pages] == [2, 2, 2, 0]
        assert pages[3] == "Сторінки 4 немає, усього 3."
        agent.on_step("agent_response")
        return "відповідь"

    assert reply(script) == "відповідь"
    # чотири сторінки — один пошук, з правами того, хто питає
    assert seen == [({"query": "q"}, SCOPES)]
    assert len(reply.journal["calls"]) == 1 and reply.journal["steps"] == 2


def test_letters_keep_their_numbers_across_pages():
    letters = [
        {"source_id": str(n), "title": f"Л{n}", "text": "ї" * 2000} for n in range(1, 6)
    ]
    pages = agent_mcp.pages("search_mail", {}, {"results": letters, "total": 5})
    assert len(pages) == 3
    assert "показано 3–4" in pages[1] and 'index="3"' in pages[1]
    assert 'index="5"' in pages[2]


def test_token_works_only_during_its_own_reply(reply):
    kept = {}

    async def script(agent):
        await agent.rpc("tools/list")
        stranger = await agent.rpc("tools/list", token="чуже".encode().hex())
        assert "result" not in stranger.json()
        outside = await agent.rpc("tools/list", host="best.example")
        assert outside.status_code == 421
        kept["token"] = agent.head["mcpServers"][0]["headers"][agent_mcp.HEADER]
        assert kept["token"] in agent_mcp.SESSIONS
        return "ок"

    reply(script)
    assert kept["token"] not in agent_mcp.SESSIONS
    assert list(agent_mcp.agents_dir().iterdir()) == []


def test_reply_without_tools_connected_is_an_error(reply):
    async def script(agent):
        return "вигадка"

    with pytest.raises(AgyError, match="не підключився"):
        reply(script)
    assert list(agent_mcp.agents_dir().iterdir()) == []


def test_empty_reply_is_an_error(reply):
    async def script(agent):
        await agent.rpc("tools/list")
        return " "

    with pytest.raises(AgyError, match="порожню"):
        reply(script)


def test_searches_stop_at_the_step_limit(monkeypatch, reply):
    calls = []

    async def search(deps, args, limits, scopes):
        calls.append(args)
        return {"results": []}

    fake_search(monkeypatch, search)

    async def script(agent):
        await agent.rpc("tools/list")
        for n in range(chain_mod.NUM_ITERATIONS + 2):
            last = await agent.call("search_knowledge_base", query=str(n))
        assert last.startswith("Ліміт пошуків")
        return "ок"

    reply(script)
    assert len(calls) == chain_mod.NUM_ITERATIONS


def test_leftover_agents_are_removed_on_start(reply):
    folder = agent_mcp.agents_dir()
    folder.mkdir(parents=True)
    (folder / f"{agent_mcp.PREFIX}old.md").write_text("профіль")
    (folder / "own.md").write_text("чужий агент")

    async def script(agent):
        await agent.rpc("tools/list")
        return "ок"

    reply(script)
    assert [path.name for path in folder.iterdir()] == ["own.md"]
