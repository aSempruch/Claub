"""A running turn's activity and reply, live, for protocol v2 (spec section 5, "Ephemeral frames").

``steps.activity_item`` turns a tool call or a narration (the turn's events,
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

A ``ReplyPart`` (the turn goes on with a message steered into it, or with more
tool calls after an answer) becomes a narration item while the turn runs, so
what comes next is drawn after it; the stored reply has that text, so the
activity kept does not, unless the turn stored no reply.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

from claude_assistant.speech import MarkerFilter
from claude_assistant.steps import KEEP, Steps, narration_item
from claude_assistant.turn_events import Compaction, Narration, ReplyPart, TextDelta, Thinking, TurnEvent

INTERVAL_S = 0.25
WRITTEN_KEEP = 4000


def summary(items: list[dict]) -> str:
    """A few words for a finished turn's activity: "Read, Edit and 2 more" style."""
    tools = [i["label"] for i in items if i["kind"] == "tool"]
    if not tools:
        return "Thought it through" if items else "Nothing"
    names = list(dict.fromkeys(tools))
    shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    return f"{len(tools)} step{'s' if len(tools) != 1 else ''}: {shown}"


class LiveTurn(Steps):
    """One running turn of a conversation, as v2's sockets see it (see the module docstring)."""

    def __init__(self, hub: Any, conversation_id: str, workspace: Path | None = None) -> None:
        super().__init__(workspace)
        self.hub, self.conversation_id = hub, conversation_id
        self.turn_id: str | None = None
        self._pending: list[dict] = []
        self._parts: set[str] = set()  # the items that are pieces of the reply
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
        phase = (self.waiting_on or {}).get("phase")
        if isinstance(event, Thinking):
            if self.waiting_on is None:
                self.status({"status": "Thinking…", "phase": "thinking"})
            return
        if phase == "thinking" or (phase == "compaction" and isinstance(event, TextDelta)):
            self.status(None)
        if isinstance(event, TextDelta):
            self.text(event.text)
        elif isinstance(event, Compaction):
            if event.status in ("queued", "in_progress"):
                label = "Compaction queued" if event.status == "queued" else "Compacting context…"
                self.status({"status": label, "phase": "compaction"})
            elif event.status in ("completed", "failed", "cancelled"):
                self.status(None)
                label = "Context compacted" if event.status == "completed" else f"Compaction {event.status}"
                self._add({**narration_item(len(self.items) + 1, label), "compaction": event.status})
                self.flush()
        elif isinstance(event, ReplyPart):
            before = len(self.items)
            super().show(Narration(MarkerFilter().feed(event.text)))
            self._parts.update(i["id"] for i in self.items[before:])
            self.flush()  # before the feed says the message was taken in
        else:
            super().show(event)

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
        super()._add(item)
        self._pending.append(item)
        self._flush_soon()

    def _done(self) -> None:
        self._flush_soon()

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
        label = next((item["text"] for item in reversed(self.items) if item.get("compaction")), None)
        if label and not any(item["kind"] == "tool" for item in self.items):
            return label
        return f"{label} · {summary(self.items)}" if label else summary(self.items)

    def close(self, *, replied: bool = True) -> str | None:
        """The turn is over: send what is pending; returns the activity to keep (JSON), None when nothing ran. A turn
        that stores no reply (not *replied*) keeps the pieces of it among its items."""
        if self._flusher is not None:
            self._flusher.cancel()
        self.flush()
        if self.waiting_on is not None:
            self.status(None)
        if replied:
            self.items = [i for i in self.items if i["id"] not in self._parts]
        if not self.items:
            return None
        return json.dumps({"items": self.items, "summary": self.summary})
