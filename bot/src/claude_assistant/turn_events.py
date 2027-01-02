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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .providers import PROVIDERS

# Bounded one-line tool preview. App activity keeps the original command separately in steps.py.
# Discord cuts this further with preview.
DETAIL_CHARS = 4000
# The argument that best says what a call is about, per built-in tool of every provider.
_DETAIL_KEYS = {tool: key for provider in PROVIDERS for tool, key in provider.tool_detail_keys.items()}
# Arguments that name a file (``path``: any other tool's).
_PATH_KEYS = {"path", *(key for provider in PROVIDERS for key in provider.tool_path_keys)}
# Tools that change a file.
_CHANGING_TOOLS = {tool for provider in PROVIDERS for tool in provider.changing_tools}
# The remote-workspace MCP server's tools mirror the built-in ones on another host, so a call of one
# is drawn as that built-in tool on its workspace: tool -> (the built-in it mirrors, its detail key).
# A server by another name, or none at all, is an ordinary MCP server.
REMOTE_SERVER = "remote-workspace"
_REMOTE_TOOLS = {
    "exec": ("Bash", "command"), "read_file": ("Read", "path"), "write_file": ("Write", "path"),
    "edit_file": ("Edit", "path"), "search_files": ("Grep", "pattern"), "find_files": ("Glob", "pattern"),
    "list_directory": ("List", "path"), "download_file": ("Download", "path"),
    "open_workspace": ("Connect", "root"), "close_workspace": ("Disconnect", None),
    "list_workspaces": ("Workspaces", None), "open_terminal": ("Terminal", "command"),
    "terminal_io": ("Terminal", "input"), "close_terminal": ("Terminal", None),
    "list_terminals": ("Terminal", None), "request_sudo_access": ("Sudo", "reason"),
}
_REMOTE_CHANGING = {"write_file", "edit_file"}


@dataclass(frozen=True)
class TextDelta:
    """A piece of the main chain's text as it is written; a blank line comes between two text blocks.

    The text may turn out to be narration (a ``Narration`` then repeats it
    whole) or the reply.
    """

    text: str


@dataclass(frozen=True)
class ToolUse:
    """A tool call, as the agent makes it; ``subagent`` when a subagent made it. ``id`` is the one its ``ToolDone``
    names, empty when the process does not say when it ends."""

    name: str
    input: dict
    subagent: bool = False
    id: str = field(default="", compare=False)
    title: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ToolDone:
    """The tool call *id* has its result. Calls made together may run one after another, so a call can wait long
    after its ``ToolUse``."""

    id: str


@dataclass(frozen=True)
class Narration:
    """Short main-chain text that a tool call followed: what the agent wrote on its way, not its reply."""

    text: str


@dataclass(frozen=True)
class ReplyPart:
    """A whole piece of the reply, written before the turn goes on: with a message steered into it, which what comes
    next answers, or with more tool calls after an answer (``is_answer``). It stays part of the reply
    (``TurnResult.reply``)."""

    text: str


# From this length, text that a tool call follows is an answer and not narration. Agents often answer and then go on
# (save a note, take up a message sent meanwhile), and the clients fold narration away. Measured 2027-01-02 on 1,732
# pieces written before a tool call: the longest narration had 376 characters, the answer that was lost about 2,000.
ANSWER_CHARS = 500


def is_answer(text: str) -> bool:
    """Whether main-chain *text* that a tool call followed belongs in the reply all the same."""
    return len(text) >= ANSWER_CHARS


@dataclass(frozen=True)
class Compaction:
    status: str


@dataclass(frozen=True)
class Thinking:
    """A model reported reasoning activity. No contents cross this boundary."""


TurnEvent = Thinking | Compaction | TextDelta | ToolUse | ToolDone | Narration | ReplyPart
OnEvent = Callable[[TurnEvent], None]


@dataclass(frozen=True)
class ToolInfo:
    """What a tool call is, in fields any client can draw.

    ``tool`` is the tool's own name and ``server`` its MCP server (None for
    a built-in tool); ``label`` names both (``hass.get_state``). ``detail``
    is the argument that says what the call is about, on one short line (a
    path relative to the workspace, a query, a command), or empty.
    ``changing`` marks a call that changes a file. ``remote`` names the
    host or workspace a remote-workspace call runs on (``REMOTE_SERVER``);
    such a call is described as the built-in tool it mirrors (``Bash``,
    ``Read``), with no server.
    """

    tool: str
    server: str | None
    label: str
    detail: str
    changing: bool
    remote: str | None = None


def tool_info(name: str, tool_input: Any, workspace: Path | None = None) -> ToolInfo:
    """Describe a call of the tool the CLI names *name* (``Read``, ``mcp__<server>__<tool>``)."""
    server, tool, label = None, name, name
    if name.startswith("mcp__"):
        server, _, tool = name[len("mcp__"):].partition("__")
        label = f"{server}.{tool}" if tool else server
        if server == REMOTE_SERVER and tool:
            return _remote_info(tool, tool_input if isinstance(tool_input, dict) else {})
    key = _DETAIL_KEYS.get(name)
    value = tool_input.get(key) if key and isinstance(tool_input, dict) else None
    if value is None and key is None and isinstance(tool_input, dict):
        # MCP and other tools: the first short string argument.
        for candidate, item in tool_input.items():
            if isinstance(item, str) and item.strip():
                key, value = candidate, item
                break
    if isinstance(value, str) and key in _PATH_KEYS and workspace is not None:
        prefix = workspace.as_posix().rstrip("/") + "/"
        if value.startswith(prefix):
            value = value[len(prefix):]
    return ToolInfo(tool, server, label, _one_line(value), name in _CHANGING_TOOLS)


def _remote_info(tool: str, args: dict) -> ToolInfo:
    """A remote-workspace call as the built-in tool it mirrors, on its workspace (or host)."""
    builtin, key = _REMOTE_TOOLS.get(tool, (tool, None))
    value = args.get(key) if key else None
    if tool == "edit_file" and not value and isinstance(args.get("files"), list):
        value = f"{len(args['files'])} files"
    elif tool == "list_directory" and not value:
        value = "."
    elif tool not in _REMOTE_TOOLS:
        value = next((v for k, v in args.items() if k not in ("workspace", "target") and isinstance(v, str) and v.strip()), None)
    where = next((args[k] for k in ("workspace", "target", "name") if isinstance(args.get(k), str) and args[k].strip()), "")
    return ToolInfo(builtin, None, builtin, _one_line(value), tool in _REMOTE_CHANGING, _one_line(where) or "remote")


def _one_line(value: Any) -> str:
    """*value* on one line with no backticks (so a client may show it as code; v2 has since 2.0), or empty."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return preview(re.sub(r"\s+", " ", value.replace("`", "'")).strip(), DETAIL_CHARS)


def preview(text: str, limit: int) -> str:
    """*text* cut to *limit* characters, an ellipsis at the end when cut."""
    return text[:limit - 1] + "\N{HORIZONTAL ELLIPSIS}" if len(text) > limit else text


@dataclass(frozen=True)
class TurnResult:
    """What the agent wrote in a turn.

    ``text`` is all of it as one reply, for a turn nobody showed while it
    ran. ``reply`` is the part after its last tool call, after any answer
    written before one (``is_answer``): what is left for whoever showed the
    narration as it came. ``narration`` is the other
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
