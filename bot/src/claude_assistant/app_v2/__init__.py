"""App protocol v2 (``/app/v2``), served by the app connector.

The contract is ``protocol/v2/schema.json`` (prose: ``docs/app-protocol-v2.md``,
design: ``docs/superpowers/specs/2026-11-14-app-protocol-v2-design.md``).
``AppV2.routes()`` is mounted by ``AppConnector._routes()``.

Every request and WebSocket upgrade is authenticated by ``AppAuth``
(the signed header of the login in front; ``access.py``) and its ``X-Claub-Client``
checked against ``app.min_clients``, before anything else. The verified
caller is the request's actor.

Handlers live in resource modules (``topics``, ``conversations``, ``messages``,
``sync``, ``search``, ``schedules``, ``reminders``, ``settings``, ``devices``,
``voice``, ``embeds``) composed on ``AppV2``; ``AppV2`` owns authorization, capabilities,
idempotency, shared lookups, the sweep and route registration. Resources are
serialised by ``app_wire.Wire``.

``Server.capabilities`` lacks ``inbox`` (the root takes no conversations).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.websockets import WebSocket

from claude_assistant.access import Actor, AppAuth, ForeignHost, KeysUnavailable, TooOld, Unauthorized, client_of
from claude_assistant.app_events import EventsHub
from claude_assistant.app_v2.conversations import ConversationRoutes
from claude_assistant.app_v2.devices import DeviceRoutes
from claude_assistant.app_v2.embed_access import EmbedAccess
from claude_assistant.app_v2.embeds import EmbedRoutes
from claude_assistant.app_v2.messages import MessageRoutes
from claude_assistant.app_v2.reminders import ReminderRoutes
from claude_assistant.app_v2.request import Refusal, refuse_foreign_origin
from claude_assistant.app_v2.schedules import ScheduleRoutes
from claude_assistant.app_v2.search import SearchRoutes
from claude_assistant.app_v2.settings import SettingsRoutes
from claude_assistant.app_v2.sync import SyncRoutes
from claude_assistant.app_v2.topics import TopicRoutes
from claude_assistant.app_v2.voice import VoiceRoutes
from claude_assistant.app_wire import API, BadRequest, Tree, Wire, error
from claude_assistant.ephemeral import expire as expire_ephemeral
from claude_assistant.store.conversations import Conversation
from claude_assistant.store.topics import Topic

if TYPE_CHECKING:
    from claude_assistant.app_connector import AppConnector

log = logging.getLogger(__name__)

# How often the sweep settles the live list.
SWEEP_S = 600.0
# How long an Idempotency-Key's answer is kept (spec section 8).
IDEMPOTENCY_S = 24 * 3600.0


class AppV2:
    """Protocol v2's routes, over the app connector's core, store and turn path."""

    def __init__(self, connector: AppConnector, auth: AppAuth | None = None, *,
                 min_clients: dict[str, int] | None = None, router: Any = None) -> None:
        self.connector = connector
        self.core = connector.core
        self.store = connector.core.runtime.store
        self.auth = auth or AppAuth("access")
        self.min_clients = dict(min_clients or {})
        config = self.core.config
        ceiling = connector.reach.settings().default_ceiling.label if connector.reach is not None else "nag"
        self.defaults = {"model": config.model, "effort": config.effort, "ceiling": ceiling, "notify": "all",
                         # No setting of its own: what a topic's ``voice.model`` shows when nothing up its chain sets it.
                         "voice_models": config.voice_models}
        self.wire = Wire(
            self.store, connector.reach, defaults=self.defaults, instance=self.core.health.instance,
            grantable=self._grantable, avatar_url=self._avatar_url, push=self._push, capabilities=self.capabilities,
            machines=config.machines,
        )
        # The /events sockets, woken after every commit to the store.
        self.events = EventsHub()
        # The turns running now, by conversation: their activity so far, for a socket that joins mid-turn.
        self.live_turns: dict[str, Any] = {}
        # The Idempotency-Keys whose first request is running here.
        self._keys_running: dict[str, asyncio.Event] = {}
        self.sync = SyncRoutes(self)
        self.topics = TopicRoutes(self)
        self.conversations = ConversationRoutes(self)
        self.messages = MessageRoutes(self, router=router)
        self.search = SearchRoutes(self)
        self.schedules = ScheduleRoutes(self)
        self.reminders = ReminderRoutes(self)
        self.settings = SettingsRoutes(self)
        self.devices = DeviceRoutes(self)
        self.voice = VoiceRoutes(self)
        self.embeds = EmbedRoutes(self)
        self.embed_access = EmbedAccess(self)
        self.store.db.set_commit_listener(self.events.committed)
        # The subscription's usage (2.10): a ``usage`` frame to every socket when it changes, and the latest one to
        # each socket as it catches up.
        self.usage = self.core.runtime.usage
        self.usage.listen(lambda usage: self.events.ephemeral(usage.to_json()))
        # Stored once: every top-level topic has its colour, and a change of instance defaults restamps the tree.
        self.store.topics.ensure_colors()
        self.stamp_defaults()

    def stamp_defaults(self) -> None:
        """Every topic shows the instance defaults where nothing sets a value: a change of them restamps the tree."""
        self.store.topics.ensure_defaults_stamped(
            hashlib.sha256(json.dumps(self.defaults, sort_keys=True, default=str).encode()).hexdigest())

    # --- What the instance offers ---

    def capabilities(self) -> list[str]:
        """``Server.capabilities``: ``route``, ``top_level`` and ``instructions``; ``webpush`` when the instance has
        its Web Push key; ``calls``, ``ask`` and ``speech`` (2.31) when the deployment names a voice server; ``dictate`` and
        ``dictate_resume`` (2.11) and ``dictate_marks`` (2.25) when it names the speech server's dictation or claub-stt
        (``dictation.available``); ``prepare`` (2.33) and ``background_view`` (2.51)
        always."""
        from claude_assistant.dictation import available  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        webpush = {"webpush"} if self.connector.webpush is not None else set()
        voice = {"calls", "ask", "speech"} if (os.environ.get("CLAUB_VOICE_SERVER_URL") or "").strip() else set()
        dictate = {"dictate", "dictate_resume", "dictate_marks"} if available() else set()
        return sorted({"background_view", "instructions", "prepare", "route", "subagents", "top_level", *webpush, *voice, *dictate})

    def _push(self) -> dict[str, str]:
        return self.connector.notifications.health()

    def agent(self, topic_id: str) -> str | None:
        """The agent a topic's conversations run as (its top-level topic's); None for the root."""
        return self.store.topics.agent_of(topic_id)

    def _grantable(self, topic: Topic, tree: Tree) -> dict[str, list[str]]:
        """The connections a topic could be given, each with the tools its parent allows of it: the tools a
        process last listed (``Topics.known_tools``) where the parent allows ``*``, else the parent's own."""
        if topic.parent_id is None:
            return {}
        everything = self.core.runtime.builder.server_names(self.store.topics.machine_of(topic.id))
        known = self.store.topics.known_tools()
        parent = tree.topics.get(topic.parent_id)
        inherited = tree.resolved(parent.id)["grants"].value if parent and parent.parent_id is not None else None
        if not isinstance(inherited, dict):
            return {server: known.get(server, []) for server in sorted(everything)}
        return {server: known.get(server, []) if "*" in rules else sorted(rules)
                for server, rules in sorted(inherited.items()) if rules}

    def avatar_file(self, url: str) -> Path | None:
        name = Path(urlparse(url).path).name
        if not name or name.startswith("."):
            return None
        path = self.connector._avatars_dir / name
        return path if path.is_file() else None

    def _avatar_url(self, topic: Topic, url: str) -> str | None:
        """A bundled picture is served from here (the repo is private); any other URL is given as it is."""
        return f"{API}/topics/{topic.id}/avatar" if self.avatar_file(url) else url

    # --- Routing ---

    def routes(self) -> list[BaseRoute]:
        mine = self.embed_access

        def route(path: str, handler: Callable[[Request], Awaitable[Response]], methods: list[str], *,
                  embed: Callable[[Request, str], None] | None = None) -> Route:
            """*embed* opens the route to an embedding app's own login, once it has checked the request."""
            async def endpoint(request: Request) -> Response:
                try:
                    request.state.actor = actor = await self.authorize(request.headers, embeds=embed is not None)
                    if actor.embed is not None:
                        embed(request, actor.embed)
                    return await handler(request)
                except Refusal as r:
                    return r.response()
                except BadRequest as e:  # the connector's own checks (uploads, attachments)
                    return error(e.status, e.code, e.message)
            return Route(API + path, endpoint, methods=methods)

        return [
            route("/sync", self.sync.sync, ["GET"]),
            route("/topics", self.topics.list, ["GET"]),
            route("/topics/{id}", self.topics.get, ["GET"]),
            route("/topics", self.idempotent(self.topics.create), ["POST"]),
            route("/topics/{id}", self.topics.patch, ["PATCH"]),
            route("/topics/{id}/log", self.topics.topic_log, ["GET"]),
            route("/topics/{id}/move", self.topics.move, ["POST"]),
            route("/topics/{id}/close", self.topics.close, ["POST"]),
            route("/topics/{id}/reopen", self.topics.reopen, ["POST"]),
            route("/topics/{id}/prepare", self.topics.prepare, ["POST"]),
            route("/topics/{id}/avatar", self.topics.avatar, ["GET"]),
            route("/topics/{id}/instructions", self.topics.instructions, ["GET"]),
            route("/topics/{id}/instructions", self.topics.put_instructions, ["PUT"]),
            route("/conversations", self.conversations.list, ["GET"]),
            route("/conversations/{id}", self.conversations.get, ["GET"], embed=mine.conversation),
            route("/conversations/{id}/messages", self.messages.list, ["GET"], embed=mine.conversation),
            route("/attachments/{id}", self.messages.attachment, ["GET"], embed=mine.attachment),
            route("/messages/{id}/speech", self.voice.speech, ["GET"]),
            route("/pins", self.settings.pins, ["GET"]),
            route("/pins", self.settings.put_pins, ["PUT"]),
            route("/pins", self.idempotent(self.settings.add_pin), ["POST"]),
            route("/pins/{kind}/{id}", self.settings.remove_pin, ["DELETE"]),
            route("/settings", self.settings.get, ["GET"]),
            route("/settings", self.settings.patch, ["PATCH"]),
            route("/status", self.settings.status, ["GET"]),
            route("/models", self.settings.models, ["GET"]),
            route("/conversations", self.messages.create_conversation, ["POST"]),
            route("/route", self.messages.route, ["POST"]),
            route("/conversations/{id}/messages", self.messages.send, ["POST"], embed=mine.conversation),
            route("/embeds", self.embeds.list, ["GET"], embed=mine.listing),
            route("/embeds/{name}/conversations/{key}", self.embeds.put, ["PUT"], embed=mine.named),
            route("/embeds/{name}/conversations/{key}/messages", self.embeds.send, ["POST"], embed=mine.named),
            route("/conversations/{id}/interrupt", self.conversations.interrupt, ["POST"], embed=mine.conversation),
            route("/conversations/{id}/send-now", self.conversations.send_now, ["POST"], embed=mine.conversation),
            route("/uploads", self.messages.upload, ["POST"]),
            route("/changes", self.sync.changes, ["GET"]),
            route("/conversations/{id}", self.conversations.patch, ["PATCH"]),
            route("/conversations/{id}/move", self.conversations.move, ["POST"]),
            route("/conversations/{id}/promote", self.idempotent(self.conversations.promote), ["POST"]),
            route("/conversations/{id}/trash", self.conversations.trash, ["POST"]),
            route("/conversations/{id}/restore", self.conversations.restore, ["POST"]),
            route("/conversations/{id}/clear", self.conversations.clear, ["POST"]),
            route("/conversations/{id}/compact", self.conversations.compact, ["POST"]),
            route("/conversations/{id}/read", self.conversations.read, ["POST"], embed=mine.conversation),
            route("/conversations/{id}/unread", self.conversations.unread, ["POST"]),
            route("/conversations/{id}/background/{task}", self.conversations.background, ["GET"]),
            route("/conversations/{id}/subagents", self.conversations.subagents, ["GET"]),
            route("/conversations/{id}/subagents/{subagent}", self.conversations.subagent, ["GET"]),
            route("/devices", self.devices.list, ["GET"]),
            route("/devices/{id}", self.devices.put, ["PUT"]),
            route("/devices/{id}", self.devices.delete, ["DELETE"]),
            route("/push/webpush-key", self.devices.webpush_key, ["GET"]),
            route("/android/releases", self.devices.android_releases, ["GET"]),
            route("/android/release", self.devices.android_release, ["GET"]),
            route("/android/release", self.devices.publish_android_release, ["PUT"]),
            route("/android/release/apk", self.devices.android_apk, ["GET"]),
            route("/search", self.search.search, ["GET"]),
            route("/icons", self.search.icons, ["GET"]),
            route("/pages/{id}", self.search.page, ["GET"]),
            route("/reminders", self.reminders.list, ["GET"]),
            route("/reminders/{id}/actions", self.reminders.action, ["POST"]),
            route("/secrets/{id}", self.reminders.answer_secret, ["POST"], embed=mine.secret),
            route("/schedules", self.schedules.list, ["GET"]),
            route("/schedules/{id}/pause", self.schedules.pause, ["POST"]),
            route("/schedules/{id}/resume", self.schedules.resume, ["POST"]),
            route("/schedules/{id}", self.schedules.delete, ["DELETE"]),
            route("/calls", self.idempotent(self.voice.start_call), ["POST"]),
            route("/calls/current", self.voice.current_call, ["GET"]),
            route("/calls/{id}/decline", self.voice.decline_call, ["POST"]),
            WebSocketRoute(API + "/calls/{id}/audio", self.voice.call_audio_socket),
            WebSocketRoute(API + "/ask", self.voice.ask_socket),
            WebSocketRoute(API + "/dictate", self.voice.dictate_socket),
            WebSocketRoute(API + "/events", self.sync.events_socket),
        ]

    async def authorize(self, headers: Any, *, embeds: bool = False) -> Actor:
        """The verified caller of a request or upgrade with *headers*; ``Refusal`` (401, 403, 426, 503) otherwise.

        A foreign ``Origin`` is refused first (``refuse_foreign_origin``). An embedding app's own login is refused
        unless the caller takes it (*embeds*) and limits it itself (``embed_access``).
        """
        refuse_foreign_origin(headers, self.core.config.app_url)
        try:
            actor = await self.auth.actor(headers)
        except ForeignHost as exc:
            log.info("v2 request refused: %s", exc)
            raise Refusal(403, "forbidden_host", "This server answers only on this machine's own names.") from None
        except Unauthorized as exc:
            log.info("v2 request refused: %s", exc)
            raise Refusal(401, "unauthorized", "Sign in to use this server.") from None
        except KeysUnavailable as exc:
            log.warning("v2 request answered 503: %s", exc)
            raise Refusal(503, "unavailable", "The server cannot check this sign-in right now; try again shortly.",
                          {"retry_after_s": exc.retry_after_s}) from None
        try:
            client_of(headers, self.min_clients)
        except TooOld as old:
            raise Refusal(426, "client_too_old", str(old), {"min": old.minimum}) from None
        if actor.embed is not None and not embeds:
            log.info("v2 request refused: %s is limited to embed %s", actor.name, actor.embed)
            raise Refusal(403, "forbidden", "This sign-in is for one embed only.")
        return actor

    async def authorized_socket(self, websocket: WebSocket, *, embeds: bool = False) -> Actor | None:
        """Authorise a socket's upgrade as ``/events`` does: its caller, or None once a refusal is sent as the
        HTTP error."""
        headers: Any = websocket.headers
        token = websocket.query_params.get("access_token")
        if self.auth.mode == "token" and token and "authorization" not in headers:
            headers = {**dict(headers), "authorization": f"Bearer {token}"}
        try:
            return await self.authorize(headers, embeds=embeds)
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return None

    # --- Idempotency-Key (spec section 8): POST /topics, promote, calls, POST /pins ---

    def idempotent(self, handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        """The first 2xx answer to an ``Idempotency-Key`` is kept a day and given again for the same key and path;
        the same key on another path is 409. A request with a key whose first request is still running waits
        for it (one process: the reservation is in memory)."""
        async def wrapped(request: Request) -> Response:
            key = request.headers.get("idempotency-key")
            if not key:
                return await handler(request)
            while (running := self._keys_running.get(key)) is not None:
                await running.wait()
            kept = self.store.idempotency.get(f"key:{key}", max_age_s=IDEMPOTENCY_S)
            if kept is not None:
                path, status, body = kept
                if path != request.url.path:
                    raise Refusal(409, "idempotency_key_reused", "That Idempotency-Key was used on another request.")
                return JSONResponse(body, status_code=status)
            self._keys_running[key] = done = asyncio.Event()
            try:
                response = await handler(request)
                if 200 <= response.status_code < 300 and isinstance(response, JSONResponse):
                    self.store.idempotency.put(f"key:{key}", request.url.path, response.status_code,
                                               json.loads(response.body))
                return response
            finally:
                del self._keys_running[key]
                done.set()
        return wrapped

    # --- Shared lookups and guards ---

    def topic_or_404(self, topic_id: str) -> Topic:
        topic = self.store.topics.get(topic_id) if isinstance(topic_id, str) else None
        if topic is None:
            raise Refusal(404, "unknown_topic", f"There is no topic {topic_id}.")
        return topic

    def conversation_or_404(self, conversation_id: str):
        conversation = self.store.conversations.shown(conversation_id) if isinstance(conversation_id, str) else None
        if conversation is None:
            raise Refusal(404, "unknown_conversation", f"There is no conversation {conversation_id}.")
        return conversation

    def conversation_json(self, conversation_id: str) -> dict:
        body = self.wire.conversations_by_id([conversation_id]).get(conversation_id)
        if body is None:
            raise Refusal(404, "unknown_conversation", f"There is no conversation {conversation_id}.")
        return body

    def workspace_of(self, topic_id: str) -> str:
        """The agent a topic's conversation runs as (its top-level topic's)."""
        agent = self.agent(topic_id)
        if agent is None or agent not in self.core.runtime.labels():
            raise Refusal(503, "unavailable", "This topic's agent is not configured on this server.")
        return agent

    def take_message(self, conversation: Conversation) -> None:
        """A message or a call is going into *conversation*: from the trash it comes back; one its topic's close
        closed is refused (409 ``topic_closed``), as is any in a closed topic."""
        topic = self.store.topics.get(conversation.topic_id)
        if topic is None or topic.state != "open" or (conversation.closed_by is not None and not conversation.trashed):
            raise Refusal(409, "topic_closed", "Its topic is closed; reopen the topic first.")
        if conversation.trashed:
            self.store.conversations.restore(conversation.id)

    def restart_inputs(self, conversation) -> tuple:
        """What a conversation's process starts with that a topic move can change: its agent, grants, profile."""
        resolved = self.store.topics.resolve(conversation.topic_id)
        return self.agent(conversation.topic_id), json.dumps(resolved.grants, sort_keys=True), resolved.browser_profile

    def make_folder(self, topic_id: str) -> None:
        try:
            self.core.runtime.layout.folder_path(topic_id).mkdir(parents=True, exist_ok=True)
        except OSError:
            log.warning("Could not make the folder of %s; it is made at its first turn", topic_id, exc_info=True)

    # --- The sweep (plan decision 27; slice 2 settles the live list) ---

    async def sweep_once(self) -> None:
        """Announce conversations whose place in the lists changed with time alone; health subsystem ``sweep``."""
        try:
            changed = self.store.conversations.settle()
            self.store.idempotency.prune("key:", IDEMPOTENCY_S)
            await expire_ephemeral(self.store, self.core.runtime)
        except Exception as exc:
            log.exception("The v2 sweep failed")
            self.core.health.fail("sweep", f"{type(exc).__name__}: {exc}")
            return
        if changed:
            log.info("The sweep announced %d conversation(s) entering or leaving the lists", len(changed))
        self.core.health.ok("sweep")

    async def sweep_forever(self, interval_s: float = SWEEP_S) -> None:
        while True:
            await self.sweep_once()
            await asyncio.sleep(interval_s)
