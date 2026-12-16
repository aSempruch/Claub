"""Claude Code (``claude``): every model name no other provider claims.

Claude Code reports its model catalog over stream-json (answering an ``initialize`` control
request without starting a turn), and the plan's windows with every model response as a stream-json
``rate_limit_event`` whose ``rate_limit_info.unifiedWindows`` holds ``five_hour`` and ``seven_day``
``utilization`` (a fraction) and ``resetsAt`` (Unix seconds).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import tempfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import WINDOWS, ModelOption, Provider, ProviderUsage, Window, number, option

if TYPE_CHECKING:
    from ..claude_process import AgentProcess

NAME = "claude"
# The CLI's alias, so the one-shot calls follow the newest Haiku that Claude Code knows.
TRIAGE_MODEL = "haiku"
USAGE_EVENT = "rate_limit_event"
USAGE_LABEL = "Claude"


def _process_class() -> type[AgentProcess]:
    from ..claude_process import AgentProcess  # noqa: PLC0415 (claude_process imports this package)

    return AgentProcess


def available() -> bool:
    """Whether Claude Code is installed on this server."""
    return shutil.which("claude") is not None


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
        option(m["value"], m.get("displayName"), m.get("description"))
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


def from_event(event: dict, now: float) -> ProviderUsage | None:
    """The usage a Claude ``rate_limit_event`` reports; None for any other event or one without windows."""
    if event.get("type") != USAGE_EVENT:
        return None
    info = event.get("rate_limit_info")
    unified = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(unified, dict):
        return None
    windows: dict[str, Window] = {}
    for name in WINDOWS:
        raw = unified.get(name)
        if not isinstance(raw, dict):
            continue
        utilization, resets_at = number(raw.get("utilization")), number(raw.get("resetsAt"))
        if utilization is not None and resets_at is not None:
            windows[name] = Window(utilization, resets_at)
    return ProviderUsage(USAGE_LABEL, windows, now) if windows else None


def triage_argv(cli_model: str | None, prompt: str, extra_args: tuple[str, ...]) -> list[str]:
    """``claude -p`` (the prompt goes on stdin)."""
    return ["claude", "-p", *(("--model", cli_model) if cli_model else ()), "--no-session-persistence", *extra_args]


CLAUDE = Provider(
    name=NAME,
    cli="claude",
    prefix=None,
    families=(),
    process_class=_process_class,
    available=available,
    list_models=_claude_models,
    sign_in_file=None,
    credentials_message=("Claude rejected this server's credentials (`claude auth status` on the server says which). "
                         "Renew them and restart Claub."),
    triage_model=TRIAGE_MODEL,
    triage_argv=triage_argv,
    usage_event=USAGE_EVENT,
    read_usage=from_event,
    usage_key=NAME,
    usage_label=USAGE_LABEL,
    voice_model_keys=("claude",),
    tool_detail_keys={
        "Read": "file_path", "Write": "file_path", "Edit": "file_path",
        "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
        "Glob": "pattern", "Grep": "pattern", "WebSearch": "query", "WebFetch": "url",
        "Bash": "command", "Skill": "skill", "Task": "description", "Agent": "description",
    },
    tool_path_keys=frozenset({"file_path", "notebook_path"}),
    changing_tools=frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"}),
    # "You've hit your session limit · resets 6pm (America/New_York)"; also weekly ("resets Dec 2, 5pm (…)").
    limit_notices=(r"You[’']ve hit your [^\n]*?limit\b",),
)
