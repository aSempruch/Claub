"""Discord's view of a running turn: its tool calls and narration as activity messages in the channel.

This is the Discord connector's formatting of the turn's events
(``turn_events``): the subtext markup, the icons and the message length
limit are Discord's and live only here; nothing else uses them.

A turn's tool calls and narration (what the agent writes before a tool call)
share one activity message, posted at the first item and edited as more
arrive, so the channel reads like Claude Code's terminal (text, then the calls
it led to, then more text) without a message, or a notification, per step.
The reply then posts as its own message, so it alone notifies.

The message stays short however long the turn runs. Narration starts a step:
it and the calls after it. Consecutive calls to the same tool share one line
listing their arguments, e.g. ``📖 Read ×3: `a.md`, `b.md`, `c.md```. The
step in progress shows its last few lines that way, under one summary line
counting its earlier calls by tool. A finished step keeps its narration but
its calls shrink to one summary line, e.g. ``📖 Read ×6 · ✏️ Edit ×2: `a.py```,
which names only the files the step changed. The turn's last step finishes
when the turn ends. When steps no longer fit in a message, the oldest fold
into one summary line at the top and their narration is dropped. A step too
long for a message by itself continues in a new one, as do items after a
steer. Edits are batched to stay under Discord's edit rate limit. Progress
never affects the reply: a failed send or edit hides the turn's remaining tool
calls, and narration that cannot be posted is logged and dropped.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from claude_assistant.discord.chunker import chunk_message
from claude_assistant.turn_events import Narration, ToolInfo, ToolUse, TurnEvent, preview, tool_info

log = logging.getLogger(__name__)

# Stays clear of Discord's 2000-character message limit.
MESSAGE_LIMIT = 1900
# The longest argument text on one call's line (the core's ``ToolInfo.detail`` is the whole of it).
PREVIEW_CHARS = 90
# Argument text shown on a line of grouped calls before the rest become "+N more".
GROUP_PREVIEW_CHARS = 150
# Lines of calls the step in progress shows below the summary of its earlier calls.
LIVE_LINES = 4
EDIT_INTERVAL_S = 1.5
DISCORD_CALL_TIMEOUT_S = 10.0

_TOOL, _TEXT = "tool", "text"
_FOLDED = "\N{MIDLINE HORIZONTAL ELLIPSIS} "

_ICONS = {
    "Read": "\N{OPEN BOOK}",
    "Write": "\N{PENCIL}️",
    "Edit": "\N{PENCIL}️",
    "MultiEdit": "\N{PENCIL}️",
    "NotebookEdit": "\N{PENCIL}️",
    "Glob": "\N{LEFT-POINTING MAGNIFYING GLASS}",
    "Grep": "\N{LEFT-POINTING MAGNIFYING GLASS}",
    "WebSearch": "\N{GLOBE WITH MERIDIANS}",
    "WebFetch": "\N{GLOBE WITH MERIDIANS}",
    "Bash": "\N{PERSONAL COMPUTER}",
    "Skill": "\N{JIGSAW PUZZLE PIECE}",
    "Task": "\N{ROBOT FACE}",
    "Agent": "\N{ROBOT FACE}",
    "TodoWrite": "\N{MEMO}",
}
_DEFAULT_ICON = "\N{WRENCH}"


@dataclass(frozen=True)
class ToolCall:
    """A tool call as shown in Discord: ``head`` names the tool, ``preview`` its argument.

    ``changes`` marks a call that changes a file, whose preview a summary line keeps.
    """

    head: str
    preview: str = ""
    changes: bool = False

    def __str__(self) -> str:
        return f"{self.head} `{self.preview}`" if self.preview else self.head


# One item of an activity message: narration text or a tool call.
_Item = tuple[str, "str | ToolCall"]


@dataclass(frozen=True)
class _Layout:
    """One activity message's items, and the calls of steps folded out of it."""

    items: tuple[_Item, ...] = ()
    folded: tuple[ToolCall, ...] = ()


def describe_tool_call(
    name: str, tool_input: Any, workspace: Path | None = None, subagent: bool = False,
) -> ToolCall:
    """A tool call as one Discord subtext line, e.g. ``-# 📖 Read `notes.md```."""
    return _call(tool_info(name, tool_input, workspace), subagent)


