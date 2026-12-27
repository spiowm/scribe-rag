"""Цикл через Gemini API: запасний шлях, коли agy недоступний."""

import asyncio
from types import SimpleNamespace

from google.genai import types

from src.config import settings
from src.generation import tools
from src.generation.chain import NUM_ITERATIONS, RagChain
from src.generation.journal import current_run


def run(monkeypatch, calls_before_answer):
    """Модель `calls_before_answer` разів просить пошук, далі відповідає."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    requests = []

    async def generate(model, contents, config):
        requests.append((list(contents), config))
        if config.tools and len(requests) <= calls_before_answer:
            call = types.FunctionCall(
                name="search_knowledge_base", args={"query": f"q{len(requests)}"}
            )
            part = types.Part(function_call=call)
        else:
            part = types.Part(text="Відповідь")
        content = types.Content(role="model", parts=[part])
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=content)]
        )

    async def search(_deps, _args, _limits, _scopes):
        return {"results": []}

    spec = tools.TOOLS["search_knowledge_base"]
    fake = tools.ToolSpec(**{**spec.__dict__, "run": search})
    monkeypatch.setitem(tools.TOOLS, "search_knowledge_base", fake)
    client = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate))
    )
    history = [SimpleNamespace(role="assistant", content="Привіт")]

    async def main():
        chain = RagChain(client, "m", None, None, None)  # pyright: ignore[reportArgumentType]
        reply = await chain.generate_reply("питання", history, None, ["general"])  # pyright: ignore[reportArgumentType]
        return reply, current_run()

    reply, info = asyncio.run(main())
    assert reply == "Відповідь"
    return requests, info


def test_tool_results_return_to_the_model(monkeypatch):
    (first, _), (second, config) = run(monkeypatch, 1)[0]
    assert [c.role for c in first] == ["model", "user"]
    assert first[1].parts[0].text == "питання"
    assert second[-1].parts[0].function_response.response == {"results": []}
    assert "Сьогодні" in config.system_instruction


def test_last_request_goes_without_tools(monkeypatch):
    requests, info = run(monkeypatch, 99)
    assert len(requests) == NUM_ITERATIONS + 1 and info["steps"] == NUM_ITERATIONS
    config = requests[-1][1]
    assert not config.tools and "Сьогодні" in config.system_instruction
