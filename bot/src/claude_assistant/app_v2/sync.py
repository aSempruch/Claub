"""Protocol v2's sync and change-feed routes: ``GET /sync``, ``GET /changes`` and ``WS /events``."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocket

from claude_assistant.app_events import EventsSocket
from claude_assistant.app_v2.request import Refusal, int_param
from claude_assistant.features import Schedules
from claude_assistant.store import ResyncRequired
from claude_assistant.store.feed import DEFAULT_LIMIT, MAX_LIMIT

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2


def brief_topic(topic: dict) -> dict:
    """A topic without its connections and inherited settings, but for the color its face is drawn in."""
    color = {k: v for k, v in topic["resolved"].items() if k == "color"}
    return {**{k: v for k, v in topic.items() if k != "tools"}, "resolved": color, "grantable": []}


class SyncRoutes:
    """Bootstrap snapshot, change-feed polling and the live ``/events`` WebSocket."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    async def sync(self, request: Request) -> Response:
        """``GET /sync``; ``?brief=1`` (2.50) leaves out what a list of topics doesn't need, for the watch over Bluetooth."""
        # The cursor first: anything changing while the rest is read is after it, so it comes again in the feed.
        seq = self.store.feed.newest()
        tree = self.wire.tree()
        live = self.store.conversations.live()
        ids = {c.id for c, _, _ in live}
        pinned = [c for c in self.store.conversations.pinned() if c.id not in ids]
        derived = self.store.conversations.derived(pinned)
        rows = list(live) + [(c, *derived[c.id]) for c in pinned if c.id in derived]
        rows.sort(key=lambda r: (r[0].last_activity_at or 0.0, r[0].id), reverse=True)
        reminders = self.connector.reach.open_or_snoozed() if self.connector.reach is not None else []
        shown = self.store.conversations.shown_many(r.conversation_id for r in reminders)
        reminders = [r for r in reminders if r.conversation_id in shown]
        schedules = self.store.schedules.list(states=("active", "paused")) if self.core.feature(Schedules) is not None else []
        topics, conversations = self.wire.topics_json(tree), self.wire.conversations_json(rows, tree)
        if request.query_params.get("brief") == "1":
            topics, conversations, reminders, schedules = [brief_topic(t) for t in topics], [{**c, "last_message": None} for c in conversations], [], []
        return JSONResponse({
            "seq": seq, "now": time.time(), "topics": topics, "conversations": conversations,
            "reminders": [self.wire.reminder_json(r) for r in reminders],
            "schedules": self.wire.schedules_json(schedules),
            "pins": self.wire.pins_json(), "settings": self.wire.settings_json(), "call": self.v2.voice.call_json(),
            "server": self.wire.server_json(),
        })

    # --- The feed (spec section 5) ---

    async def changes(self, request: Request) -> Response:
        """``GET /changes?after=&limit=``: items after the cursor, in increasing seq; 410 when it cannot be served."""
        after = int_param(request, "after", 0)
        limit = int_param(request, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
        try:
            page = self.store.feed.items(after, limit)
        except ResyncRequired:
            raise Refusal(410, "resync_required", "This cursor cannot be served; bootstrap with GET /sync.") from None
        return JSONResponse({"items": self.wire.feed_items(page.rows), "seq": page.seq, "more": page.more})

    async def events_socket(self, websocket: WebSocket) -> None:
        """``GET /events?after=``: authorised on the upgrade (a refusal is the HTTP error), then ``EventsSocket``.

        In token mode (the conformance server) a page may send the bearer as ``?access_token=``, since a
        browser's WebSocket cannot set headers; in production the login's cookie makes the proxy in front add its header.
        """
        actor = await self.v2.authorized_socket(websocket, embeds=True)
        if actor is None:
            return
        try:
            raw = websocket.query_params.get("after")
            try:
                after = int(raw) if raw not in (None, "") else None
            except ValueError:
                raise Refusal(400, "bad_request", "after must be a whole number.") from None
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return
        await websocket.accept()
        await EventsSocket(self.v2, websocket, after, embed=actor.embed).run()
