"""Protocol v2's live feed: the ``/events`` WebSocket (spec section 5, "Live").

Each socket reads the change feed from the database with its own cursor
(plan step 4, decision 26): ``hello``, the replay of everything after
``?after=`` (none without it), ``caught_up``, then items as they are
committed. It is woken after every commit in this process (the store's
commit listener) and polls every ``POLL_S`` for writers in other
processes (the admin command). Replay therefore survives a restart of
Claub, and a slow socket only falls behind on the feed, which it reads at
its own pace: nothing durable is ever dropped.

Ephemeral frames (activity, reply deltas, calls, ``usage``, ``presence_ack``) have no
``seq`` and are never replayed. Each socket holds at most
``EPHEMERAL_LIMIT`` of them; a socket that falls that far behind is closed
with 1013 and reconnects with its cursor.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from claude_assistant.app_wire import PROTOCOL
from claude_assistant.store import ResyncRequired
from claude_assistant.store.feed import MAX_LIMIT

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)

POLL_S = 2.0
EPHEMERAL_LIMIT = 1000
CLOSE_BEHIND = 1013  # "try again later": reconnect with the cursor
MAX_DEVICE_ID = 128


class _Listener:
    """One socket's wake-up and its queue of ephemeral frames."""

    def __init__(self) -> None:
        self.wake = asyncio.Event()
        self.frames: collections.deque[dict] = collections.deque()
        self.overflow = False
        self.closing = False  # the server is restarting: close with 1012

    def push(self, frame: dict) -> None:
        if len(self.frames) >= EPHEMERAL_LIMIT:
            self.overflow = True
        else:
            self.frames.append(frame)
        self.wake.set()


class EventsHub:
    """The open ``/events`` sockets: woken by commits (from any thread), fed ephemeral frames."""

    def __init__(self) -> None:
        self._listeners: set[_Listener] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def add(self) -> _Listener:
        self._loop = asyncio.get_running_loop()
        listener = _Listener()
        self._listeners.add(listener)
        return listener

    def remove(self, listener: _Listener) -> None:
        self._listeners.discard(listener)

    def __len__(self) -> int:
        return len(self._listeners)

    def committed(self) -> None:
        """The store's commit listener: wake every socket, from whichever thread wrote."""
        loop = self._loop
        if loop is None or loop.is_closed() or not self._listeners:
            return
        try:
            loop.call_soon_threadsafe(self._wake_all)
        except RuntimeError:  # the loop is closing
            pass

    def _wake_all(self) -> None:
        for listener in list(self._listeners):
            listener.wake.set()

    def close_all(self) -> None:
        """Close every socket (1012, "service restart"); they reconnect with their cursors."""
        for listener in list(self._listeners):
            listener.closing = True
            listener.wake.set()

    def ephemeral(self, frame: dict) -> None:
        """Send *frame* (no ``seq``) to every socket now; one too far behind is dropped."""
        for listener in list(self._listeners):
            listener.push(frame)


class EventsSocket:
    """One ``/events`` socket, after its upgrade was authorised."""

    def __init__(self, v2: AppV2, websocket: WebSocket, after: int | None, *, embed: str | None = None) -> None:
        """*embed*: the socket of an embedding app's own login, sent only what is about its conversations."""
        self.v2, self.ws, self.after, self.embed = v2, websocket, after, embed
        self.feed = v2.store.feed
        # The presence that came over this socket, by device (a key of this connection's own, so another tab of
        # the same browser keeps its own): forgotten when the socket closes.
        self._present: dict[str, str] = {}

    async def _send(self, frame: dict) -> None:
        """Send a feed item or a live frame, if this socket's login may see it."""
        if self.embed is None or self.v2.embed_access.frame(self.embed, frame):
            await self.ws.send_json(frame)

    async def run(self) -> None:
        hub = self.v2.events
        listener = hub.add()
        try:
            resync = False
            if self.after is not None:
                try:
                    self.feed.check(self.after)
                except ResyncRequired:
                    resync = True
            newest = self.feed.newest()
            await self.ws.send_json({"type": "hello", "seq": newest, "now": time.time(), "protocol": dict(PROTOCOL),
                                     "resync": resync,
                                     "push": self.v2.wire.push_json()})
            if resync:
                await self.ws.close()
                return
            cursor = await self._send_after(self.after) if self.after is not None else newest
            await self.ws.send_json({"type": "caught_up", "seq": cursor})
            if (usage := self.v2.usage.latest) is not None:
                await self._send(usage.to_json())
            for live in list(self.v2.live_turns.values()):  # each running turn's last items, replacing any held
                frame = live.reset_frame()
                if frame is not None:
                    await self._send(frame)
                if live.waiting_on is not None and (status := live.status_frame()) is not None:
                    await self._send(status)  # what a local model's turn waits on (2.42)
            receiver = asyncio.create_task(self._receive(listener))
            try:
                await self._live(listener, cursor, receiver)
            finally:
                receiver.cancel()
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            hub.remove(listener)
            for key in self._present.values():
                self.v2.connector.notifications.presence.clear(key)

    async def _send_after(self, cursor: int) -> int:
        """Send every item after *cursor*, page by page; returns the new cursor."""
        while True:
            try:
                page = self.feed.items(cursor, MAX_LIMIT)
            except ResyncRequired:
                # The floor rose past the cursor while connected (a sweep): the client must bootstrap.
                await self.ws.close(code=4410)
                raise WebSocketDisconnect(4410) from None
            for item in self.v2.wire.feed_items(page.rows):
                await self._send(item)
            cursor = page.seq
            if not page.more:
                return cursor

    async def _live(self, listener: _Listener, cursor: int, receiver: asyncio.Task) -> None:
        while not receiver.done():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(listener.wake.wait(), POLL_S)
            listener.wake.clear()
            if listener.closing:
                await self.ws.close(code=1012)
                return
            if listener.overflow:
                log.warning("A v2 events socket fell %d frames behind; closing it so it reconnects", EPHEMERAL_LIMIT)
                await self.ws.close(code=CLOSE_BEHIND)
                return
            # Ephemeral frames first: they were made before the commits that woke this pass (a turn's last
            # activity and its deltas come before its stored reply).
            while listener.frames:
                await self._send(listener.frames.popleft())
            if self.feed.newest() > cursor:
                cursor = await self._send_after(cursor)

    async def _receive(self, listener: _Listener) -> None:
        """Client frames until the socket closes: ``presence`` says what the device shows (who is pushed:
        ``notifications``) and is acknowledged."""
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                listener.wake.set()
                return
            try:
                frame: Any = json.loads(message.get("text") or "")
            except ValueError:
                continue
            # A limited login says nothing about the user's devices (a presence decides who is pushed).
            if self.embed is None and isinstance(frame, dict) and frame.get("type") == "presence":
                self._presence(frame)
                listener.push({"type": "presence_ack"})

    def _presence(self, frame: dict) -> None:
        device_id, conversation_id = frame.get("device_id"), frame.get("conversation_id")
        if not isinstance(device_id, str) or not device_id or len(device_id) > MAX_DEVICE_ID:
            return
        if conversation_id is not None and not isinstance(conversation_id, str):
            return
        now = time.time()
        key = self._present.setdefault(device_id, f"{id(self):x}:{device_id}")
        self.v2.connector.notifications.presence.update(
            key, conversation_id, device_id=device_id, visible=frame.get("visible") is True,
            active=frame.get("active") is True, at=now)
        self.v2.devices.seen(device_id, now)
