"""Debug CLI for talking to a configured agent without session persistence.

Builds the process the way the runtime does (``ProcessBuilder.build_process``),
from the store's topic settings, so all the flags an agent normally runs
with (its granted MCP servers, --allowedTools, --disallowedTools, --model,
--effort) are applied automatically — the only
differences from a live agent are that --resume is never passed,
--no-session-persistence is added, no lifecycle hook runs, and its
conversation is ``debug`` (for the harness tools and the browser lease).

Usage:
    python -m claude_assistant.debug_agent <name> [-p PROMPT] [--voice]

One-shot (with -p): send the prompt, print the response, exit.
Interactive (no -p): read lines from stdin, print each response; EOF exits.
Voice mode selects the agent's production voice model and settings while keeping
text input/output, so it deliberately bypasses Discord audio, STT, and TTS.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claude_process import AgentProcess
from claude_assistant.config import discover_skills, load_config
from claude_assistant.features import default_features, harness_of
from claude_assistant.layout import Layout
from claude_assistant.instance import _resolve_paths
from claude_assistant.main import use_claub_tmpdir
from claude_assistant.store import DB_NAME, SchemaTooNew, SchemaTooOld, Store

log = logging.getLogger("claude_assistant.debug_agent")


# The debug CLI's conversation, as harness tools and the browser lease see it.
DEBUG_CONVERSATION = "debug"


def _build_process(agent_name: str, *, voice: bool = False) -> AgentProcess:
    """The agent's process as the runtime builds it (its topic's settings from the store), for conversation ``debug``."""
    use_claub_tmpdir()
    claub_home, config_dir = _resolve_paths()
    config = load_config(config_dir / "agents.yaml")

    # Never migrate: that is the bot's first start on this image.
    db_path = claub_home / "data" / DB_NAME
    try:
        if not db_path.is_file():
            raise SchemaTooOld(f"no {db_path}: start the bot on this image first")
        store = Store.open(db_path, migrate=False)
    except (SchemaTooOld, SchemaTooNew) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)
    # A label names a top-level topic.
    known_labels = [t.agent for t in store.topics.top_level() if t.agent]
    if agent_name not in known_labels:
        store.close()
        print(f"error: unknown agent {agent_name!r}. known: {', '.join(sorted(known_labels))}", file=sys.stderr)
        sys.exit(2)
    mcp_config = config_dir / "mcp.json"
    runtime = AgentRuntime(
        config=config,
        layout=Layout.of(claub_home, store),
        store=store,
        config_dir=config_dir,
        mcp_config=mcp_config if mcp_config.exists() else None,
        all_skills=discover_skills(config_dir / "skills"),
    )
    # The bot's harness servers, which it reaches on the bot's embedded server.
    runtime.builder.harness = harness_of(default_features(config))
    # Its own conversation id: harness tools need one, and its browser calls
    # then wait for the browser lease like any other conversation's. No
    # lifecycle hooks: the debug process must not touch the live agent's state.
    return runtime.builder.build_process(agent_name, DEBUG_CONVERSATION, voice=voice, debug=True)


async def _run_one_shot(process: AgentProcess, prompt: str) -> None:
    await process.start(None)
    try:
        reply = (await process.send_message(prompt)).text
        print(reply)
    finally:
        await process.stop()


async def _run_interactive(process: AgentProcess) -> None:
    await process.start(None)
    loop = asyncio.get_running_loop()
    try:
        print("debug agent ready. type a message and press enter. EOF exits.", file=sys.stderr)
        while True:
            sys.stderr.write("> ")
            sys.stderr.flush()
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            prompt = line.rstrip("\n")
            if not prompt:
                continue
            reply = (await process.send_message(prompt)).text
            print(reply, flush=True)
    finally:
        await process.stop()


async def _run(agent_name: str, prompt: str | None, *, voice: bool = False) -> None:
    process = _build_process(agent_name, voice=voice)
    if prompt is not None:
        await _run_one_shot(process, prompt)
    else:
        await _run_interactive(process)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser(
        prog="claude_assistant.debug_agent",
        description="Talk to a configured agent without session persistence.",
    )
    parser.add_argument("agent", help="a top-level topic's label")
    parser.add_argument(
        "-p",
        "--prompt",
        help="send this prompt and exit; omit for interactive mode",
    )
    parser.add_argument(
        "--voice",
        action="store_true",
        help="use the production voice model with text input/output (no STT or TTS)",
    )
    args = parser.parse_args()

    try:
        asyncio.run(_run(args.agent, args.prompt, voice=args.voice))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
