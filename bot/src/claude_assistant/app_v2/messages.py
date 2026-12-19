"""Protocol v2's message, attachment, upload, send-once and routing routes."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, int_param, read_body, source, want
from claude_assistant.app_wire import API, BadRequest, parse_message_id, turn_wire_id
from claude_assistant.message_router import (
    ROUTE_TIMEOUT_S, ClaudeRouter, ConversationCandidate, NoRouter, TopicCandidate,
)
from claude_assistant.store.topics import BadSetting, Topic, check_setting

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)

MESSAGES_LIMIT, MESSAGES_MAX = 50, 200
# How long a send waits for another send of its client_id under way here, and how often it rechecks the store.
SETTLE_S = 10.0
SETTLE_RECHECK_S = 0.5


class StaleRoute(Exception):
    """A routing decision's topic or conversation changed so that the message cannot go there now."""


class MessageRoutes:
    """Message paging, attachments/uploads, send-once delivery (``POST /conversations``,
    ``POST /conversations/{id}/messages``, ``POST /route``) and message routing."""

    def __init__(self, v2: AppV2, *, router: Any = None) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire
        # Where a message sent without a topic goes (POST /route).
        if router is None:
            router = (ClaudeRouter(self.core.small_model, generated=self.core.runtime.builder.generated,
                                   providers=self.core.config.providers)
                      if self.core.config.router_enabled else NoRouter())
        self.router = router
        # The client_ids of sends under way here (stored, their turn not yet admitted): how many, none kept at 0.
        self._sending: collections.Counter[str] = collections.Counter()
        # Set when a send of the client_id ends (``_send_under_way``), for ``_settled`` waiting on it.
        self._send_ended: dict[str, asyncio.Event] = {}

    async def list(self, request: Request) -> Response:
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        limit = int_param(request, "limit", MESSAGES_LIMIT, 1, MESSAGES_MAX)
        anchors = {}
        for name in ("before", "after", "around"):
            raw = request.query_params.get(name)
            if raw is None:
                continue
            anchors[name] = parse_message_id(raw)
            if anchors[name] is None:
                raise Refusal(404, "not_found", f"There is no message {raw} here.")
        if len(anchors) > 1:
            raise Refusal(400, "bad_request", "Give at most one of before, after and around.")
        try:
            messages, has_before, has_after = self.store.messages.page(conversation.id, limit=limit, **anchors)
        except KeyError:
            raise Refusal(404, "not_found", "That message is not in this conversation.") from None
        return JSONResponse({"messages": [self.wire.message_json(m) for m in messages],
                             "has_before": has_before, "has_after": has_after})

    async def attachment(self, request: Request) -> Response:
        entry = self.connector.files.get(request.path_params["id"])
        if entry is None or not entry[1].is_file():
            raise Refusal(404, "not_found", "There is no such attachment.")
        attachment, path = entry
        return FileResponse(path, media_type=attachment.mime, filename=attachment.name,
                            headers={"X-Content-Type-Options": "nosniff"})

    async def upload(self, request: Request) -> Response:
        """``POST /uploads``: one ``file`` part, ``Content-Length``, 20 MiB."""
        return await self.connector._upload(request)

    # --- Sending once (spec section 8) ---

    def _parts(self, body: dict) -> tuple[str, str, list, list[str]]:
        client_id = want(body, "client_id", str)
        if not client_id.strip():
            raise Refusal(400, "bad_request", "client_id is empty.")
        text = want(body, "text", str)
        ids = want(body, "attachments", list, optional=True) or []
        if not all(isinstance(i, str) for i in ids):
            raise Refusal(400, "bad_request", "attachments must be a list of upload ids.")
        return client_id, text.strip(), ids, list(ids)

    @staticmethod
    def _same(message, conversation_id: str | None, text: str, ids: list[str]) -> bool:
        return ((conversation_id is None or message.conversation_id == conversation_id)
                and (message.shown or "") == text and [a.id for a in message.attachments] == ids)

    def _begin_send(self, client_id: str) -> None:
        self._sending[client_id] += 1

    def _end_send(self, client_id: str) -> None:
        """A send of *client_id* is over: the count drops (and goes at 0), and whoever ``_settled`` waits wakes."""
        self._sending[client_id] -= 1
        if self._sending[client_id] <= 0:
            del self._sending[client_id]
        ended = self._send_ended.pop(client_id, None)
        if ended is not None:
            ended.set()

    @contextlib.contextmanager
    def _send_under_way(self, client_id: str):
        """Count a send of *client_id* as under way for the block."""
        self._begin_send(client_id)
        try:
            yield
        finally:
            self._end_send(client_id)

    async def _settled(self, client_id: str):
        """The message a client sent with *client_id* once its send has a disposition.

        A first send of the same id under way here is waited for, so two
        sends of one id never both store (or make a conversation): the end
        of each send of it wakes the wait (``_end_send``; rechecked every
        ``SETTLE_RECHECK_S`` all the same, for ``SETTLE_S`` at most). A
        message with no disposition and no send under way in this process
        was stored by a send that never finished (a crash or restart in
        between): its turn never ran, so it is started now.
        """
        deadline = time.monotonic() + SETTLE_S
        while True:
            message = self.store.messages.by_client_id(client_id)
            under_way = self._sending[client_id] > 0  # (a Counter: reading a missing key adds none)
            if not (message is None and under_way):
                if message is None or message.disposition is not None:
                    return message
                if not under_way:
                    return await self._readmit(message)
            left = deadline - time.monotonic()
            if left <= 0:
                return message
            ended = self._send_ended.setdefault(client_id, asyncio.Event())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ended.wait(), min(left, SETTLE_RECHECK_S))

    async def _readmit(self, message):
        """Start the turn of a stored user message whose send never finished, and record what that did."""
        conversation = self.store.conversations.shown(message.conversation_id)
        agent = self.v2.agent(conversation.topic_id) if conversation is not None else None
        if conversation is None or agent not in self.core.runtime.labels():
            return message
        kind = "quick" if conversation.origin == "quick" else "chat"
        self._begin_send(message.client_id)
        try:
            queued, steered, turn_id = await self.connector._start_turn(
                agent, conversation.id, message.said or message.shown or "", kind=kind,
                clear_count=self.core.runtime.clear_count(conversation.id), source=message.source)
            log.info("Started the turn of %s, stored by a send that never finished", message.client_id)
            from claude_assistant.app_connector import Accepted  # noqa: PLC0415 (it imports this package)

            return await self._admit(Accepted(message, queued, steered, turn_id))
        finally:
            self._end_send(message.client_id)

    def _opened(self, message) -> bool:
        """Whether *message* opened its conversation (it was sent with ``POST /conversations``)."""
        first = self.store.messages.first_shown(message.conversation_id)
        return first is not None and first.id == message.id and message.role == "user"

    def _send_answer(self, message) -> dict:
        return {"message": self.wire.message_json(message), "disposition": message.disposition or "started",
                "turn_id": turn_wire_id(message.turn_id)}

    async def _admit(self, accepted) -> Any:
        """Record what the send did on its message, and return the message."""
        disposition = "steered" if accepted.steered else "queued" if accepted.queued else "started"
        turn_id = accepted.turn_id
        conversation_id = accepted.message.conversation_id
        if accepted.steered:
            turn_id = self.store.conversations.facts([conversation_id])[conversation_id].turn_id
        message = self.store.messages.admit(accepted.message.id, turn_id=turn_id, disposition=disposition,
                                            steered=accepted.steered)
        return message

    async def create_conversation(self, request: Request) -> Response:
        """``POST /conversations``: 201 with the conversation, its first message and what the send did.

        ``client_id`` names both the conversation and its first message: a
        retry with the same body is 200 with the first conversation.
        """
        body = await read_body(request)
        topic_id = want(body, "topic_id", str)
        client_id, text, ids, _ = self._parts(body)
        mode = want(body, "mode", str, optional=True) or "chat"
        title = want(body, "title", str, optional=True)
        if mode not in ("chat", "quick"):
            raise Refusal(400, "bad_request", "mode is chat or quick.")
        prior = await self._settled(client_id)
        if prior is not None:
            return self._created_again(prior, topic_id, text, ids)
        topic = self.v2.topic_or_404(topic_id)
        start_dir = self._start_dir(body, topic.id)  # a new conversation's: a replay answers with what was made
        model = self._model_override(body)
        effort = self._effort_override(body)
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations; send without a topic to POST /route.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        agent = self.v2.workspace_of(topic.id)
        uploads = self.connector._claimable(ids)
        if not text and not uploads:
            raise Refusal(400, "bad_request", "A message needs text or attachments.")
        kind = "quick" if mode == "quick" else "chat"
        made = self.connector._new_conversation(
            agent, kind, text or " ".join(att.name for att, _ in uploads), topic_id=topic.id,
            title=title.strip() if title and title.strip() else None, start_dir=start_dir,
            model_override=model, effort_override=effort, adopt=True)
        self._begin_send(client_id)
        try:
            accepted = await self.connector._accept(
                agent, made, text, uploads, kind=kind, spoken=mode == "quick", client_id=client_id,
                source=source(request))
        except sqlite3.IntegrityError:  # the same client_id, sent at the same moment: the first one stands
            self.store.conversations.delete_empty(made)
            prior = await self._settled(client_id)
            if prior is None:
                raise
            return self._created_again(prior, topic_id, text, ids)
        except BadRequest:
            self.store.conversations.delete_empty(made)
            raise
        finally:
            self._end_send(client_id)
        message = await self._admit(accepted)
        return JSONResponse({"conversation": self.v2.conversation_json(message.conversation_id),
                             "message": self.wire.message_json(message), "disposition": message.disposition},
                            status_code=201)

    def _model_override(self, body: dict) -> str | None:
        """A new conversation's own model (2.21), checked as the ``model`` setting is; None: its topic's."""
        model = want(body, "model_override", str, optional=True)
        if model is not None:
            try:
                check_setting("model", model)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        return model

    def _effort_override(self, body: dict) -> str | None:
        """A new conversation's own effort level (2.23), checked as the ``effort`` setting is; None: its topic's."""
        effort = want(body, "effort_override", str, optional=True)
        if effort is not None:
            try:
                check_setting("effort", effort)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        return effort

    def _start_dir(self, body: dict, topic_id: str) -> str | None:
        """A new conversation's own ``start_dir``: absolute, and a directory on this server now (on its machine, not
        checked here, when topic *topic_id* is remote)."""
        start_dir = want(body, "start_dir", str, optional=True)
        if start_dir is None:
            return None
        try:
            check_setting("start_dir", start_dir)
        except BadSetting as exc:
            raise Refusal(400, "bad_request", str(exc)) from None
        if not self.store.topics.machine_of(topic_id) and not Path(start_dir).is_dir():
            raise Refusal(400, "bad_request", f"start_dir: {start_dir} is not a directory on the server.")
        return start_dir

    def _created_again(self, prior, topic_id: str | None, text: str, ids: list[str]) -> Response:
        """A retried ``POST /conversations``: the same first message of a conversation in the same topic, or 409."""
        conversation = self.store.conversations.shown(prior.conversation_id)
        earliest = self.store.messages.first_shown(prior.conversation_id) if conversation else None
        if (conversation is None or earliest is None or earliest.id != prior.id or not self._same(prior, None, text, ids)
                or conversation.topic_id != topic_id or self._routed_record(prior.client_id) is not None):
            raise Refusal(409, "client_id_reused", "That client_id was used for another message.")
        return JSONResponse({"conversation": self.v2.conversation_json(conversation.id),
                             "message": self.wire.message_json(prior), "disposition": prior.disposition or "started"})

    # --- Routing: a message sent without a topic (plan step 4, "Router instead of an Inbox") ---

    def _routed_record(self, client_id: str | None) -> dict | None:
        kept = self.store.idempotency.get(f"route:{client_id}") if client_id else None
        return kept[2] if kept else None

    def _default_topic(self) -> Topic:
        return self.store.topics.by_agent(self.core.default_agent)

    def candidates(self) -> tuple[list[TopicCandidate], list[ConversationCandidate]]:
        tree = self.wire.tree()
        descriptions = self.core.runtime.agent_descriptions()
        topics = []
        for topic in tree.topics.values():
            if topic.parent_id is None or topic.state != "open" or self.v2.agent(topic.id) not in self.core.runtime.labels():
                continue
            if self.store.topics.machine_of(topic.id):  # a machine's topics are chosen, never routed to
                continue
            path = " › ".join(segment["title"] for segment in tree.path(topic.id))
            topics.append(TopicCandidate(topic.id, path, descriptions.get(topic.agent, "") if topic.agent else ""))
        topics.sort(key=lambda t: (t.id != self._default_topic().id, t.path))
        allowed = {t.id for t in topics}
        conversations = [ConversationCandidate(c.id, c.topic_id, c.title or "", c.last_activity_at or c.updated_at)
                         for c, _, _ in self.store.conversations.live()
                         if c.closed_by is None and c.topic_id in allowed]
        return topics, conversations

    async def decide(self, text: str) -> tuple[Topic, Any, str]:
        """(topic, a live conversation of it to continue or None, why). Never raises: a failure, a timeout or
        no fit is a new conversation in the default topic."""
        default = self._default_topic()
        topics, conversations = self.candidates()
        try:
            decision = await asyncio.wait_for(self.router.decide(text, topics, conversations), ROUTE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 (a router that fails in any way routes nowhere)
            log.warning("Routing failed (%s: %s); the message goes to %s", type(exc).__name__, exc, default.title)
            return default, None, f"Routing did not answer; sent to {default.title}"
        topic = self.store.topics.get(decision.topic_id) if decision.topic_id else None
        if topic is None or topic.id not in {t.id for t in topics}:
            return default, None, (f"Nothing fitted; sent to {default.title}" if decision.topic_id is None
                                   else f"No such topic; sent to {default.title}")
        conversation = None
        if decision.conversation_id is not None:
            live = {c.id for c in conversations if c.topic_id == topic.id}
            conversation = self.store.conversations.shown(decision.conversation_id) if decision.conversation_id in live \
                else None
        return topic, conversation, decision.reason

    async def route(self, request: Request) -> Response:
        """``POST /route``: a message with no topic, sent where the router decides; a retry is the stored answer.

        The decision is kept (``idempotency``, ``route:<client_id>``) before the
        message is stored, so a retry never routes again, and a message is never
        held: whatever the router does, it ends in a conversation.
        """
        body = await read_body(request)
        client_id, text, ids, _ = self._parts(body)
        mode = want(body, "mode", str, optional=True) or "chat"
        if mode not in ("chat", "quick"):
            raise Refusal(400, "bad_request", "mode is chat or quick.")
        prior = await self._settled(client_id)
        record = self._routed_record(client_id)
        if prior is not None:
            if record is None or not self._same(prior, None, text, ids):
                raise Refusal(409, "client_id_reused", "That client_id was used for another message.")
            return self._routed_answer(prior, record, 200)
        uploads = self.connector._claimable(ids)
        if not text and not uploads:
            raise Refusal(400, "bad_request", "A message needs text or attachments.")
        key = f"route:{client_id}"
        self._begin_send(client_id)
        try:
            if record is None:
                topic, conversation, reason = await self.decide(text)
                record = {"topic_id": topic.id, "conversation_id": conversation.id if conversation else None,
                          "continued": conversation is not None, "reason": reason}
                self.store.idempotency.put(key, API + "/route", 201, record)
            try:
                accepted, record = await self._deliver_routed(key, record, text, uploads, mode, request)
            except StaleRoute:
                # What the router chose changed meanwhile (a topic closed, a conversation moved or closed).
                default = self._default_topic()
                record = {"topic_id": default.id, "conversation_id": None, "continued": False,
                          "reason": f"Where it was going changed meanwhile; sent to {default.title}"}
                self.store.idempotency.put(key, API + "/route", 201, record)
                try:
                    accepted, record = await self._deliver_routed(key, record, text, uploads, mode, request)
                except StaleRoute:
                    raise Refusal(503, "unavailable", "The default topic is closed; there is nowhere to send this.") \
                        from None
            except sqlite3.IntegrityError:  # the same client_id stored meanwhile (another process): that one stands
                prior = await self._settled(client_id)
                if prior is None:
                    raise
                return self._routed_answer(prior, self._routed_record(client_id) or record, 200)
        finally:
            self._end_send(client_id)
        message = await self._admit(accepted)
        if record["continued"]:
            self.connector._spawn(self.connector._mark_replied(message.conversation_id))
        return self._routed_answer(message, record, 201)

    def _route_target(self, record: dict) -> tuple[Topic, Any, str]:
        """(topic, conversation or None, agent) of a routing decision, checked against the store as it is now;
        ``StaleRoute`` when the topic is not an open topic with an agent, or the conversation is no longer shown,
        open and in that topic."""
        topic = self.store.topics.get(record["topic_id"])
        if topic is None or topic.parent_id is None or topic.state != "open":
            raise StaleRoute(record["topic_id"])
        agent = self.v2.agent(topic.id)
        if agent not in self.core.runtime.labels():
            raise StaleRoute(record["topic_id"])
        conversation = None
        if record["conversation_id"]:
            conversation = self.store.conversations.shown(record["conversation_id"])
            if conversation is None or conversation.closed_by is not None or conversation.topic_id != topic.id:
                raise StaleRoute(record["conversation_id"])
        return topic, conversation, agent

    async def _deliver_routed(self, key: str, record: dict, text: str, uploads: list, mode: str,
                              request: Request) -> tuple[Any, dict]:
        """Send a routed message where *record* says; the target is checked again in the transaction that
        stores the message (``StaleRoute`` otherwise, with nothing left behind)."""
        topic, conversation, agent = self._route_target(record)
        kind = "quick" if mode == "quick" else "chat"
        made = None if record["continued"] else record["conversation_id"]  # made for this message: empty, ours
        if conversation is None:
            # The conversation and the decision naming it are one transaction: a crash leaves neither half.
            with self.store.transaction():
                made = target = self.connector._new_conversation(
                    agent, kind, text or " ".join(att.name for att, _ in uploads), topic_id=topic.id, adopt=True)
                record = {**record, "conversation_id": made, "continued": False}
                self.store.idempotency.put(key, API + "/route", 201, record)
        else:
            target = conversation.id
            kind = "quick" if conversation.origin == "quick" else "chat"

        def guard() -> None:
            checked_topic, _, checked_agent = self._route_target(record)
            if checked_agent != agent or checked_topic.id != topic.id:
                raise StaleRoute(topic.id)

        try:
            accepted = await self.connector._accept(agent, target, text, uploads, kind=kind, spoken=mode == "quick",
                                                    client_id=key.removeprefix("route:"), source=source(request),
                                                    guard=guard)
        except (StaleRoute, sqlite3.IntegrityError):
            if made is not None:
                self.store.conversations.delete_empty(made)
            raise
        return accepted, record

    def _routed_answer(self, message, record: dict, status: int) -> JSONResponse:
        return JSONResponse({"conversation": self.v2.conversation_json(message.conversation_id),
                             "message": self.wire.message_json(message),
                             "disposition": message.disposition or "started", "routed": dict(record)},
                            status_code=status)

    async def send(self, request: Request) -> Response:
        """``POST /conversations/{id}/messages``: 201 with the message and what the send did; a retry is 200."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        answer, status = await self.send_into(conversation, await read_body(request), source(request))
        return JSONResponse(answer, status_code=status)

    async def send_into(self, conversation, body: dict, source: str, *, opens: bool = False) -> tuple[dict, int]:
        """Send *body* (``SendMessageRequest``) into *conversation*, written at *source*: (the answer, 201), or the
        first answer and 200 for a retry of its ``client_id``. A retry of the message that opened the conversation
        was sent with ``POST /conversations`` and is refused here, unless the route *opens* conversations itself
        (an embed's)."""
        client_id, text, ids, _ = self._parts(body)
        prior = await self._settled(client_id)
        if prior is not None:
            if (not self._same(prior, conversation.id, text, ids) or (self._opened(prior) and not opens)
                    or self._routed_record(prior.client_id) is not None):
                raise Refusal(409, "client_id_reused", "That client_id was used for another message.")
            return self._send_answer(prior), 200
        agent = self.v2.workspace_of(conversation.topic_id)
        uploads = self.connector._claimable(ids)
        if not text and not uploads:
            raise Refusal(400, "bad_request", "A message needs text or attachments.")
        self.v2.take_message(conversation)
        kind = "quick" if conversation.origin == "quick" else "chat"
        self._begin_send(client_id)
        try:
            accepted = await self.connector._accept(agent, conversation.id, text, uploads, kind=kind,
                                                    client_id=client_id, source=source)
        except sqlite3.IntegrityError:
            prior = await self._settled(client_id)
            if prior is None:
                raise
            if not self._same(prior, conversation.id, text, ids):
                raise Refusal(409, "client_id_reused", "That client_id was used for another message.") from None
            return self._send_answer(prior), 200
        finally:
            self._end_send(client_id)
        message = await self._admit(accepted)
        self.connector._spawn(self.connector._mark_replied(conversation.id))
        return self._send_answer(message), 201
