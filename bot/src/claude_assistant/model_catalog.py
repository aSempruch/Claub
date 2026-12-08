"""Models Claude Code offers, for /model autocomplete.

Claude Code reports its catalog over the stream-json protocol Claub already
speaks to it, without starting a turn: it answers an ``initialize`` control
request with its model picker entries. A short-lived process is started for
the query and killed.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Discord caps an autocomplete choice's display name at 100 characters.
_LABEL_LIMIT = 100


@dataclass(frozen=True)
class ModelOption:
    value: str  # what /model receives and the CLI's --model accepts
    label: str  # what the autocomplete menu shows


async def list_models(timeout: float = 30) -> list[ModelOption]:
    return await _claude_models(timeout)


def _option(value: str, name: str | None, description: str | None) -> ModelOption:
    label = " — ".join(p for p in (name or value, description) if p)
    if len(label) > _LABEL_LIMIT:
        label = label[: _LABEL_LIMIT - 1] + "…"
    return ModelOption(value, label)


async def _claude_models(timeout: float) -> list[ModelOption]:
    def pick(msg: dict) -> list[dict] | None:
        if msg.get("type") != "control_response":
            return None
        response = msg.get("response") or {}
        if response.get("request_id") != "models":
            return None
        if response.get("subtype") == "error":
            raise RuntimeError(f"Claude initialize failed: {response.get('error')}")
        return (response.get("response") or {}).get("models") or []

    models = await _query(
        ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
         "--verbose", "--no-session-persistence"],
        [{"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}],
        pick,
        timeout,
    )
    # "default" is the CLI's own default, which /model reset already covers
    # (reset returns to the claub.yaml model, the one Claub actually runs).
    return [
        _option(m["value"], m.get("displayName"), m.get("description"))
        for m in models
        if m.get("value") and m["value"] != "default"
    ]


async def _query(
    cmd: list[str],
    requests: list[dict],
    pick: Callable[[dict], Any],
    timeout: float,
) -> Any:
    """Write ``requests`` to a JSON-lines process; return the first non-None ``pick``."""
    process = await asyncio.create_subprocess_exec(
        *cmd, cwd=tempfile.gettempdir(),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
        # Kill the whole process group: a child left holding stdout open
        # would make wait() block forever.
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(timeout):
            assert process.stdin and process.stdout
            process.stdin.write("".join(json.dumps(r) + "\n" for r in requests).encode())
            await process.stdin.drain()
            while line := await process.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and (result := pick(msg)) is not None:
                    return result
        raise RuntimeError(f"{cmd[0]} exited without listing models")
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
