"""Protocol v2's topic routes: tree read, CRUD, settings, log, move, close/reopen, fold-up, prepare, avatar and TOPIC.md."""
from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from claude_assistant import topic_files
from claude_assistant.app_v2.request import Refusal, int_param, read_body, want
from claude_assistant.store.topics import BadSetting, Cycle, ParentClosed, Topic, TopicError, check_setting

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)

# The fold-up turn of a closed topic (decision 22).
FOLD_UP_PROMPT = (
    "The topic \"{title}\" was just closed (its folder: {folder}). Before it is put away, read what its "
    "conversations concluded (search memory for that topic) and its notes, and keep what is still worth knowing "
    "in the notes of this topic, {here}: briefly, and only what is not already there. Ask nothing; reply with "
    "one line saying what you kept.")


class TopicRoutes:
    """``/topics/*`` route handlers and the fold-up turn of a closed topic."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    async def list(self, request: Request) -> Response:
        return JSONResponse({"topics": self.wire.topics_json(self.wire.tree())})

    async def get(self, request: Request) -> Response:
        topic = self.v2.topic_or_404(request.path_params["id"])
        return JSONResponse(self.wire.topic_json(topic, self.wire.tree()))

    async def avatar(self, request: Request) -> Response:
        topic = self.v2.topic_or_404(request.path_params["id"])
        url = self.store.topics.resolve(topic.id).avatar
        path = self.v2.avatar_file(url) if url else None
        if path is None:
            raise Refusal(404, "not_found", "This topic has no picture here.")
        return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})

    # --- Topics: create, settings, log (task 14) ---

    def _checked_settings(self, settings: Any, *, allow_null: bool, inherits: str | None) -> dict:
        """*settings* checked for a topic in the tree of topic *inherits* (its parent for a new topic, else itself)."""
        if not isinstance(settings, dict):
            raise Refusal(400, "bad_request", "settings must be an object.")
        machine = self.store.topics.machine_of(inherits) if inherits is not None else None
        for key, value in settings.items():
            if value is None and not allow_null:
                raise Refusal(400, "bad_setting", f"{key} cannot be null here.", {"key": key})
            try:
                check_setting(key, value)
            except BadSetting as exc:
                raise Refusal(400, "bad_setting", str(exc), {"key": key}) from None
            # As POST /conversations checks its own: a topic starting nowhere would fail every turn. A machine
            # topic's directory is on its machine.
            if key == "start_dir" and value is not None and not machine and not Path(value).is_dir():
                raise Refusal(400, "bad_setting", f"start_dir: {value} is not a directory on the server.",
                              {"key": key})
        return settings

    def _set_settings(self, topic_id: str, settings: dict, actor: str) -> None:
        """Write *settings*, inside the caller's transaction."""
        for key, value in settings.items():
            self.store.topics.set_setting(topic_id, key, value, actor=actor)

    async def create(self, request: Request) -> Response:
        """``POST /topics``: a new topic, last among its siblings."""
        body = await read_body(request)
        parent = self.v2.topic_or_404(want(body, "parent_id", str))
        title = want(body, "title", str).strip()
        if not title:
            raise Refusal(400, "bad_request", "A topic needs a title.")
        settings = self._checked_settings(body.get("settings") or {}, allow_null=False, inherits=parent.id)
        if parent.state != "open":
            raise Refusal(409, "parent_closed", f"{parent.title} is closed.")
        actor = request.state.actor.name
        with self.store.transaction():
            topic = (self.store.topics.create_top_level(title, actor=actor) if parent.parent_id is None
                     else self.store.topics.create_child(parent.id, title, actor=actor))
            self._set_settings(topic.id, settings, actor)
        self.v2.make_folder(topic.id)
        tree = self.wire.tree()
        return JSONResponse(self.wire.topic_json(tree.topics[topic.id], tree), status_code=201)

    async def patch(self, request: Request) -> Response:
        """``PATCH /topics/{id}``: title, locked, settings (null clears the topic's own value), last write wins."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        body = await read_body(request)
        title = want(body, "title", str, optional=True)
        locked = want(body, "locked", bool, optional=True)
        settings = {}
        if "settings" in body:
            settings = self._checked_settings(body["settings"], allow_null=True, inherits=topic.id)
        actor = request.state.actor.name
        with self.store.transaction():
            if title is not None:
                if not title.strip():
                    raise Refusal(400, "bad_request", "A topic needs a title.")
                self.store.topics.rename(topic.id, title, actor=actor)
            if locked is not None:
                self.store.topics.set_locked(topic.id, locked, actor=actor)
            self._set_settings(topic.id, settings, actor)
        tree = self.wire.tree()
        return JSONResponse(self.wire.topic_json(tree.topics[topic.id], tree))

    async def topic_log(self, request: Request) -> Response:
        """``GET /topics/{id}/log?limit=``: its changes, newest first, with who made each."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        limit = int_param(request, "limit", 50, 1, 500)
        return JSONResponse({"entries": [{k: e[k] for k in ("at", "actor", "action", "key", "before", "after")}
                                         for e in self.store.topics.log(topic.id, limit=limit)]})

    # --- Topics: move, close, reopen, the fold-up turn (task 15) ---

    def _live_below(self, topic_id: str) -> list:
        below = set(self.store.topics.subtree(topic_id))
        return [c for c, _, _ in self.store.conversations.live() if c.topic_id in below]

    async def move(self, request: Request) -> Response:
        """``POST /topics/{id}/move``: a new parent and place; answers how many live conversations will restart
        and how many conversations below start a fresh session (moved across top-level topics, decision 14)."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        body = await read_body(request)
        parent = self.v2.topic_or_404(want(body, "parent_id", str))
        before_id = want(body, "before_id", str, nullable=True)
        live = self._live_below(topic.id)
        before = {c.id: self.v2.restart_inputs(c) for c in live}
        below = self.store.topics.subtree(topic.id)
        agents = {r["id"]: self.v2.agent(r["topic_id"]) for r in self.store.db.all(
            f"SELECT id, topic_id FROM conversations WHERE topic_id IN ({','.join('?' * len(below))})", below)}
        try:
            moved = self.store.topics.move(topic.id, parent.id, before_id, actor=request.state.actor.name)
        except Cycle as exc:
            raise Refusal(409, "cycle", str(exc)) from None
        except ParentClosed as exc:
            raise Refusal(409, "parent_closed", str(exc)) from None
        except TopicError as exc:
            raise Refusal(400, "bad_request", str(exc)) from None
        if moved.parent_id != topic.parent_id:
            self.v2.make_folder(moved.id)
        fresh = 0
        for conversation_id, agent in agents.items():
            now = self.v2.agent(self.store.conversations.get(conversation_id).topic_id)
            if now != agent:  # another top-level topic: as one conversation moved across, it starts over
                await self.core.runtime.clear_conversation(agent, conversation_id)
                fresh += 1
        restarts = sum(1 for c in live if self.v2.restart_inputs(self.store.conversations.get(c.id)) != before[c.id])
        tree = self.wire.tree()
        return JSONResponse({"topic": self.wire.topic_json(tree.topics[moved.id], tree), "restarts": restarts,
                             "fresh_sessions": fresh})

    async def close(self, request: Request) -> Response:
        """``POST /topics/{id}/close``: its running turns stop first, then it and everything below close in one
        transaction; then, in the background, a fold-up turn per closed topic that had conversations."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root cannot be closed.")
        below = set(self.store.topics.subtree(topic.id))
        for c, _ in self.store.conversations.linked_to("app", topic_ids=list(below), limit=10000):
            if self.core.runtime.is_running(c.id) or self.core.runtime.is_queued(c.id):
                await self.connector.interrupt(c.id)
        for cid in [r[0] for r in self.store.db.all(
                f"SELECT id FROM conversations WHERE topic_id IN ({','.join('?' * len(below))})", list(below))]:
            if self.core.runtime.is_running(cid) or self.core.runtime.is_queued(cid):
                await self.core.runtime.stop_conversation(cid)  # a Discord thread, a schedule's: stopped too
        try:
            closed = self.store.topics.close(topic.id, actor=request.state.actor.name)
        except TopicError as exc:
            raise Refusal(400, "bad_request", str(exc)) from None
        if closed:
            self.connector._spawn(self.fold_up(closed))
        return JSONResponse({"closed": closed})

    async def reopen(self, request: Request) -> Response:
        """``POST /topics/{id}/reopen``: undoes that close (what it closed opens, what it paused is re-armed)."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        parent = self.store.topics.get(topic.parent_id) if topic.parent_id else None
        if parent is not None and parent.state != "open":
            raise Refusal(409, "parent_closed", f"{parent.title} is closed; reopen it first.")
        if topic.state == "open":
            return JSONResponse({"reopened": []})
        try:
            reopened = self.store.topics.reopen(topic.id, actor=request.state.actor.name)
        except TopicError as exc:
            raise Refusal(409, "not_closed", str(exc)) from None
        return JSONResponse({"reopened": reopened})

    async def fold_up(self, closed: list[str]) -> None:
        """For each closed topic that had conversations, one last turn asks its agent to keep what is worth
        keeping in the notes of its nearest open ancestor (a hidden ``memory`` conversation there, at
        background priority; decision 22). A top-level topic, whose parent is the root, has none."""
        for topic_id in closed:
            topic = self.store.topics.get(topic_id)
            if topic is None or self.store.db.one(
                    "SELECT 1 FROM conversations c JOIN messages m ON m.conversation_id = c.id"
                    " WHERE c.topic_id=? AND c.hidden=0 LIMIT 1", (topic_id,)) is None:
                continue
            target = next((t for t in reversed(self.store.topics.chain(topic_id)[:-1])
                           if t.state == "open" and t.parent_id is not None), None)
            agent = self.v2.agent(target.id) if target is not None else None
            if target is None or agent not in self.core.runtime.labels():
                continue
            conversation = self.store.conversations.create(target.id, "memory", title=f"Fold up {topic.title}")
            try:
                folder = self.core.runtime.layout.folder_path(topic_id)
            except LookupError:
                folder = None
            prompt = FOLD_UP_PROMPT.format(title=topic.title, folder=folder or "(none)", here=target.title)
            try:
                await self.core.runtime.run_turn(agent, prompt, conv=conversation.id, kind="memory",
                                                 priority="background")
            except Exception:
                log.exception("The fold-up turn of %s failed", topic.title)

    async def prepare(self, request: Request) -> Response:
        """``POST /topics/{id}/prepare`` (2.33): start the agent of the topic's next new conversation now
        (``AgentRuntime.prepare``), so that conversation's first turn does not wait for it. Nothing is stored or
        shown; the next ``POST /conversations`` (or routed or asked message) that starts a conversation in the topic
        as it is set up adopts it, and it is stopped unused at ``expires_at``. ``prepared: false`` when it was not
        (the pool has no room to spare, enough are prepared already): the client sends as usual either way."""
        topic = self.v2.topic_or_404(request.path_params["id"])
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        expires_at = self.core.runtime.prepare(self.v2.workspace_of(topic.id), topic.id)
        return JSONResponse({"prepared": expires_at is not None, "expires_at": expires_at})

    # --- TOPIC.md ---

    def _instructions_topic(self, request: Request) -> Topic:
        topic = self.v2.topic_or_404(request.path_params["id"])
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root has no instructions of its own.")
        return topic

    @staticmethod
    def _markdown(text: str) -> Response:
        """The text with its ``ETag``; ``X-Claub-Over-Cap: <cap>`` when it is over the cap (it may then only
        shrink or stay as long)."""
        headers = {"ETag": topic_files.etag(text)}
        if topic_files.over_cap(text):
            headers["X-Claub-Over-Cap"] = str(topic_files.TOPIC_CAP)
        return Response(text, media_type="text/markdown; charset=utf-8", headers=headers)

    async def instructions(self, request: Request) -> Response:
        """``GET /topics/{id}/instructions``: its ``TOPIC.md``, with an ``ETag``."""
        topic = self._instructions_topic(request)
        return self._markdown(topic_files.read_instructions(self.core.runtime.layout, topic.id))

    async def put_instructions(self, request: Request) -> Response:
        """``PUT /topics/{id}/instructions``: replace it; ``If-Match`` the etag read (412 otherwise); 413 when it
        would go over 4 KB, or grow a file already over it."""
        topic = self._instructions_topic(request)
        layout = self.core.runtime.layout
        try:
            text = (await request.body()).decode("utf-8")
        except UnicodeDecodeError:
            raise Refusal(400, "bad_request", "The instructions must be UTF-8 text.") from None
        # The body is in: from the comparison to the write nothing awaits, so no edit can land in between.
        current = topic_files.read_instructions(layout, topic.id)
        if request.headers.get("if-match") != topic_files.etag(current):
            raise Refusal(412, "precondition_failed", "The instructions changed since you read them; read them again.")
        try:
            topic_files.write_instructions(layout, self.store.topics, topic.id, text,
                                           actor=request.state.actor.name)
        except topic_files.TooLarge as exc:
            raise Refusal(413, "too_large", str(exc)) from None
        return self._markdown(text)
