"""What an agent did so far, as the steps the apps draw (protocol ``ActivityItem``), from its events (``turn_events``).

``Steps`` collects them for anything that runs: a turn (``app_activity.LiveTurn`` adds the sockets' frames), a Claub
subagent's turn (``subagents``) and a background agent of the CLI's own (``claude_process``).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from claude_assistant.turn_events import Narration, ToolDone, ToolUse, TurnEvent, tool_info


# How many of the latest items a client that starts watching gets.
KEEP = 50


def activity_item(index: int, name: str, tool_input: Any, subagent: bool, workspace: Path | None = None) -> dict:
    info = tool_info(name, tool_input, workspace)
    item = {"id": f"a_{index}", "kind": "tool", "tool": info.tool, "server": info.server, "label": info.label,
            "detail": info.detail or None, "changing": info.changing, "subagent": bool(subagent),
            "text": None, "at": time.time()}
    if info.remote:
        item["remote"] = info.remote
    return item


def narration_item(index: int, text: str) -> dict:
    return {"id": f"a_{index}", "kind": "narration", "tool": None, "server": None, "label": None, "detail": None,
            "changing": False, "subagent": False, "text": text.strip(), "at": time.time()}


class Steps:
    """The items of one piece of work in order, and which of its calls have no result yet."""

    def __init__(self, workspace: Path | None = None) -> None:
        self.workspace = workspace
        self.items: list[dict] = []
        self._unfinished: dict[str, dict] = {}  # calls without a result yet, by the agent's id, oldest first

    def show(self, event: TurnEvent) -> None:
        """A tool call or a narration becomes an item; a result ends its call."""
        if isinstance(event, ToolUse):
            item = activity_item(len(self.items) + 1, event.name, event.input, event.subagent, self.workspace)
            if event.id:
                self._unfinished[event.id] = item
            self._add(item)
        elif isinstance(event, ToolDone):
            if self._unfinished.pop(event.id, None) is not None:
                self._done()
        elif isinstance(event, Narration):
            if event.text.strip():
                self._add(narration_item(len(self.items) + 1, event.text))

    def _add(self, item: dict) -> None:
        self.items.append(item)

    def _done(self) -> None:
        """A call got its result."""

    @property
    def running(self) -> list[str]:
        """The items of the calls without a result, the one under way first: the oldest, but a subagent's before the
        call that started the subagent."""
        return [i["id"] for i in sorted(self._unfinished.values(), key=lambda i: not i["subagent"])]
