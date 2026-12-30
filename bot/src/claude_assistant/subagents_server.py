"""The ``subagents`` harness server: an agent starts, messages, stops and lists background subagents.

Built in like ``topics``: each process but a subagent's gets its entry (``harness_mcp_config``), naming its
conversation (``HarnessAuth.caller``). The work is ``subagents.Subagents``; this module turns tool calls into it
and its answers into words for the agent.
"""
from __future__ import annotations

import json
from collections.abc import Container

import fastmcp
from starlette.requests import Request

from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.subagents import MAX_RUNNING, SubagentError, Subagents, card_json

START_DESCRIPTION = (
    "Start a subagent: a fresh agent in this topic, on any model Claub runs (Gemini, Codex or Claude), that "
    "works in the background on the task you give it while you carry on. It has this topic's instructions, "
    "notes, skills, tools and working folder, but not this conversation (unless fork is true), and it cannot "
    "ask the user anything, schedule, or start subagents of its own. This returns at once; when it finishes, "
    "its final message comes back to you as a <subagent-notification> (into your running turn, or as a new "
    "turn), so never wait or poll for it. Nothing keeps subagents apart: when several touch the same files, "
    f"say in the prompt how they share the work. At most {MAX_RUNNING} run at once per conversation.\n"
    "\nArgs:\n"
    "    description: A 3-5 word label the user sees on its card (optional when subagent is given).\n"
    "    prompt: The whole task, with every bit of context it needs, and what its final message should say.\n"
    "    subagent: Optional name of a saved subagent from this topic's subagents/ folder (listed under "
    "## Subagents). Loads its role prompt, default model/effort (unless overridden), and tool limits.\n"
    "    model: The model to run it on (as /model names them, e.g. a gemini-*, gpt-* or Claude model); default "
    "the saved subagent's model or this topic's.\n"
    "    effort: low, medium, high, xhigh or max; default the saved subagent's effort or the model's for this topic.\n"
    "    fork: true gives it this conversation so far as context before the prompt.\n"
)


def create_subagents_server(subagents: Subagents, known: Container[str], *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """Serve ``start_subagent``, ``message_subagent``, ``stop_subagent`` and ``list_subagents``."""
    mcp = fastmcp.FastMCP(name="claub-subagents")

    async def start_subagent(
        prompt: str, description: str = "", subagent: str | None = None, model: str | None = None,
        effort: str | None = None, fork: bool = False,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        try:
            agent, conversation = auth.caller(request, known)
            started = subagents.start(agent, conversation, description=description, prompt=prompt, subagent=subagent,
                                      model=model, effort=effort, fork=bool(fork))
        except (ValueError, SubagentError) as exc:
            return f"Error: {exc}"
        return json.dumps(started)

    mcp.tool(start_subagent, name="start_subagent", description=START_DESCRIPTION)

    @mcp.tool()
    async def message_subagent(
        subagent_id: str, message: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Send a subagent of this conversation another message: into its running turn ("steered"), or as its
        next turn when it is idle or was interrupted ("queued"). Each turn it finishes hands back to you again.

        Args:
            subagent_id: Its id, from start_subagent or list_subagents.
            message: What to tell it.
        """
        try:
            agent, conversation = auth.caller(request, known)
            return json.dumps({await subagents.message(agent, conversation, subagent_id, message): True})
        except (ValueError, SubagentError) as exc:
            return f"Error: {exc}"

    @mcp.tool()
    async def stop_subagent(
        subagent_id: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Stop a running subagent of this conversation. Its handback then arrives with status "stopped".

        Args:
            subagent_id: Its id, from start_subagent or list_subagents.
        """
        try:
            _, conversation = auth.caller(request, known)
            stopped = await subagents.stop(conversation, subagent_id)
        except (ValueError, SubagentError) as exc:
            return f"Error: {exc}"
        return json.dumps({"stopped": stopped} if stopped else {"stopped": False, "note": "it was not running"})

    @mcp.tool()
    async def list_subagents(
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """This conversation's subagents: id, description, model, status (running, completed, failed, stopped,
        interrupted) and the first line of the last result. Results themselves come only by handback."""
        try:
            _, conversation = auth.caller(request, known)
        except ValueError as exc:
            return f"Error: {exc}"
        return json.dumps([card_json(card) for card in subagents.list(conversation)])

    return mcp