def _call(info: ToolInfo, subagent: bool) -> ToolCall:
    icon = _ICONS.get(info.tool, _DEFAULT_ICON) if info.server is None else _DEFAULT_ICON
    nested = "\N{DOWNWARDS ARROW WITH TIP RIGHTWARDS} " if subagent else ""
    # The detail goes in a code span; it has no backticks to end it.
    on = f" on {info.remote}" if info.remote else ""
    return ToolCall(f"-# {nested}{icon} {info.label}{on}", preview(info.detail, PREVIEW_CHARS), info.changing)


def _narration(text: str) -> list[_Item]:
    """Narration as activity items: pieces that each fit in a message."""
    return [(_TEXT, chunk) for chunk in chunk_message(text.strip(), MESSAGE_LIMIT) if chunk.strip()]


class _Editable(Protocol):
    async def edit(self, *, content: str) -> Any: ...


class ToolProgress:
    """The activity messages for one agent turn.

    ``send`` posts a new message as the agent, ideally without a push
    notification, and returns it; the returned
    message must support ``edit(content=...)``. ``show``, ``add`` and ``narrate`` are
    synchronous so the stream reader can call them; Discord calls happen in a
    background task, in the order the items arrived.
    """

    def __init__(
        self, send: Callable[[str], Awaitable[_Editable]], interval: float = EDIT_INTERVAL_S,
        workspace: Path | None = None,
    ) -> None:
        self._send = send
        self._interval = interval
        self._workspace = workspace
        self._message: _Editable | None = None
        self._layout = _Layout()
        self._shown = ""
        self._pending: list[_Item] = []
        self._split = False
        self._failed = False
        self._wake = asyncio.Event()
        self._closing = asyncio.Event()
        self._task: asyncio.Task | None = None

    def show(self, event: TurnEvent) -> None:
        """Show a turn's event: a tool call (its paths relative to the workspace) or narration; others are not shown."""
        if isinstance(event, ToolUse):
            self.add(describe_tool_call(event.name, event.input, self._workspace, event.subagent))
        elif isinstance(event, Narration):
            self.narrate(event.text)

    def add(self, call: ToolCall) -> None:
        """Show a tool call."""
        if not self._failed:
            self._queue(_TOOL, call)

    def narrate(self, text: str) -> None:
        """Show text the agent wrote before a tool call."""
        for _, chunk in _narration(text):
            self._queue(_TEXT, chunk)

    def _queue(self, kind: str, item: str | ToolCall) -> None:
        if self._closing.is_set():
            return
        self._pending.append((kind, item))
        self._wake.set()
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def split(self) -> None:
        """Show later items in a new message, e.g. below a steered user message."""
        if self._message is not None:
            self._split = True

    async def close(self) -> None:
        """Show any remaining items; returns once the activity messages are final."""
        self._closing.set()
        if self._task is None:
            return
        self._wake.set()
        try:
            async with asyncio.timeout(DISCORD_CALL_TIMEOUT_S * 2):
                await self._task
        except TimeoutError:
            self._task.cancel()
            log.warning("Tool progress did not finish in time; leaving it as is")

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            await self._flush()
            if self._closing.is_set():
                await self._finish()
                return
            try:
                await asyncio.wait_for(self._closing.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def _flush(self) -> None:
        while self._pending:
            if self._split:
                await self._finish()
            layout, taken = self._layout, 0
            for item in self._pending:
                grown = _fit(layout, item)
                if grown is None:
                    break
                layout, taken = grown, taken + 1
            if not taken:
                if self._message is not None:
                    await self._finish()
                    continue
                # Items are shorter than a message, so a new one always fits;
                # this only guards against looping forever.
                layout, taken = _Layout((self._pending[0],)), 1
            del self._pending[:taken]
            self._layout = layout
            await self._show(_render(layout, final=False))

    async def _finish(self) -> None:
        """Show the message's last step as finished; later items start a new message."""
        if self._message is not None:
            final = _render(self._layout, final=True)
            if final != self._shown and len(final) <= MESSAGE_LIMIT:
                await self._show(final)
        self._message, self._layout, self._shown, self._split = None, _Layout(), "", False

    async def _show(self, content: str) -> None:
        try:
            async with asyncio.timeout(DISCORD_CALL_TIMEOUT_S):
                if self._message is None:
                    self._message = await self._send(content)
                else:
                    await self._message.edit(content=content)
            self._shown = content
        except Exception:
            log.warning("Tool progress update failed; hiding the turn's remaining tool calls",
                        exc_info=True)
            self._failed = True
            self._pending = [item for item in self._pending if item[0] == _TEXT]
            self._message, self._layout, self._shown = None, _Layout(), ""


def _fit(layout: _Layout, item: _Item) -> _Layout | None:
    """``layout`` with ``item`` added, folding its oldest steps until it fits in a
    message; None if it cannot fit even with only the last step left."""
    items, folded = layout.items + (item,), layout.folded
    while len(_render(_Layout(items, folded), final=False)) > MESSAGE_LIMIT:
        # A step is narration and the calls after it, so the first step ends
        # at the first narration that follows a call.
        cut = next((i for i in range(1, len(items))
                    if items[i][0] == _TEXT and items[i - 1][0] == _TOOL), None)
        if cut is None:
            return None
        folded += tuple(value for kind, value in items[:cut] if kind == _TOOL)
        items = items[cut:]
    return _Layout(items, folded)


def _render(layout: _Layout, final: bool) -> str:
    """One message's text. Unless ``final``, its last run of calls is still in progress."""
    lines: list[tuple[str, str]] = []
    if layout.folded:
        lines.append((_TOOL, _summary(layout.folded, lead=_FOLDED)))
    runs: list[tuple[str, list]] = []
    for kind, value in layout.items:
        if runs and runs[-1][0] == kind:
            runs[-1][1].append(value)
        else:
            runs.append((kind, [value]))
    for i, (kind, values) in enumerate(runs):
        if kind == _TEXT:
            lines += [(_TEXT, text) for text in values]
        else:
            live = not final and i == len(runs) - 1
            lines += [(_TOOL, line) for line in _call_lines(values, live)]
    return _join(lines)


def _call_lines(calls: Sequence[ToolCall], live: bool) -> list[str]:
    """A step's calls: the last few in full while it runs, then one summary line."""
    groups: list[list[ToolCall]] = []
    for call in calls:
        if groups and groups[-1][0].head == call.head:
            groups[-1].append(call)
        else:
            groups.append([call])
    if len(groups) == 1 or (live and len(groups) <= LIVE_LINES + 1):
        return [_group_line(group) for group in groups]
    if not live:
        return [_summary(calls)]
    earlier = [call for group in groups[:-LIVE_LINES] for call in group]
    return [_summary(earlier)] + [_group_line(group) for group in groups[-LIVE_LINES:]]


def _group_line(calls: Sequence[ToolCall]) -> str:
    """Consecutive calls to one tool, e.g. ``-# 📖 Read ×3: `a.md`, `b.md` +1 more``."""
    return _counted(calls[0].head, len(calls), (call.preview for call in calls))


def _summary(calls: Iterable[ToolCall], lead: str = "") -> str:
    """Calls counted by tool on one line, naming only the files they changed."""
    by_head: dict[str, list[ToolCall]] = {}
    for call in calls:
        by_head.setdefault(call.head, []).append(call)
    return "-# " + lead + " \N{MIDDLE DOT} ".join(
        _counted(head.removeprefix("-# "), len(same),
                 (call.preview for call in same if call.changes))
        for head, same in by_head.items()
    )


def _counted(head: str, count: int, previews: Iterable[str]) -> str:
    """``head`` with its call count and as many distinct previews as fit."""
    line = f"{head} \N{MULTIPLICATION SIGN}{count}" if count > 1 else head
    distinct = list(dict.fromkeys(preview for preview in previews if preview))
    shown: list[str] = []
    for preview in distinct:
        if shown and sum(map(len, shown)) + len(preview) > GROUP_PREVIEW_CHARS:
            break
        shown.append(preview)
    if shown:
        line += (": " if count > 1 else " ") + ", ".join(f"`{preview}`" for preview in shown)
    if len(distinct) > len(shown):
        line += f" +{len(distinct) - len(shown)} more"
    return line


def _join(lines: list[tuple[str, str]]) -> str:
    """One message's text: each line on its own, a blank line between narration pieces."""
    text = ""
    for i, (kind, line) in enumerate(lines):
        if i:
            text += "\n\n" if kind == _TEXT and lines[i - 1][0] == _TEXT else "\n"
        text += line[:MESSAGE_LIMIT]
    return text
