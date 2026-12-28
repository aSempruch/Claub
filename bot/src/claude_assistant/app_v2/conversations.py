"""Protocol v2's conversation routes: list, get, patch, move, promote, trash/restore, clear, compact, read/unread,
interrupt and a conversation's subagents."""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, flag, int_param, read_body, want
from claude_assistant.app_wire import parse_message_id
from claude_assistant.store.topics import BadSetting, Topic, check_setting
from claude_assistant.subagents import card_json

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

CONVERSATIONS_LIMIT, CONVERSATIONS_MAX = 50, 200


def _cursor(raw: str) -> tuple[float, str]:
    try:
        at, cid = json.loads(base64.urlsafe_b64decode(raw.encode()))
        return float(at), str(cid)
    except (ValueError, TypeError, binascii.Error):
        raise Refusal(400, "bad_request", "That cursor is not one this server gave.") from None


def _encode_cursor(at: float, cid: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([at, cid]).encode()).decode()


class ConversationRoutes:
    """``/conversations/*`` lifecycle, state, reading and interrupt handlers."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    async def list(self, request: Request) -> Response:
        scope = request.query_params.get("scope", "live")
        if scope not in ("live", "all", "trash"):
            raise Refusal(400, "bad_request", "scope is live, all or trash.")
        limit = int_param(request, "limit", CONVERSATIONS_LIMIT, 1, CONVERSATIONS_MAX)
        topic_ids = None
        if "topic" in request.query_params:
            topic = self.v2.topic_or_404(request.query_params["topic"])
            topic_ids = self.store.topics.subtree(topic.id) if flag(request, "subtree") else [topic.id]
        before = _cursor(request.query_params["cursor"]) if request.query_params.get("cursor") else None
        rows, more = self.store.conversations.for_topic(
            topic_ids, scope=scope, q=request.query_params.get("q") or None, before=before, limit=limit)
        last = rows[-1][0] if rows else None
        return JSONResponse({
            "conversations": self.wire.conversations_json(rows),
            "next": _encode_cursor(last.last_activity_at, last.id) if more and last is not None else None,
        })

    async def get(self, request: Request) -> Response:
        return JSONResponse(self.v2.conversation_json(request.path_params["id"]))

    # --- Conversations: patch, move, promote, close, reopen, clear (task 16) ---

    async def patch(self, request: Request) -> Response:
        """``PATCH /conversations/{id}``: its title (no longer provisional), its own model, effort, voice model and voice
        effort (2.38) (null: the topic's; for the voice effort, medium), its pinned links (the whole list: the app unpins or reorders them), and whether it is
        ephemeral (2.32: false keeps it)."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        body = await read_body(request)
        title = want(body, "title", str, optional=True)
        with self.store.transaction():
            if title is not None:
                if not title.strip():
                    raise Refusal(400, "bad_request", "A conversation needs a title.")
                self.store.conversations.set_title(conversation.id, title.strip())
            runtime = self.core.runtime
            for key, setting, setter in (
                ("model_override", "model", runtime.models.set_conversation_model),
                ("voice_model_override", "model", runtime.models.set_conversation_voice_model),
                ("effort_override", "effort", runtime.models.set_conversation_effort),
                ("voice_effort_override", "effort", runtime.models.set_conversation_voice_effort),
            ):
                if key not in body:
                    continue
                val = want(body, key, str, nullable=True)
                if val is not None:
                    try:
                        check_setting(setting, val)
                    except BadSetting as exc:
                        raise Refusal(400, "bad_request", str(exc)) from None
                setter(conversation.id, val)
            kept = False
            if "ephemeral" in body:
                ephemeral = want(body, "ephemeral", bool)
                self.store.conversations.set_ephemeral(conversation.id, ephemeral)
                kept = conversation.ephemeral and not ephemeral
            if "pinned_links" in body:
                links = want(body, "pinned_links", list)
                try:
                    self.store.conversations.set_pinned_links(conversation.id, links)
                except ValueError as exc:
                    raise Refusal(400, "bad_request", str(exc)) from None
        if kept:
            self.connector.retitle_kept(self.v2.agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))

    def _target_topic(self, topic_id: Any) -> Topic:
        topic = self.v2.topic_or_404(topic_id)
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        self.v2.workspace_of(topic.id)
        return topic

    async def _moved_into(self, conversation, topic: Topic) -> bool:
        """Move it; whether its process restarts at the next turn (agent, grants or profile differ). Across top-
        level topics it starts a fresh session (decision 14): its messages stay, its agent's context does not."""
        before = self.v2.restart_inputs(conversation)
        across = self.v2.agent(conversation.topic_id) != self.v2.agent(topic.id)
        self.store.conversations.move(conversation.id, topic.id)
        if across:
            await self.core.runtime.clear_conversation(self.v2.agent(conversation.topic_id), conversation.id)
        return across or self.v2.restart_inputs(self.store.conversations.get(conversation.id)) != before

    async def move(self, request: Request) -> Response:
        """``POST /conversations/{id}/move``: to another open topic; answers whether its process restarts."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        topic = self._target_topic(want(await read_body(request), "topic_id", str))
        restart = await self._moved_into(conversation, topic)
        return JSONResponse({"conversation": self.v2.conversation_json(conversation.id), "restart": restart})

    async def promote(self, request: Request) -> Response:
        """``POST /conversations/{id}/promote``: a new child topic (of its topic, or of ``parent_id``) and the
        conversation moved into it, in one transaction."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        body = await read_body(request)
        title = want(body, "title", str).strip()
        if not title:
            raise Refusal(400, "bad_request", "A topic needs a title.")
        parent = self.v2.topic_or_404(want(body, "parent_id", str, optional=True) or conversation.topic_id)
        if parent.state != "open":
            raise Refusal(409, "parent_closed", f"{parent.title} is closed.")
        actor = request.state.actor.name
        across = False
        with self.store.transaction():
            topic = (self.store.topics.create_top_level(title, actor=actor) if parent.parent_id is None
                     else self.store.topics.create_child(parent.id, title, actor=actor))
            across = self.v2.agent(conversation.topic_id) != self.v2.agent(topic.id)
            self.store.conversations.move(conversation.id, topic.id)
        if across:
            await self.core.runtime.clear_conversation(self.v2.agent(conversation.topic_id), conversation.id)
        self.v2.make_folder(topic.id)
        tree = self.wire.tree()
        return JSONResponse({"topic": self.wire.topic_json(tree.topics[topic.id], tree),
                             "conversation": self.v2.conversation_json(conversation.id)}, status_code=201)

    async def trash(self, request: Request) -> Response:
        """``POST /conversations/{id}/trash``: its running turn is interrupted first; it leaves the lists for the trash."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        await self.connector.interrupt(conversation.id)
        await self.core.subagents.stop_all_of(conversation.id)
        self.store.conversations.trash(conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))

    async def restore(self, request: Request) -> Response:
        """``POST /conversations/{id}/restore``: out of the trash, back in the lists."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        topic = self.store.topics.get(conversation.topic_id)
        if topic is None or topic.state != "open":
            raise Refusal(409, "topic_closed", "Its topic is closed; reopen the topic first.")
        if conversation.trashed:
            self.store.conversations.restore(conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))

    async def clear(self, request: Request) -> Response:
        """``POST /conversations/{id}/clear``: the next turn starts a fresh session; the messages stay."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        await self.core.runtime.clear_conversation(self.v2.agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))

    async def compact(self, request: Request) -> Response:
        """``POST /conversations/{id}/compact`` (2.26): compact its context after any running turn
        (``AppConnector.compact``); 202 with the conversation, the outcome comes as a notice."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        self.v2.take_message(conversation)
        self.connector.compact(self.v2.agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id), status_code=202)

    async def interrupt(self, request: Request) -> Response:
        """``POST /conversations/{id}/interrupt``: stop its running turn and drop its queued ones; no notice."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        return JSONResponse({"interrupted": await self.connector.interrupt(conversation.id)})

    async def send_now(self, request: Request) -> Response:
        """``POST /conversations/{id}/send-now`` (2.37): interrupt its running turn so the messages waiting for it
        (``waiting``) are answered at once; nothing queued is dropped."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        return JSONResponse({"interrupted": await self.connector.send_now(conversation.id)})

    # --- Background tasks (2.12) ---

    async def background(self, request: Request) -> Response:
        """``GET /conversations/{id}/background/{task}`` (2.51): what a running background task has done so far. ``404``
        ``not_found`` once it ended."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        view = await self.core.runtime.task_view(conversation.id, request.path_params["task"])
        if view is None:
            raise Refusal(404, "not_found", "That task is not running (any more).")
        return JSONResponse({"status": None, "items": [], "running": [], "output": None, "lines": [], **view})

    # --- Subagents (2.35) ---

    async def subagents(self, request: Request) -> Response:
        """``GET /conversations/{id}/subagents``: its subagents' cards, oldest first."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        return JSONResponse({"subagents": [card_json(c) for c in self.core.subagents.list(conversation.id)]})

    async def subagent(self, request: Request) -> Response:
        """``GET /conversations/{id}/subagents/{subagent}``: one subagent's card and its transcript, read-only: what
        it was told and what it wrote (``said``), oldest first. ``404`` ``not_found`` once it expired."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        sid = request.path_params["subagent"]
        card = self.core.subagents.card(conversation.id, sid)
        sub = self.store.conversations.get(sid)
        if card is None or sub is None or sub.parent_id != conversation.id:
            raise Refusal(404, "not_found", "That subagent is not there (any more).")
        messages = [self.wire.message_json(replace(m, shown=m.said)) for m in self.store.messages.said_in(sid)
                    if m.role in ("user", "agent")]
        return JSONResponse({"subagent": card_json(card), "messages": messages})

    # --- Reading (spec section 6) ---

    async def read(self, request: Request) -> Response:
        """``POST /conversations/{id}/read {"through": "m_…"}``: the mark moves forward (never back)."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        through = parse_message_id(want(await read_body(request), "through", str))
        try:
            if through is None:
                raise KeyError
            moved = self.store.conversations.read(conversation.id, through)
        except KeyError:
            raise Refusal(400, "bad_request", "through names no message of this conversation.") from None
        if moved:
            self.connector._was_read(conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))

    async def unread(self, request: Request) -> Response:
        """``POST /conversations/{id}/unread``: shown as unread again, from its newest agent message."""
        conversation = self.v2.conversation_or_404(request.path_params["id"])
        self.store.conversations.unread(conversation.id)
        return JSONResponse(self.v2.conversation_json(conversation.id))
