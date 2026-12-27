"""A running turn's activity and reply, live, for protocol v2 (spec section 5, "Ephemeral frames").

``activity_item`` turns a tool call or a narration (the turn's events,
``turn_events``) into an ``ActivityItem``: the tool, its MCP server, a label, a
detail (a path relative to the workspace, a query, a command), whether it
writes. No markup: clients draw items themselves.

``LiveTurn`` holds one turn's items: it sends new ones in ``activity``
frames at most every ``INTERVAL_S``, keeps the last ``KEEP`` for a socket
that connects mid-turn (``reset``), and sends the text as it is written
as ``reply_delta`` chunks (markers removed). Items still pending are sent
before the next chunk, so a frame that adds items always comes before the
text written after them: clients drop the live text they hold when one
arrives (protocol 2.7; that text is now a narration item, or scratch). Every
frame names the calls that have no result yet (``running``, 2.48), so a
client marks the call under way and not the last one made, which may only be
waiting for it. The stored message replaces the chunks; the items end in the
turn's activity notice.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

from claude_assistant.speech import MarkerFilter
from claude_assistant.turn_events import Narration, TextDelta, ToolDone, ToolUse, TurnEvent, tool_info

INTERVAL_S = 1.5
KEEP = 50
WRITTEN_KEEP = 4000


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


def summary(items: list[dict]) -> str:
    """A few words for a finished turn's activity: "Read, Edit and 2 more" style."""
    tools = [i["label"] for i in items if i["kind"] == "tool"]
    if not tools:
        return "Thought it through" if items else "Nothing"
    names = list(dict.fromkeys(tools))
    shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    return f"{len(tools)} step{'s' if len(tools) != 1 else ''}: {shown}"


class LiveTurn:
    """One running turn of a conversation, as v2's sockets see it (see the module docstring)."""

    def __init__(self, hub: Any, conversation_id: str, workspace: Path | None = None) -> None:
        self.hub, self.conversation_id, self.workspace = hub, conversation_id, workspace
        self.turn_id: str | None = None
        self.items: list[dict] = []
        self._pending: list[dict] = []
        self._unfinished: dict[str, dict] = {}  # calls without a result yet, by the agent's id, oldest first
        self._told: list[str] = []  # the ``running`` last sent
        self._flusher: asyncio.Task | None = None
        self._markers = MarkerFilter()
        self.written = ""  # the reply so far, markers removed (the last WRITTEN_KEEP characters)
        # What the turn waits on, from a local model's server (``local_llm``): {"status", "phase", "progress"}.
        self.waiting_on: dict | None = None

    # --- what the runtime reports ---

    def turn(self, turn_id: int | None) -> None:
        self.turn_id = None if turn_id is None else f"u_{turn_id}"

    def show(self, event: TurnEvent) -> None:
        """A turn event: a tool call or narration becomes an item, text a chunk of the reply."""
        if isinstance(event, ToolUse):
            item = activity_item(len(self.items) + 1, event.name, event.input, event.subagent, self.workspace)
            if event.id:
                self._unfinished[event.id] = item
            self._add(item)
        elif isinstance(event, ToolDone):
            if self._unfinished.pop(event.id, None) is not None:
                self._flush_soon()
        elif isinstance(event, Narration):
            if event.text.strip():
                self._add(narration_item(len(self.items) + 1, event.text))
        elif isinstance(event, TextDelta):
            self.text(event.text)

    def text(self, chunk: str) -> None:
        """A piece of the reply as it is written: sent at once, as a chunk to append."""
        clean = self._markers.feed(chunk)
        self.written = (self.written + clean)[-WRITTEN_KEEP:]
        if clean and self.turn_id:
            self.flush()  # the steps before this text first (2.7)
            self.hub.ephemeral({"type": "reply_delta", "conversation_id": self.conversation_id,
                                "turn_id": self.turn_id, "text": clean})

    def status(self, status: dict | None) -> None:
        """What the turn waits on now (``local_llm``), or None when it waits on nothing: a ``turn_status`` frame (2.42)
        when it changed."""
        if status == self.waiting_on:
            return
        self.waiting_on = status
        frame = self.status_frame()
        if frame is not None:
            self.hub.ephemeral(frame)

    def status_frame(self) -> dict | None:
        """The ``turn_status`` frame of what the turn waits on now (a null status when nothing)."""
        if not self.turn_id:
            return None
        waiting = self.waiting_on or {}
        frame = {"type": "turn_status", "conversation_id": self.conversation_id, "turn_id": self.turn_id,
                 "status": waiting.get("status")}
        if waiting:
            frame["phase"] = waiting.get("phase")
            frame["progress"] = waiting.get("progress")
        return frame

    # --- frames ---

    def _add(self, item: dict) -> None:
        self.items.append(item)
        self._pending.append(item)
        self._flush_soon()

    @property
    def running(self) -> list[str]:
        """The items of the calls without a result, the one under way first: the oldest, but a subagent's before the
        call that started the subagent."""
        return [i["id"] for i in sorted(self._unfinished.values(), key=lambda i: not i["subagent"])]

    def _flush_soon(self) -> None:
        if self._flusher is None or self._flusher.done():
            with contextlib.suppress(RuntimeError):  # no running loop: flushed at close
                self._flusher = asyncio.get_running_loop().create_task(self._flush_later())

    async def _flush_later(self) -> None:
        await asyncio.sleep(INTERVAL_S)
        self.flush()

    def flush(self) -> None:
        running = self.running
        if (self._pending or running != self._told) and self.turn_id:
            items, self._pending, self._told = self._pending, [], running
            self.hub.ephemeral({"type": "activity", "conversation_id": self.conversation_id,
                                "turn_id": self.turn_id, "items": items, "reset": False,
                                "running": running})

    def reset_frame(self) -> dict | None:
        """What a socket that joins now is sent after ``caught_up``: the last items, replacing what it holds."""
        if not self.turn_id:
            return None
        return {"type": "activity", "conversation_id": self.conversation_id, "turn_id": self.turn_id,
                "items": self.items[-KEEP:], "reset": True, "running": self.running}

    @property
    def summary(self) -> str:
        """A few words for the turn's activity so far (what a stored activity notice shows)."""
        return summary(self.items)

    def close(self) -> str | None:
        """The turn is over: send what is pending; returns the activity to keep (JSON), None when nothing ran."""
        if self._flusher is not None:
            self._flusher.cancel()
        self.flush()
        if self.waiting_on is not None:
            self.status(None)
        if not self.items:
            return None
        return json.dumps({"items": self.items, "summary": self.summary})
