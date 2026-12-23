"""Залишок квоти підписки agy для /admin.

Штатна команда самого CLI: `/usage` у print-режимі відповідає без ходу моделі,
квоти не витрачає й розмови не лишає. Підкоманда `agy usage` зʼявилась лише в
1.5.22, а ця форма працює і в продовій 1.2.10, і в 1.6.3 (перевірено 23.12.2026).
"""

import asyncio
import json
import logging

from src.config import settings
from src.generation.agy_process import agy_env

logger = logging.getLogger(__name__)

# Звичайна відповідь — 3–4 с. Незалогінений agy чекає на вхід хвилину.
TIMEOUT = 20.0


def parse_usage(payload: dict) -> list[dict]:
    """Групи моделей з вікнами: [{name, windows: [{window, left, reset}]}].

    `left` — частка від 0 до 1 або None, якщо CLI її не дав.
    """
    if payload.get("status") != "SUCCESS":
        raise ValueError(payload.get("error") or f"status {payload.get('status')}")
    groups = []
    for group in payload["command"]["data"]["groups"]:
        windows = []
        for bucket in group.get("buckets") or []:
            reset = bucket.get("reset_time")
            # 1.2.10 пише нульову дату там, де новіші версії поля не дають
            if reset and reset.startswith("1970-"):
                reset = None
            windows.append(
                {
                    "window": bucket.get("window") or bucket.get("name"),
                    "left": bucket.get("remaining_fraction"),
                    "reset": reset,
                }
            )
        if windows:
            groups.append({"name": group["name"], "windows": windows})
    if not groups:
        raise ValueError("agy не показав жодного ліміту")
    return groups


async def read_quota() -> dict | None:
    """{"groups": …} або {"error": причина}; None — відповідає не agy."""
    if settings.LLM_PROVIDER != "agy":
        return None
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            settings.AGY_BIN,
            "-p",
            "/usage",
            "--output-format",
            "json",
            cwd=settings.AGY_WORKDIR,
            env=agy_env(settings.AGY_HOME),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT)
        return {"groups": parse_usage(json.loads(out))}
    except TimeoutError:
        error = f"agy не відповів за {TIMEOUT:.0f} с, можливо, потрібен вхід"
    except Exception as exc:  # noqa: BLE001 — зведення потрібне й без квоти
        error = str(exc)[:200] or repr(exc)
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
    logger.warning("квота agy: %s", error)
    return {"error": error}
