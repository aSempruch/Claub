"""What a running turn reports and what it leaves: one stream of events, one result.

An agent process reports a turn as it runs through one callback, which gets
each ``TurnEvent`` in the order the agent produced it, and returns a
``TurnResult`` when the turn ends. The runtime and the core pass the
callback through unchanged; whoever shows the turn (the app, Discord, a
voice call) reads the events it wants and formats them its own way. Nothing
here knows how any of them looks.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The longest ``ToolInfo.detail``.
DETAIL_CHARS = 90
# The argument that best says what a call is about, per built-in tool (Claude Code & Antigravity CLI).
_DETAIL_KEYS = {
    "Read": "file_path", "Write": "file_path", "Edit": "file_path",
    "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
    "Glob": "pattern", "Grep": "pattern", "WebSearch": "query", "WebFetch": "url",
    "Bash": "command", "Skill": "skill", "Task": "description", "Agent": "description",
    # Antigravity CLI (agy) built-ins
    "read_file": "Path", "view_file": "AbsolutePath", "write_file": "Path", "write_to_file": "TargetFile",
    "edit_file": "Path", "replace_file_content": "TargetFile", "multi_replace_file_content": "TargetFile",
    "list_dir": "DirectoryPath", "find_by_name": "Pattern", "grep_search": "Query",
    "run_command": "CommandLine", "search_web": "query", "read_url": "Url", "read_url_content": "Url",
    "invoke_subagent": "Role",
}
_PATH_KEYS = {"file_path", "notebook_path", "path", "Path", "AbsolutePath", "TargetFile", "DirectoryPath"}
# Tools that change a file.
_CHANGING_TOOLS = {
    "Write", "Edit", "MultiEdit", "NotebookEdit",
    "write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content",
}


@dataclass(frozen=True)
class TextDelta:
    """A piece of the main chain's text as it is written; a blank line comes between two text blocks.

    The text may turn out to be narration (a ``Narration`` then repeats it
    whole) or the reply.
    """

    text: str


@dataclass(frozen=True)
class ToolUse:
    """A tool call, as the agent makes it; ``subagent`` when a subagent made it."""

    name: str
    input: dict
    subagent: bool = False


@dataclass(frozen=True)
class Narration:
    """Main-chain text that a tool call followed: what the agent wrote on its way, not its reply."""

    text: str


TurnEvent = TextDelta | ToolUse | Narration
OnEvent = Callable[[TurnEvent], None]


@dataclass(frozen=True)
class ToolInfo:
    """What a tool call is, in fields any client can draw.

    ``tool`` is the tool's own name and ``server`` its MCP server (None for
    a built-in tool); ``label`` names both (``hass.get_state``). ``detail``
    is the argument that says what the call is about, on one short line (a
    path relative to the workspace, a query, a command), or empty.
    ``changing`` marks a call that changes a file.
    """

    tool: str
    server: str | None
    label: str
    detail: str
    changing: bool


def tool_info(name: str, tool_input: Any, workspace: Path | None = None) -> ToolInfo:
    """Describe a call of the tool the CLI names *name* (``Read``, ``mcp__<server>__<tool>``)."""
    server, tool, label = None, name, name
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__"):].partition("__")
        label = f"{server}.{tool}" if tool else server
    key = _DETAIL_KEYS.get(name)
    value = tool_input.get(key) if key and isinstance(tool_input, dict) else None
    if value is None and key is None and isinstance(tool_input, dict):
        # MCP and other tools: the first short string argument.
        for candidate, item in tool_input.items():
            if isinstance(item, str) and item.strip():
                key, value = candidate, item
                break
    detail = ""
    if isinstance(value, str) and value.strip():
        if key in _PATH_KEYS and workspace is not None:
            prefix = workspace.as_posix().rstrip("/") + "/"
            if value.startswith(prefix):
                value = value[len(prefix):]
        # One line; no backticks, so a client may show it as code (v2 has served it so since 2.0).
        value = re.sub(r"\s+", " ", value.replace("`", "'")).strip()
        if len(value) > DETAIL_CHARS:
            value = value[:DETAIL_CHARS - 1] + "\N{HORIZONTAL ELLIPSIS}"
        detail = value
    return ToolInfo(tool, server, label, detail, name in _CHANGING_TOOLS)


@dataclass(frozen=True)
class TurnResult:
    """What the agent wrote in a turn.

    ``text`` is all of it as one reply, for a turn nobody showed while it
    ran. ``reply`` is the part after its last tool call: what is left for
    whoever showed the narration as it came. ``narration`` is those
    pieces, each as it was reported. A turn without tool calls has the
    same text in ``text`` and ``reply`` and no narration.

    ``said`` is what the archive keeps: the narration and the reply. A
    ``[REPLY]`` marker drops scratch text within a piece, so narration
    the user saw stays even when the reply had scratch before it.

    ``limited`` is set when the subscription's usage limit stopped the turn
    (``usage_limit``), with ``limit_resets`` its reset (Unix seconds) when
    known.
    """

    text: str
    reply: str = None  # type: ignore[assignment]  # default: ``text``
    narration: tuple[str, ...] = ()
    limited: bool = False
    limit_resets: float | None = None

    @property
    def said(self) -> str:
        return "\n\n".join(piece for piece in (*self.narration, self.reply) if piece)

    def __post_init__(self) -> None:
        if self.reply is None:
            object.__setattr__(self, "reply", self.text)
