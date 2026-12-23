import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

# Вбудовані інструменти agy, які боту не потрібні: shell, файли, читання й
# виконання URL. Headless-режим 1.2.10 і так їх відхиляє, а явні правила не
# залежать від дефолту версії. Правил для search_web у 1.2.10 немає: формат
# дозволяє лише command, read_file, write_file, read_url, mcp, execute_url і
# unsandboxed (перевірено 23.11.2026).
DENY = ("command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)")


class AgyError(Exception):
    """Будь-який збій agy: не стартував, упав, тайм-аут, помилка у відповіді."""


def agy_env(home: str) -> dict:
    """Оточення agy: лише потрібне, секрети бекенда туди не передаються."""
    env = {
        "HOME": home,
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "TZ": "Europe/Kyiv",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
    }
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def write_settings(home: Path, allow: tuple[str, ...] = ()) -> Path:
    """Дописує в settings.json agy заборони інструментів і вимкнену телеметрію.

    `allow` — дозволи без запитання: у headless неузгоджений виклик MCP відхиляється.

    `telemetryEnabled` agy 1.2.10 приймає, але й з ним викликає
    recordTrajectoryAnalytics; налаштування акаунта цей ключ не замінює.
    Інші ключі файлу й наявні правила зберігаються. Файл, який не читається
    як JSON-об'єкт, замінюється: без заборон agy запускати не слід.
    """
    path = home / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}
    permissions = current.get("permissions")
    if not isinstance(permissions, dict):
        permissions = {}
    for key, rules in (("deny", DENY), ("allow", allow)):
        kept = permissions.get(key)
        kept = [r for r in kept if isinstance(r, str)] if isinstance(kept, list) else []
        if kept or rules:
            permissions[key] = [*kept, *(rule for rule in rules if rule not in kept)]
    current["permissions"] = permissions
    current["telemetryEnabled"] = False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _as_json(text: str) -> object:
    """Текст відповіді як JSON, зокрема загорнутий у ```json … ```; інакше None."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def stale_answer(result: dict, previous: object) -> str | None:
    """Текст відповіді, якщо `structured_output` лишився з попереднього ходу.

    Структурований вивід agy — це виклик внутрішнього `finish`. Коли модель
    на пізньому ході пише відповідь звичайним текстом без `finish`, agy не
    завжди її доганяє й віддає `structured_output` попереднього ходу. Тоді
    повторювались уже виконані виклики, а готова відповідь губилась
    (4 з 9 багатокрокових прогонів на проді 21.11.2026).
    """
    data = result.get("structured_output")
    text = (result.get("response") or "").strip()
    if not isinstance(data, dict) or data != previous or not text:
        return None
    return None if _as_json(text) == data else text


class AgyProcess:
    def __init__(
        self,
        bin_path: str,
        home: str,
        workdir: str,
        model: str,
        schema_path: str | None,
        turn_timeout: float,
        agent: str | None = None,
    ):
        self.bin_path = bin_path
        self.home = home
        self.workdir = workdir
        self.model = model
        self.schema_path = schema_path
        self.turn_timeout = turn_timeout
        self.agent = agent
        self.proc: asyncio.subprocess.Process | None = None
        self.conversation_id: str | None = None
        self.last_usage: dict = {}
        self.last_structured: object = None  # щоб розпізнати застарілий вивід
        self.resumed: bool = False  # чи відкрилась саме та розмова, що просили
        self.started_at: float = 0.0

    async def _read_event(self, timeout: float) -> dict:
        """Читає з виходу agy наступу подію -- один рядок JSON"""
        proc = self.proc
        if proc is None or proc.stdout is None or proc.stderr is None:
            raise AgyError("agy is not running")
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout)
            except TimeoutError as exc:
                raise AgyError("Timeout waiting for event") from exc
            if not raw:
                # Порожньо — значить agy закрив вихід, тобто процес завершився.
                # Причину він пише в окремий канал помилок, stderr.
                stderr = (await proc.stderr.read()).decode(errors="replace")
                raise AgyError(f"agy finished unexpectedly. stderr: {stderr[-500:]}")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                continue  # рядок не JSON (якесь попередження) — пропускаємо

    async def start(
        self, conversation_id: str | None = None, last_usage: dict | None = None
    ) -> str:
        """Запускає agy і вертає номер розмови з першої події -- init"""
        args = [
            self.bin_path,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self.model,
        ]
        if self.schema_path:
            args += ["--json-schema", self.schema_path]
        if self.agent:
            args += ["--agent", self.agent]
        if conversation_id:
            args += ["--conversation", conversation_id]

        try:
            self.proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=self.workdir,
                env=agy_env(self.home),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            # Нема бінарника або теки під cwd. Без обгортки це не AgyError,
            # тому не повторюється і не видно серед інших збоїв agy.
            raise AgyError(f"не вдалося запустити agy: {exc}") from exc
        self.last_usage = dict(last_usage or {})
        self.started_at = time.monotonic()

        event = await self._read_event(timeout=30)
        if event.get("event") != "init":
            # Незалогінений agy одразу шле result з причиною в `error`
            # («authentication failed or timed out»); без неї збій безіменний.
            result = event.get("result")
            error = result.get("error") if isinstance(result, dict) else None
            detail = f": {error}" if error else ""
            raise AgyError(f"очікував init, отримав {event.get('event')}{detail}")

        new_id = event.get("conversation_id")
        if not new_id:
            raise AgyError("init прийшов без conversation_id")
        self.conversation_id = new_id
        # Невідомий номер agy мовчки замінює новою розмовою — тому звіряємо.
        self.resumed = bool(conversation_id) and new_id == conversation_id
        return new_id

    async def send(
        self, text: str, on_step: Callable[[str], None] | None = None
    ) -> dict:
        """Надсилає одне повідомлення й вертає повідомлення з відповіддю.

        `on_step` отримує тип кожного кроку agy: `agent_response`, `tool`, …
        """
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise AgyError("agy is not running")
        line = json.dumps(
            {"event": "user", "message": {"content": text}}, ensure_ascii=False
        )
        proc.stdin.write((line + "\n").encode())
        await proc.stdin.drain()

        while True:
            event = await self._read_event(timeout=self.turn_timeout)
            if on_step and event.get("event") == "step_update":
                on_step(event["step_update"].get("step_type", ""))
            if event.get("event") != "result":
                continue
            result = event["result"]
            if result.get("status") != "SUCCESS":
                raise AgyError(result.get("error") or f"status {result.get('status')}")

            usage = result.get("usage") or {}
            keys = ("input_tokens", "cache_read_tokens", "output_tokens")
            result["delta"] = {
                k: usage.get(k, 0) - self.last_usage.get(k, 0) for k in keys
            }
            self.last_usage = {k: usage.get(k, 0) for k in keys}
            if (text := stale_answer(result, self.last_structured)) is not None:
                # Текстом буває і сам крок у ```json: без розбору він пішов би
                # людині сирим JSON, а нові виклики загубились би.
                step = _as_json(text)
                result["structured_output"] = (
                    step
                    if isinstance(step, dict) and "action" in step
                    else {"action": "answer", "answer": text}
                )
                result["stale_structured"] = True
            else:
                self.last_structured = result.get("structured_output")
            return result

    async def close(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None:  # None означає процес ще живий
            try:
                # Закрити вхід = «повідомлень більше не буде».
                # agy це бачить і завершується сам.
                if proc.stdin is not None:
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 10)
            except (TimeoutError, ConnectionError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        self.proc = None
