import asyncio
import json

import pytest

from src.config import settings
from src.generation import agy_quota

# Форма відповіді `agy -p /usage --output-format json` 1.2.10 (без описів).
USAGE = {
    "status": "SUCCESS",
    "num_turns": 0,
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.673,
                            "reset_time": "2026-12-27T01:03:39Z",
                        },
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 1,
                            "reset_time": "1970-01-01T00:00:00Z",
                        },
                    ],
                }
            ]
        },
    },
}


@pytest.fixture
def agy(monkeypatch, tmp_path):
    def install(body: str) -> None:
        script = tmp_path / "agy"
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
        monkeypatch.setattr(settings, "AGY_BIN", str(script))

    monkeypatch.setattr(settings, "LLM_PROVIDER", "agy")
    monkeypatch.setattr(settings, "AGY_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "AGY_WORKDIR", str(tmp_path))
    return install


def test_usage_becomes_groups(agy):
    agy(f"""[ "$1 $2" = "-p /usage" ] && echo '{json.dumps(USAGE)}'""")
    assert asyncio.run(agy_quota.read_quota()) == {
        "groups": [
            {
                "name": "Gemini Models",
                "windows": [
                    {
                        "window": "weekly",
                        "left": 0.673,
                        "reset": "2026-12-27T01:03:39Z",
                    },
                    # нульова дата 1.2.10 — це «немає часу», а не 1970 рік
                    {"window": "5h", "left": 1, "reset": None},
                ],
            }
        ]
    }


def test_agy_error_is_reported_not_raised(agy):
    failed = {"status": "ERROR", "error": "authentication failed or timed out"}
    agy(f"echo '{json.dumps(failed)}'")
    assert asyncio.run(agy_quota.read_quota()) == {
        "error": "authentication failed or timed out"
    }


def test_unknown_output_is_reported(agy):
    agy("echo 'щось інше'")
    assert "error" in (asyncio.run(agy_quota.read_quota()) or {})


def test_missing_binary_is_reported(agy, monkeypatch):
    monkeypatch.setattr(settings, "AGY_BIN", "/nonexistent/agy")
    assert "error" in (asyncio.run(agy_quota.read_quota()) or {})


def test_hung_agy_is_killed(agy, monkeypatch):
    monkeypatch.setattr(agy_quota, "TIMEOUT", 0.3)
    agy("exec sleep 30")
    assert "потрібен вхід" in (asyncio.run(agy_quota.read_quota()) or {})["error"]


def test_no_agy_no_quota(monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    assert asyncio.run(agy_quota.read_quota()) is None
