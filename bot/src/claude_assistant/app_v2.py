"""App protocol v2 (``/app/v2``), served by the app connector.

The contract is ``protocol/v2/schema.json`` (prose: ``docs/app-protocol-v2.md``,
design: ``docs/superpowers/specs/2026-11-14-app-protocol-v2-design.md``).
``AppV2.routes()`` is mounted by ``AppConnector._routes()``.

Every request and WebSocket upgrade is authenticated by ``AppAuth``
(Cloudflare Access's signed header; ``access.py``) and its ``X-Claub-Client``
checked against ``app.min_clients``, before anything else. The verified
caller is the request's actor.

Handlers read and write through the store classes and the connector's turn
path; resources are serialised by ``app_wire.Wire``.

``Server.capabilities`` lacks ``inbox`` (the root takes no conversations).
"""
from __future__ import annotations

import asyncio
import base64
import collections
import binascii
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from starlette.requests import Request
import aiohttp
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.websockets import WebSocket

from claude_assistant.access import Actor, AppAuth, ForeignHost, KeysUnavailable, TooOld, Unauthorized, client_of
from claude_assistant.app_android import APK_MIME, AndroidReleases, ReleaseError
from claude_assistant.app_events import MAX_DEVICE_ID, EventsHub, EventsSocket
from claude_assistant.app_wire import (
    API, DEFAULT_TITLE, BadRequest, Tree, Wire, error, message_wire_id, parse_message_id, turn_wire_id,
)
from claude_assistant.archive import DEMOTED_KINDS, HIDDEN_KINDS, query_terms
from claude_assistant import topic_files
from claude_assistant.embedded_mcp import status_response
from claude_assistant.ephemeral import expire as expire_ephemeral
from claude_assistant.message_router import (
    ROUTE_TIMEOUT_S, ClaudeRouter, ConversationCandidate, NoRouter, TopicCandidate,
)
from claude_assistant.secret_requests import SecretError
from claude_assistant.store import Device, ResyncRequired
from claude_assistant.store.conversations import Conversation
from claude_assistant.store.devices import CALLS
from claude_assistant.store.feed import DEFAULT_LIMIT, MAX_LIMIT
from claude_assistant.webpush import checked_subscription
from claude_assistant.store.topics import (
    BadSetting, Cycle, ParentClosed, Topic, TopicError, check_setting,
)

if TYPE_CHECKING:
    from claude_assistant.app_connector import AppConnector

log = logging.getLogger(__name__)

# ``GET /messages/{id}/speech``: raw 16-bit little-endian PCM, as the phone's call and ask sockets carry it.
SPEECH_MIME = "audio/L16; rate=16000; channels=1"

MESSAGES_LIMIT, MESSAGES_MAX = 50, 200
# The fold-up turn of a closed topic (decision 22).
FOLD_UP_PROMPT = (
    "The topic \"{title}\" was just closed (its folder: {folder}). Before it is put away, read what its "
    "conversations concluded (search memory for that topic) and its notes, and keep what is still worth knowing "
    "in the notes of this topic, {here}: briefly, and only what is not already there. Ask nothing; reply with "
    "one line saying what you kept.")
# How often the sweep settles the live list.
SWEEP_S = 600.0
# How long an Idempotency-Key's answer is kept (spec section 8).
IDEMPOTENCY_S = 24 * 3600.0
# How long a send waits for another send of its client_id under way here, and how often it rechecks the store.
SETTLE_S = 10.0
SETTLE_RECHECK_S = 0.5
CONVERSATIONS_LIMIT, CONVERSATIONS_MAX = 50, 200
# GET /search: hits a page, the notes a first page starts with, and how many matching messages are ranked.
SEARCH_LIMIT, SEARCH_MAX, SEARCH_NOTES, SEARCH_SCAN = 20, 100, 5, 300
# What a client may do to a reminder (``replied`` is the server's own, from a message in its conversation).
REMINDER_ACTIONS = ("done", "snooze", "skip", "seen", "decline")


class StaleRoute(Exception):
    """A routing decision's topic or conversation changed so that the message cannot go there now."""


class Refusal(Exception):
    """An error answer (spec section 13): status, code, a sentence for a person, details."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details

    def response(self) -> JSONResponse:
        response = error(self.status, self.code, self.message, self.details)
        if self.status == 503 and self.details and "retry_after_s" in self.details:
            response.headers["Retry-After"] = str(self.details["retry_after_s"])
        return response


def refuse_foreign_origin(headers: Any, own: str | None) -> None:
    """``Refusal`` 403 ``forbidden_origin`` for a request whose ``Origin`` is not *own* (``app.url``), ``null``
    included, whoever signed it: a hosted page (an opaque origin) or another site cannot act as the user even
    if a CSP mistake let it reach the API. A request without ``Origin`` (Android, same-origin GETs) passes."""
    origin = headers.get("origin")
    if origin is not None and origin != own:
        log.info("Request refused: Origin %r is not this instance's", origin[:200])
        raise Refusal(403, "forbidden_origin", "Requests from other sites are refused.")


def _flag(request: Request, name: str) -> bool:
    return request.query_params.get(name, "").lower() in ("1", "true", "yes")


def _int(request: Request, name: str, default: int, lo: int = 0, hi: int | None = None) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise Refusal(400, "bad_request", f"{name} must be a whole number") from None
    if value < lo:
        raise Refusal(400, "bad_request", f"{name} must be at least {lo}")
    return min(value, hi) if hi is not None else value


def _cursor(raw: str) -> tuple[float, str]:
    try:
        at, cid = json.loads(base64.urlsafe_b64decode(raw.encode()))
        return float(at), str(cid)
    except (ValueError, TypeError, binascii.Error):
        raise Refusal(400, "bad_request", "That cursor is not one this server gave.") from None


def _encode_cursor(at: float, cid: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([at, cid]).encode()).decode()


class AppV2:
    """Protocol v2's routes, over the app connector's core, store and turn path."""

    def __init__(self, connector: AppConnector, auth: AppAuth | None = None, *,
                 min_clients: dict[str, int] | None = None, router: Any = None) -> None:
        self.connector = connector
        self.core = connector.core
        self.store = connector.core.runtime.store
        self.auth = auth or AppAuth("access")
        # Where a message sent without a topic goes (POST /route).
        if router is None:
            router = (ClaudeRouter(self.core.small_model, generated=self.core.runtime.builder.generated)
                      if self.core.config.router_enabled else NoRouter())
        self.router = router
        self.min_clients = dict(min_clients or {})
        config = self.core.config
        ceiling = connector.reach.settings().default_ceiling.label if connector.reach is not None else "nag"
        self.defaults = {"model": config.model, "effort": config.effort, "ceiling": ceiling, "notify": "all"}
        self.wire = Wire(
            self.store, connector.reach, defaults=self.defaults, instance=self.core.health.instance,
            grantable=self._grantable, avatar_url=self._avatar_url, push=self._push, capabilities=self.capabilities,
        )
        # The Android app's release (2.9), beside the app's files in data/.
        self.android = AndroidReleases(connector.files.dir.parent / "android")
        # The /events sockets, woken after every commit to the store.
        self.events = EventsHub()
        # The turns running now, by conversation: their activity so far, for a socket that joins mid-turn.
        self.live_turns: dict[str, Any] = {}
        # Named dictations (2.11): they outlive a dropped /dictate socket for a while.
        from claude_assistant.dictation import Dictations  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        self._dictations = Dictations()
        # The client_ids of sends under way here (stored, their turn not yet admitted): how many, none kept at 0.
        self._sending: collections.Counter[str] = collections.Counter()
        # Set when a send of the client_id ends (``_send_under_way``), for ``_settled`` waiting on it.
        self._send_ended: dict[str, asyncio.Event] = {}
        # When each device's last_seen_at was last written.
        self._seen: dict[str, float] = {}
        # The Idempotency-Keys whose first request is running here.
        self._keys_running: dict[str, asyncio.Event] = {}
        self.store.db.set_commit_listener(self.events.committed)
        # The subscription's usage (2.10): a ``usage`` frame to every socket when it changes, and the latest one to
        # each socket as it catches up.
        self.usage = self.core.runtime.usage
        self.usage.listen(lambda usage: self.events.ephemeral(usage.to_json()))
        # Stored once: every top-level topic has its colour, and a change of instance defaults restamps the tree.
        self.store.topics.ensure_colors()
        self._stamp_defaults()

    def _stamp_defaults(self) -> None:
        """Every topic shows the instance defaults where nothing sets a value: a change of them restamps the tree."""
        self.store.topics.ensure_defaults_stamped(
            hashlib.sha256(json.dumps(self.defaults, sort_keys=True, default=str).encode()).hexdigest())

    # --- What the instance offers ---

    def capabilities(self) -> list[str]:
        """``Server.capabilities``: ``route``, ``top_level`` and ``instructions``; ``webpush`` when the instance has
        its Web Push key; ``calls``, ``ask`` and ``speech`` (2.31) when the deployment names a voice server; ``dictate`` and
        ``dictate_resume`` (2.11) and ``dictate_marks`` (2.25) when it names claub-stt (``dictation.STT_ENV``); ``prepare`` (2.33)
        always."""
        from claude_assistant.dictation import stt_url  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        webpush = {"webpush"} if self.connector.webpush is not None else set()
        voice = {"calls", "ask", "speech"} if (os.environ.get("CLAUB_VOICE_SERVER_URL") or "").strip() else set()
        dictate = {"dictate", "dictate_resume", "dictate_marks"} if stt_url() else set()
        return sorted({"instructions", "prepare", "route", "top_level", *webpush, *voice, *dictate})

    def _push(self) -> dict[str, str]:
        return self.connector.notifications.health()

    def _agent(self, topic_id: str) -> str | None:
        """The agent a topic's conversations run as (its top-level topic's); None for the root."""
        return self.store.topics.agent_of(topic_id)

    def _grantable(self, topic: Topic, tree: Tree) -> dict[str, list[str]]:
        """The connections a topic could be given, each with the tools its parent allows of it: the tools a
        process last listed (``Topics.known_tools``) where the parent allows ``*``, else the parent's own."""
        if topic.parent_id is None:
            return {}
        agent = self._agent(topic.id)
        everything = self.core.runtime.builder.server_names(agent) if agent else []
        known = self.store.topics.known_tools()
        parent = tree.topics.get(topic.parent_id)
        inherited = tree.resolved(parent.id)["grants"].value if parent and parent.parent_id is not None else None
        if not isinstance(inherited, dict):
            return {server: known.get(server, []) for server in sorted(everything)}
        return {server: known.get(server, []) if "*" in rules else sorted(rules)
                for server, rules in sorted(inherited.items()) if rules}

    def _avatar_file(self, url: str) -> Path | None:
        name = Path(urlparse(url).path).name
        if not name or name.startswith("."):
            return None
        path = self.connector._avatars_dir / name
        return path if path.is_file() else None

    def _avatar_url(self, topic: Topic, url: str) -> str | None:
        """A bundled picture is served from here (the repo is private); any other URL is given as it is."""
        return f"{API}/topics/{topic.id}/avatar" if self._avatar_file(url) else url

    # --- Routing ---

    def routes(self) -> list[BaseRoute]:
        def route(path: str, handler: Callable[[Request], Awaitable[Response]], methods: list[str]) -> Route:
            async def endpoint(request: Request) -> Response:
                try:
                    request.state.actor = await self.authorize(request.headers)
                    return await handler(request)
                except Refusal as r:
                    return r.response()
                except BadRequest as e:  # the connector's own checks (uploads, attachments)
                    return error(e.status, e.code, e.message)
            return Route(API + path, endpoint, methods=methods)

        return [
            route("/sync", self._sync, ["GET"]),
            route("/topics", self._topics, ["GET"]),
            route("/topics/{id}", self._topic, ["GET"]),
            route("/topics", self.idempotent(self._create_topic), ["POST"]),
            route("/topics/{id}", self._patch_topic, ["PATCH"]),
            route("/topics/{id}/log", self._topic_log, ["GET"]),
            route("/topics/{id}/move", self._move_topic, ["POST"]),
            route("/topics/{id}/close", self._close_topic, ["POST"]),
            route("/topics/{id}/reopen", self._reopen_topic, ["POST"]),
            route("/topics/{id}/prepare", self._prepare_topic, ["POST"]),
            route("/topics/{id}/avatar", self._avatar, ["GET"]),
            route("/topics/{id}/instructions", self._instructions, ["GET"]),
            route("/topics/{id}/instructions", self._put_instructions, ["PUT"]),
            route("/conversations", self._conversations, ["GET"]),
            route("/conversations/{id}", self._conversation, ["GET"]),
            route("/conversations/{id}/messages", self._messages, ["GET"]),
            route("/attachments/{id}", self._attachment, ["GET"]),
            route("/messages/{id}/speech", self._speech, ["GET"]),
            route("/pins", self._pins, ["GET"]),
            route("/pins", self._put_pins, ["PUT"]),
            route("/pins", self.idempotent(self._add_pin), ["POST"]),
            route("/pins/{kind}/{id}", self._remove_pin, ["DELETE"]),
            route("/settings", self._settings, ["GET"]),
            route("/settings", self._patch_settings, ["PATCH"]),
            route("/status", self._status, ["GET"]),
            route("/models", self._models, ["GET"]),
            route("/conversations", self._create_conversation, ["POST"]),
            route("/route", self._route, ["POST"]),
            route("/conversations/{id}/messages", self._send, ["POST"]),
            route("/conversations/{id}/interrupt", self._interrupt, ["POST"]),
            route("/uploads", self._upload, ["POST"]),
            route("/changes", self._changes, ["GET"]),
            route("/conversations/{id}", self._patch_conversation, ["PATCH"]),
            route("/conversations/{id}/move", self._move_conversation, ["POST"]),
            route("/conversations/{id}/promote", self.idempotent(self._promote), ["POST"]),
            route("/conversations/{id}/trash", self._trash_conversation, ["POST"]),
            route("/conversations/{id}/restore", self._restore_conversation, ["POST"]),
            route("/conversations/{id}/clear", self._clear_conversation, ["POST"]),
            route("/conversations/{id}/compact", self._compact_conversation, ["POST"]),
            route("/conversations/{id}/read", self._read, ["POST"]),
            route("/conversations/{id}/unread", self._unread, ["POST"]),
            route("/devices", self._devices, ["GET"]),
            route("/devices/{id}", self._put_device, ["PUT"]),
            route("/devices/{id}", self._delete_device, ["DELETE"]),
            route("/push/webpush-key", self._webpush_key, ["GET"]),
            route("/android/releases", self._android_releases, ["GET"]),
            route("/android/release", self._android_release, ["GET"]),
            route("/android/release", self._publish_android_release, ["PUT"]),
            route("/android/release/apk", self._android_apk, ["GET"]),
            route("/search", self._search, ["GET"]),
            route("/reminders", self._reminders, ["GET"]),
            route("/reminders/{id}/actions", self._reminder_action, ["POST"]),
            route("/secrets/{id}", self._answer_secret, ["POST"]),
            route("/schedules", self._schedules, ["GET"]),
            route("/schedules/{id}/pause", self._pause_schedule, ["POST"]),
            route("/schedules/{id}/resume", self._resume_schedule, ["POST"]),
            route("/schedules/{id}", self._delete_schedule, ["DELETE"]),
            route("/calls", self.idempotent(self._start_call), ["POST"]),
            route("/calls/current", self._current_call, ["GET"]),
            route("/calls/{id}/decline", self._decline_call, ["POST"]),
            WebSocketRoute(API + "/calls/{id}/audio", self._call_audio_socket),
            WebSocketRoute(API + "/ask", self._ask_socket),
            WebSocketRoute(API + "/dictate", self._dictate_socket),
            WebSocketRoute(API + "/events", self._events_socket),
        ]

    async def authorize(self, headers: Any) -> Actor:
        """The verified caller of a request or upgrade with *headers*; ``Refusal`` (401, 403, 426, 503) otherwise.

        A foreign ``Origin`` is refused first (``refuse_foreign_origin``).
        """
        refuse_foreign_origin(headers, self.core.config.app_url)
        try:
            actor = await self.auth.actor(headers)
        except ForeignHost as exc:
            log.info("v2 request refused: %s", exc)
            raise Refusal(403, "forbidden_host", "This server answers only on this machine's own names.") from None
        except Unauthorized as exc:
            log.info("v2 request refused: %s", exc)
            raise Refusal(401, "unauthorized", "Sign in through Cloudflare Access to use this server.") from None
        except KeysUnavailable as exc:
            log.warning("v2 request answered 503: %s", exc)
            raise Refusal(503, "unavailable", "The server cannot check this sign-in right now; try again shortly.",
                          {"retry_after_s": exc.retry_after_s}) from None
        try:
            client_of(headers, self.min_clients)
        except TooOld as old:
            raise Refusal(426, "client_too_old", str(old), {"min": old.minimum}) from None
        return actor

    # --- Lookups ---

    def _topic_or_404(self, topic_id: str) -> Topic:
        topic = self.store.topics.get(topic_id) if isinstance(topic_id, str) else None
        if topic is None:
            raise Refusal(404, "unknown_topic", f"There is no topic {topic_id}.")
        return topic

    def _conversation_or_404(self, conversation_id: str):
        conversation = self.store.conversations.shown(conversation_id) if isinstance(conversation_id, str) else None
        if conversation is None:
            raise Refusal(404, "unknown_conversation", f"There is no conversation {conversation_id}.")
        return conversation

    def conversation_json(self, conversation_id: str) -> dict:
        body = self.wire.conversations_by_id([conversation_id]).get(conversation_id)
        if body is None:
            raise Refusal(404, "unknown_conversation", f"There is no conversation {conversation_id}.")
        return body

    # --- Read endpoints ---

    async def _sync(self, request: Request) -> Response:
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
        schedules = self.store.schedules.list(states=("active", "paused")) if self.core.config.schedules_enabled else []
        return JSONResponse({
            "seq": seq, "now": time.time(), "topics": self.wire.topics_json(tree), "conversations": self.wire.conversations_json(rows, tree),
            "reminders": [self.wire.reminder_json(r) for r in reminders],
            "schedules": self.wire.schedules_json(schedules),
            "pins": self.wire.pins_json(), "settings": self.wire.settings_json(), "call": self._call_json(),
            "server": self.wire.server_json(),
        })

    async def _topics(self, request: Request) -> Response:
        return JSONResponse({"topics": self.wire.topics_json(self.wire.tree())})

    async def _topic(self, request: Request) -> Response:
        topic = self._topic_or_404(request.path_params["id"])
        return JSONResponse(self.wire.topic_json(topic, self.wire.tree()))

    async def _avatar(self, request: Request) -> Response:
        topic = self._topic_or_404(request.path_params["id"])
        url = self.store.topics.resolve(topic.id).avatar
        path = self._avatar_file(url) if url else None
        if path is None:
            raise Refusal(404, "not_found", "This topic has no picture here.")
        return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"})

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

    def _make_folder(self, topic_id: str) -> None:
        try:
            self.core.runtime.layout.folder_path(topic_id).mkdir(parents=True, exist_ok=True)
        except OSError:
            log.warning("Could not make the folder of %s; it is made at its first turn", topic_id, exc_info=True)

    async def _create_topic(self, request: Request) -> Response:
        """``POST /topics``: a new topic, last among its siblings."""
        body = await self._body(request)
        parent = self._topic_or_404(self._want(body, "parent_id", str))
        title = self._want(body, "title", str).strip()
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
        self._make_folder(topic.id)
        tree = self.wire.tree()
        return JSONResponse(self.wire.topic_json(tree.topics[topic.id], tree), status_code=201)

    async def _patch_topic(self, request: Request) -> Response:
        """``PATCH /topics/{id}``: title, locked, settings (null clears the topic's own value), last write wins."""
        topic = self._topic_or_404(request.path_params["id"])
        body = await self._body(request)
        title = self._want(body, "title", str, optional=True)
        locked = self._want(body, "locked", bool, optional=True)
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

    async def _topic_log(self, request: Request) -> Response:
        """``GET /topics/{id}/log?limit=``: its changes, newest first, with who made each."""
        topic = self._topic_or_404(request.path_params["id"])
        limit = _int(request, "limit", 50, 1, 500)
        return JSONResponse({"entries": [{k: e[k] for k in ("at", "actor", "action", "key", "before", "after")}
                                         for e in self.store.topics.log(topic.id, limit=limit)]})

    # --- Topics: move, close, reopen, the fold-up turn (task 15) ---

    def _restart_inputs(self, conversation) -> tuple:
        """What a conversation's process starts with that a topic move can change: its agent, grants, profile."""
        resolved = self.store.topics.resolve(conversation.topic_id)
        return self._agent(conversation.topic_id), json.dumps(resolved.grants, sort_keys=True), resolved.browser_profile

    def _live_below(self, topic_id: str) -> list:
        below = set(self.store.topics.subtree(topic_id))
        return [c for c, _, _ in self.store.conversations.live() if c.topic_id in below]

    async def _move_topic(self, request: Request) -> Response:
        """``POST /topics/{id}/move``: a new parent and place; answers how many live conversations will restart
        and how many conversations below start a fresh session (moved across top-level topics, decision 14)."""
        topic = self._topic_or_404(request.path_params["id"])
        body = await self._body(request)
        parent = self._topic_or_404(self._want(body, "parent_id", str))
        before_id = self._want(body, "before_id", str, nullable=True)
        live = self._live_below(topic.id)
        before = {c.id: self._restart_inputs(c) for c in live}
        below = self.store.topics.subtree(topic.id)
        agents = {r["id"]: self._agent(r["topic_id"]) for r in self.store.db.all(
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
            self._make_folder(moved.id)
        fresh = 0
        for conversation_id, agent in agents.items():
            now = self._agent(self.store.conversations.get(conversation_id).topic_id)
            if now != agent:  # another top-level topic: as one conversation moved across, it starts over
                await self.core.runtime.clear_conversation(agent, conversation_id)
                fresh += 1
        restarts = sum(1 for c in live if self._restart_inputs(self.store.conversations.get(c.id)) != before[c.id])
        tree = self.wire.tree()
        return JSONResponse({"topic": self.wire.topic_json(tree.topics[moved.id], tree), "restarts": restarts,
                             "fresh_sessions": fresh})

    async def _close_topic(self, request: Request) -> Response:
        """``POST /topics/{id}/close``: its running turns stop first, then it and everything below close in one
        transaction; then, in the background, a fold-up turn per closed topic that had conversations."""
        topic = self._topic_or_404(request.path_params["id"])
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

    async def _reopen_topic(self, request: Request) -> Response:
        """``POST /topics/{id}/reopen``: undoes that close (what it closed opens, what it paused is re-armed)."""
        topic = self._topic_or_404(request.path_params["id"])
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
            agent = self._agent(target.id) if target is not None else None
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

    # --- Conversations: patch, move, promote, close, reopen, clear (task 16) ---

    async def _patch_conversation(self, request: Request) -> Response:
        """``PATCH /conversations/{id}``: its title (no longer provisional), its own model and its own voice model
        (null: the topic's), its pinned links (the whole list: the app unpins or reorders them), and whether it is
        ephemeral (2.32: false keeps it)."""
        conversation = self._conversation_or_404(request.path_params["id"])
        body = await self._body(request)
        title = self._want(body, "title", str, optional=True)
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
            ):
                if key not in body:
                    continue
                val = self._want(body, key, str, nullable=True)
                if val is not None:
                    try:
                        check_setting(setting, val)
                    except BadSetting as exc:
                        raise Refusal(400, "bad_request", str(exc)) from None
                setter(conversation.id, val)
            kept = False
            if "ephemeral" in body:
                ephemeral = self._want(body, "ephemeral", bool)
                self.store.conversations.set_ephemeral(conversation.id, ephemeral)
                kept = conversation.ephemeral and not ephemeral
            if "pinned_links" in body:
                links = self._want(body, "pinned_links", list)
                try:
                    self.store.conversations.set_pinned_links(conversation.id, links)
                except ValueError as exc:
                    raise Refusal(400, "bad_request", str(exc)) from None
        if kept:
            self.connector.retitle_kept(self._agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    def _target_topic(self, topic_id: Any) -> Topic:
        topic = self._topic_or_404(topic_id)
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        self._workspace_of(topic.id)
        return topic

    async def _moved_into(self, conversation, topic: Topic) -> bool:
        """Move it; whether its process restarts at the next turn (agent, grants or profile differ). Across top-
        level topics it starts a fresh session (decision 14): its messages stay, its agent's context does not."""
        before = self._restart_inputs(conversation)
        across = self._agent(conversation.topic_id) != self._agent(topic.id)
        self.store.conversations.move(conversation.id, topic.id)
        if across:
            await self.core.runtime.clear_conversation(self._agent(conversation.topic_id), conversation.id)
        return across or self._restart_inputs(self.store.conversations.get(conversation.id)) != before

    async def _move_conversation(self, request: Request) -> Response:
        """``POST /conversations/{id}/move``: to another open topic; answers whether its process restarts."""
        conversation = self._conversation_or_404(request.path_params["id"])
        topic = self._target_topic(self._want(await self._body(request), "topic_id", str))
        restart = await self._moved_into(conversation, topic)
        return JSONResponse({"conversation": self.conversation_json(conversation.id), "restart": restart})

    async def _promote(self, request: Request) -> Response:
        """``POST /conversations/{id}/promote``: a new child topic (of its topic, or of ``parent_id``) and the
        conversation moved into it, in one transaction."""
        conversation = self._conversation_or_404(request.path_params["id"])
        body = await self._body(request)
        title = self._want(body, "title", str).strip()
        if not title:
            raise Refusal(400, "bad_request", "A topic needs a title.")
        parent = self._topic_or_404(self._want(body, "parent_id", str, optional=True) or conversation.topic_id)
        if parent.state != "open":
            raise Refusal(409, "parent_closed", f"{parent.title} is closed.")
        actor = request.state.actor.name
        across = False
        with self.store.transaction():
            topic = (self.store.topics.create_top_level(title, actor=actor) if parent.parent_id is None
                     else self.store.topics.create_child(parent.id, title, actor=actor))
            across = self._agent(conversation.topic_id) != self._agent(topic.id)
            self.store.conversations.move(conversation.id, topic.id)
        if across:
            await self.core.runtime.clear_conversation(self._agent(conversation.topic_id), conversation.id)
        self._make_folder(topic.id)
        tree = self.wire.tree()
        return JSONResponse({"topic": self.wire.topic_json(tree.topics[topic.id], tree),
                             "conversation": self.conversation_json(conversation.id)}, status_code=201)

    async def _trash_conversation(self, request: Request) -> Response:
        """``POST /conversations/{id}/trash``: its running turn is interrupted first; it leaves the lists for the trash."""
        conversation = self._conversation_or_404(request.path_params["id"])
        await self.connector.interrupt(conversation.id)
        self.store.conversations.trash(conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    async def _restore_conversation(self, request: Request) -> Response:
        """``POST /conversations/{id}/restore``: out of the trash, back in the lists."""
        conversation = self._conversation_or_404(request.path_params["id"])
        topic = self.store.topics.get(conversation.topic_id)
        if topic is None or topic.state != "open":
            raise Refusal(409, "topic_closed", "Its topic is closed; reopen the topic first.")
        if conversation.trashed:
            self.store.conversations.restore(conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    def _take_message(self, conversation: Conversation) -> None:
        """A message or a call is going into *conversation*: from the trash it comes back; one its topic's close
        closed is refused (409 ``topic_closed``), as is any in a closed topic."""
        topic = self.store.topics.get(conversation.topic_id)
        if topic is None or topic.state != "open" or (conversation.closed_by is not None and not conversation.trashed):
            raise Refusal(409, "topic_closed", "Its topic is closed; reopen the topic first.")
        if conversation.trashed:
            self.store.conversations.restore(conversation.id)

    async def _clear_conversation(self, request: Request) -> Response:
        """``POST /conversations/{id}/clear``: the next turn starts a fresh session; the messages stay."""
        conversation = self._conversation_or_404(request.path_params["id"])
        await self.core.runtime.clear_conversation(self._agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    async def _compact_conversation(self, request: Request) -> Response:
        """``POST /conversations/{id}/compact`` (2.26): compact its context after any running turn
        (``AppConnector.compact``); 202 with the conversation, the outcome comes as a notice."""
        conversation = self._conversation_or_404(request.path_params["id"])
        self._take_message(conversation)
        self.connector.compact(self._agent(conversation.topic_id), conversation.id)
        return JSONResponse(self.conversation_json(conversation.id), status_code=202)

    # --- TOPIC.md ---

    def _instructions_topic(self, request: Request) -> Topic:
        topic = self._topic_or_404(request.path_params["id"])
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

    async def _instructions(self, request: Request) -> Response:
        """``GET /topics/{id}/instructions``: its ``TOPIC.md``, with an ``ETag``."""
        topic = self._instructions_topic(request)
        return self._markdown(topic_files.read_instructions(self.core.runtime.layout, topic.id))

    async def _put_instructions(self, request: Request) -> Response:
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

    async def _conversations(self, request: Request) -> Response:
        scope = request.query_params.get("scope", "live")
        if scope not in ("live", "all", "trash"):
            raise Refusal(400, "bad_request", "scope is live, all or trash.")
        limit = _int(request, "limit", CONVERSATIONS_LIMIT, 1, CONVERSATIONS_MAX)
        topic_ids = None
        if "topic" in request.query_params:
            topic = self._topic_or_404(request.query_params["topic"])
            topic_ids = self.store.topics.subtree(topic.id) if _flag(request, "subtree") else [topic.id]
        before = _cursor(request.query_params["cursor"]) if request.query_params.get("cursor") else None
        rows, more = self.store.conversations.for_topic(
            topic_ids, scope=scope, q=request.query_params.get("q") or None, before=before, limit=limit)
        last = rows[-1][0] if rows else None
        return JSONResponse({
            "conversations": self.wire.conversations_json(rows),
            "next": _encode_cursor(last.last_activity_at, last.id) if more and last is not None else None,
        })

    async def _conversation(self, request: Request) -> Response:
        return JSONResponse(self.conversation_json(request.path_params["id"]))

    async def _messages(self, request: Request) -> Response:
        conversation = self._conversation_or_404(request.path_params["id"])
        limit = _int(request, "limit", MESSAGES_LIMIT, 1, MESSAGES_MAX)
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

    async def _attachment(self, request: Request) -> Response:
        entry = self.connector.files.get(request.path_params["id"])
        if entry is None or not entry[1].is_file():
            raise Refusal(404, "not_found", "There is no such attachment.")
        attachment, path = entry
        return FileResponse(path, media_type=attachment.mime, filename=attachment.name,
                            headers={"X-Content-Type-Options": "nosniff"})

    async def _speech(self, request: Request) -> Response:
        """``GET /messages/{id}/speech`` (2.31): an agent's stored reply (its summary when it has one) spoken in its
        topic's voice, streamed as 16 kHz mono s16le while it is synthesized; ``204`` when it says nothing aloud
        (``[SILENCE]``). The watch plays a quick command's reply with it."""
        from claude_assistant import speech  # noqa: PLC0415 (the speech stack, as for QuickQuestion)
        from claude_assistant.voice_calls import VoiceUnavailable  # noqa: PLC0415
        from claude_assistant.voice import TTS_PATH, SpeechText  # noqa: PLC0415

        raw = request.path_params["id"]
        message_id = parse_message_id(raw)
        message = self.store.messages.get(message_id) if message_id is not None else None
        if message is None or self.store.conversations.shown(message.conversation_id) is None:
            raise Refusal(404, "not_found", f"There is no message {raw}.")
        if message.role != "agent":
            raise Refusal(400, "bad_request", "Only an agent's reply is spoken.")
        conversation = self.store.conversations.shown(message.conversation_id)
        try:
            url, voice = self.core.voice.speech_server(self._workspace_of(conversation.topic_id), conversation.id)
        except VoiceUnavailable as exc:
            raise Refusal(503, "voice_unavailable", str(exc)) from None
        text = message.summary or message.shown or message.said or ""
        probe = SpeechText()
        if not (probe.feed(text) + probe.finish()).strip():
            return Response(status_code=204)
        http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=3))
        tts = speech.TtsStream(http, url.rstrip("/") + TTS_PATH, voice)
        tts.feed(text)
        tts.finish()

        async def frames():
            converter = speech.FrameConverter()
            try:
                async for frame in tts:
                    yield converter.to_phone(frame)
            finally:
                result = await tts.close()
                if isinstance(result, Exception):
                    log.warning("Speech synthesis failed for message %s: %s", raw, result)
                await http.close()

        return StreamingResponse(frames(), media_type=SPEECH_MIME)

    async def _pins(self, request: Request) -> Response:
        return JSONResponse(self.wire.pins_json())

    def _pins_change(self, flipped: list[dict]) -> JSONResponse:
        """The pins and every topic and conversation whose ``pinned`` the change flipped, as they are now."""
        tree = self.wire.tree()
        topics = [self.wire.topic_json(tree.topics[p["id"]], tree) for p in flipped
                  if p["kind"] == "topic" and p["id"] in tree.topics]
        shown = self.wire.conversations_by_id([p["id"] for p in flipped if p["kind"] == "conversation"], tree)
        return JSONResponse({"pins": self.wire.pins_json(), "topics": topics, "conversations": list(shown.values())})

    def _pin(self, kind: Any, item_id: Any) -> dict:
        try:
            pin = self.store.pins.check(kind, item_id)
        except ValueError as exc:
            raise Refusal(400, "bad_request", str(exc)) from None
        if pin["kind"] == "conversation" and self.store.conversations.shown(pin["id"]) is None:
            raise Refusal(400, "bad_request", f"There is no conversation {pin['id']}.")
        return pin

    async def _put_pins(self, request: Request) -> Response:
        """``PUT /pins``: the whole list, replaced (reorder, remove); an unknown id is 400."""
        items = self._want(await self._body(request), "items", list)
        pins = [self._pin(*(i.get("kind"), i.get("id")) if isinstance(i, dict) else (None, None)) for i in items]
        return self._pins_change(self.store.pins.put(pins))

    async def _add_pin(self, request: Request) -> Response:
        """``POST /pins``: one more, last; pinning twice changes nothing."""
        body = await self._body(request)
        pin = self._pin(body.get("kind"), body.get("id"))
        return self._pins_change(self.store.pins.add(pin["kind"], pin["id"]))

    async def _remove_pin(self, request: Request) -> Response:
        return self._pins_change(self.store.pins.remove(request.path_params["kind"], request.path_params["id"]))

    async def _settings(self, request: Request) -> Response:
        return JSONResponse(self.wire.settings_json())

    async def _patch_settings(self, request: Request) -> Response:
        """``PATCH /settings``: quiet hours (null turns them off) and the escalation timings (merged per key, a
        null key back to its default), ``default_ceiling``, the loudest step of a topic whose
        chain sets none (every topic's ``resolved.ceiling`` follows it), ``pinned_models`` (2.24; null
        restores the default), which ``GET /models`` lists first and marks, and ``model_efforts`` (2.27;
        merged per model id, null clears a model's default)."""
        body = await self._body(request)
        try:
            settings = await self.core.reach_engine.update_settings(
                {k: body[k] for k in ("quiet_hours", "escalation", "default_ceiling", "pinned_models", "model_efforts") if k in body})
        except ValueError as exc:
            raise Refusal(400, "bad_request", f"{exc}.") from None
        if self.defaults["ceiling"] != settings.default_ceiling.label:
            self.defaults["ceiling"] = settings.default_ceiling.label
            self._stamp_defaults()
        return JSONResponse(self.wire.settings_json())

    # --- Search (spec section 7) ---

    async def _search(self, request: Request) -> Response:
        """``GET /search``: shown messages and notes matching ``q``.

        Every term must match; when nothing does, any term. Ranked as the
        memory search ranks: ``topic`` first, then its ancestors, then the
        rest; open topics before closed ones; Claub's own wake-ups below
        conversations with people. ``topic`` alone only ranks: ``subtree=1``
        limits to it and the topics below it, ``subtree=0`` to it alone.
        The first page starts with the matching notes (at most
        ``SEARCH_NOTES``). ``cursor`` is the ``next`` of the page before.
        """
        params = request.query_params
        q = params.get("q", "").strip()
        if not q:
            raise Refusal(400, "bad_request", "q is required.")
        kinds = set((params.get("kinds") or "message,note").split(","))
        if not kinds <= {"message", "note"}:
            raise Refusal(400, "bad_request", "kinds is any of message and note.")
        limit = _int(request, "limit", SEARCH_LIMIT, 1, SEARCH_MAX)
        try:
            offset = int(params.get("cursor") or 0)
            if offset < 0:
                raise ValueError
        except ValueError:
            raise Refusal(400, "bad_request", "That cursor is not one this server gave.") from None
        allowed = rank = None
        if "topic" in params:
            focus = self._topic_or_404(params["topic"])
            rank = [t.id for t in reversed(self.store.topics.chain(focus.id))]
            if "subtree" in params:
                allowed = self.store.topics.subtree(focus.id) if _flag(request, "subtree") else [focus.id]
        conversation_id = None
        if "conversation" in params:
            conversation_id = self._conversation_or_404(params["conversation"]).id
        terms = query_terms(q)
        hits: list[dict] = []
        for any_term in (False, True) if terms else ():
            expression = (" OR " if any_term else " AND ").join('"' + t.replace('"', '""') + '"' for t in terms)
            try:
                hits = self._hits(expression, kinds, allowed, rank or [], conversation_id)
            except sqlite3.OperationalError:  # a query the index cannot parse matches nothing
                hits = []
            if hits or len(terms) == 1:
                break
        page = hits[offset:offset + limit]
        return JSONResponse({"hits": page, "next": str(offset + limit) if len(hits) > offset + limit else None})

    def _hits(self, expression: str, kinds: set[str], allowed: list[str] | None, rank: list[str],
              conversation_id: str | None) -> list[dict]:
        hits: list[dict] = []
        if "note" in kinds and conversation_id is None:
            notes = self.store.notes.search(None, expression, limit=4 * SEARCH_NOTES, rank=rank)
            for n in [n for n in notes if allowed is None or n.topic_id in allowed][:SEARCH_NOTES]:
                hits.append({"kind": "note", "topic_id": n.topic_id, "conversation_id": None, "message_id": None,
                             "title": None, "role": None, "at": None, "path": n.path, "heading": n.heading,
                             "snippet": n.snippet})
        if "message" in kinds:
            found = self.store.messages.search(
                None, expression, scan=SEARCH_SCAN, exclude_origins=HIDDEN_KINDS, demote_origins=DEMOTED_KINDS,
                topic_ids=allowed, rank=rank, shown_only=True, conversation_id=conversation_id)
            conversations = self.store.conversations.get_many(hit.message.conversation_id for hit in found)
            for hit in found:
                m = hit.message
                c = conversations[m.conversation_id]
                topic_id, title = c.topic_id, c.title or DEFAULT_TITLE
                hits.append({"kind": "message", "topic_id": topic_id, "conversation_id": m.conversation_id,
                             "message_id": message_wire_id(m.id), "title": title, "role": m.role, "at": m.at,
                             "path": None, "heading": None, "snippet": hit.snippet})
        return hits

    # --- Reminders and schedules (spec section 7) ---

    async def _reminders(self, request: Request) -> Response:
        """``GET /reminders?state=open|all``: the open and snoozed ones, or also those touched in the last week."""
        reach = self.connector.reach
        state = request.query_params.get("state", "open")
        if state not in ("open", "all"):
            raise Refusal(400, "bad_request", "state is open or all.")
        reminders = reach.open_or_snoozed() if state == "open" else reach.recent(7)
        conversations = self.store.conversations.shown_many(r.conversation_id for r in reminders)
        shown = [r for r in reminders if r.conversation_id in conversations]
        return JSONResponse({"reminders": [self.wire.reminder_json(r) for r in shown]})

    async def _reminder_action(self, request: Request) -> Response:
        """``POST /reminders/{id}/actions``: done, snooze, skip, seen or decline (``ReachEngine.reminder_action``)."""
        body = await self._body(request)
        action, seconds = body.get("action"), body.get("seconds")
        if action not in REMINDER_ACTIONS:
            raise Refusal(400, "bad_request", f"action is one of {', '.join(REMINDER_ACTIONS)}.")
        if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0):
            raise Refusal(400, "bad_request", "seconds must be a positive number.")
        try:
            await self.core.reach_engine.reminder_action(request.path_params["id"], action, seconds)
        except KeyError:
            raise Refusal(404, "not_found", "There is no such reminder.") from None
        except ValueError as exc:
            raise Refusal(400, "bad_request", f"{exc}.") from None
        return JSONResponse(self.wire.reminder_json(self.connector.reach.get(request.path_params["id"])))

    async def _answer_secret(self, request: Request) -> Response:
        """``POST /secrets/{id}`` (2.18): the user's answer to a pending secret request (``secret_requests``).
        ``value`` null skips it. Nothing of the value is kept or logged here."""
        body = await self._body(request)
        if "value" not in body:
            raise Refusal(400, "bad_request", "value is required (null skips the request).")
        secrets = self.core.secrets
        if secrets is None:
            raise Refusal(404, "not_found", "There is no such secret request.")
        try:
            secret = secrets.answer(request.path_params["id"], body["value"])
        except SecretError as exc:
            raise Refusal(exc.status, exc.code, f"{exc.message[:1].upper()}{exc.message[1:]}.",
                          {"state": exc.state} if exc.state else None) from None
        return JSONResponse({"secret": secret})

    def _schedules_on(self) -> None:
        """``503 unavailable`` with ``schedules.enabled: false``: none fires, so none is listed or changed."""
        if not self.core.config.schedules_enabled:
            raise Refusal(503, "unavailable", "Schedules are off on this server (schedules.enabled: false).")

    async def _schedules(self, request: Request) -> Response:
        """``GET /schedules?topic=&subtree=``: the active and paused schedules, oldest first."""
        self._schedules_on()
        topic_ids = None
        if "topic" in request.query_params:
            topic = self._topic_or_404(request.query_params["topic"])
            topic_ids = self.store.topics.subtree(topic.id) if _flag(request, "subtree") else [topic.id]
        schedules = self.store.schedules.list(states=("active", "paused"), topic_ids=topic_ids)
        return JSONResponse({"schedules": self.wire.schedules_json(schedules)})

    def _schedule_or_404(self, request: Request):
        self._schedules_on()
        schedule = self.store.schedules.get(request.path_params["id"])
        if schedule is None:
            raise Refusal(404, "not_found", "There is no such schedule.")
        return schedule

    def _schedule_json(self, schedule_id: str) -> JSONResponse:
        return JSONResponse(self.wire.schedules_json([self.store.schedules.get(schedule_id)])[0])

    async def _pause_schedule(self, request: Request) -> Response:
        """``POST /schedules/{id}/pause``: it stops firing until resumed; one not active is left as it is."""
        schedule = self._schedule_or_404(request)
        if self.core.pause_schedule(schedule.id):
            log.info("Schedule %s paused by %s", schedule.id, request.state.actor.name)
        return self._schedule_json(schedule.id)

    async def _resume_schedule(self, request: Request) -> Response:
        """``POST /schedules/{id}/resume``: a paused one runs again from its next time. While its topic is
        closed it is ``409 topic_closed``: reopening the topic resumes what closing it paused."""
        schedule = self._schedule_or_404(request)
        if schedule.state == "paused":
            topic = self.store.topics.get(schedule.topic_id)
            if topic is None or topic.state != "open":
                raise Refusal(409, "topic_closed", "This schedule's topic is closed; reopen the topic first.")
            if self.core.resume_schedule(schedule.id):
                log.info("Schedule %s resumed by %s", schedule.id, request.state.actor.name)
        return self._schedule_json(schedule.id)

    async def _delete_schedule(self, request: Request) -> Response:
        """``DELETE /schedules/{id}``: 204; the feed says it is gone."""
        schedule = self._schedule_or_404(request)
        self.store.schedules.delete(schedule.id)
        log.info("Schedule %s deleted by %s", schedule.id, request.state.actor.name)
        return Response(status_code=204)

    async def _status(self, request: Request) -> Response:
        return status_response(self.core.status)

    # --- Sending once (spec section 8) ---

    @staticmethod
    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise Refusal(400, "bad_request", "The body must be JSON.") from None
        if not isinstance(body, dict):
            raise Refusal(400, "bad_request", "The body must be a JSON object.")
        return body

    @staticmethod
    def _want(body: dict, key: str, kind: type, *, optional: bool = False, nullable: bool = False) -> Any:
        if key not in body:
            if optional:
                return None
            raise Refusal(400, "bad_request", f"{key} is required.")
        value = body[key]
        if value is None and nullable:
            return None
        if isinstance(value, bool) and kind is not bool or not isinstance(value, kind):
            raise Refusal(400, "bad_request", f"{key} has the wrong type.")
        return value

    @staticmethod
    def _source(request: Request) -> str:
        """Where a user message was written, from the client's name (the fake's rule)."""
        name = request.headers.get("x-claub-client", "").split("/", 1)[0].strip()
        return "web" if name == "web" else "app"

    def _parts(self, body: dict) -> tuple[str, str, list, list[str]]:
        client_id = self._want(body, "client_id", str)
        if not client_id.strip():
            raise Refusal(400, "bad_request", "client_id is empty.")
        text = self._want(body, "text", str)
        ids = self._want(body, "attachments", list, optional=True) or []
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
        agent = self._agent(conversation.topic_id) if conversation is not None else None
        if conversation is None or agent not in self.core.runtime.labels():
            return message
        kind = "quick" if conversation.origin == "quick" else "chat"
        self._begin_send(message.client_id)
        try:
            queued, steered, turn_id = await self.connector._start_turn(
                agent, conversation.id, message.said or message.shown or "", kind=kind,
                clear_count=self.core.runtime.clear_count(conversation.id))
            log.info("Started the turn of %s, stored by a send that never finished", message.client_id)
            from claude_assistant.app_connector import Accepted  # noqa: PLC0415 (it imports this module)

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

    def _workspace_of(self, topic_id: str) -> str:
        """The agent a topic's conversation runs as (its top-level topic's)."""
        agent = self._agent(topic_id)
        if agent is None or agent not in self.core.runtime.labels():
            raise Refusal(503, "unavailable", "This topic's agent is not configured on this server.")
        return agent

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

    async def _create_conversation(self, request: Request) -> Response:
        """``POST /conversations``: 201 with the conversation, its first message and what the send did.

        ``client_id`` names both the conversation and its first message: a
        retry with the same body is 200 with the first conversation.
        """
        body = await self._body(request)
        topic_id = self._want(body, "topic_id", str)
        client_id, text, ids, _ = self._parts(body)
        mode = self._want(body, "mode", str, optional=True) or "chat"
        title = self._want(body, "title", str, optional=True)
        if mode not in ("chat", "quick"):
            raise Refusal(400, "bad_request", "mode is chat or quick.")
        prior = await self._settled(client_id)
        if prior is not None:
            return self._created_again(prior, topic_id, text, ids)
        topic = self._topic_or_404(topic_id)
        start_dir = self._start_dir(body, topic.id)  # a new conversation's: a replay answers with what was made
        model = self._model_override(body)
        effort = self._effort_override(body)
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations; send without a topic to POST /route.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        agent = self._workspace_of(topic.id)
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
                source=self._source(request))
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
        return JSONResponse({"conversation": self.conversation_json(message.conversation_id),
                             "message": self.wire.message_json(message), "disposition": message.disposition},
                            status_code=201)

    async def _prepare_topic(self, request: Request) -> Response:
        """``POST /topics/{id}/prepare`` (2.33): start the agent of the topic's next new conversation now
        (``AgentRuntime.prepare``), so that conversation's first turn does not wait for it. Nothing is stored or
        shown; the next ``POST /conversations`` (or routed or asked message) that starts a conversation in the topic
        as it is set up adopts it, and it is stopped unused at ``expires_at``. ``prepared: false`` when it was not
        (the pool has no room to spare, enough are prepared already): the client sends as usual either way."""
        topic = self._topic_or_404(request.path_params["id"])
        if topic.parent_id is None:
            raise Refusal(400, "bad_request", "The root takes no conversations.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", f"{topic.title} is closed.")
        expires_at = self.core.runtime.prepare(self._workspace_of(topic.id), topic.id)
        return JSONResponse({"prepared": expires_at is not None, "expires_at": expires_at})

    def _model_override(self, body: dict) -> str | None:
        """A new conversation's own model (2.21), checked as the ``model`` setting is; None: its topic's."""
        model = self._want(body, "model_override", str, optional=True)
        if model is not None:
            try:
                check_setting("model", model)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        return model

    def _effort_override(self, body: dict) -> str | None:
        """A new conversation's own effort level (2.23), checked as the ``effort`` setting is; None: its topic's."""
        effort = self._want(body, "effort_override", str, optional=True)
        if effort is not None:
            try:
                check_setting("effort", effort)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        return effort

    def _start_dir(self, body: dict, topic_id: str) -> str | None:
        """A new conversation's own ``start_dir``: absolute, and a directory on this server now (on its machine, not
        checked here, when topic *topic_id* is remote)."""
        start_dir = self._want(body, "start_dir", str, optional=True)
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
        return JSONResponse({"conversation": self.conversation_json(conversation.id),
                             "message": self.wire.message_json(prior), "disposition": prior.disposition or "started"})

    # --- Routing: a message sent without a topic (plan step 4, "Router instead of an Inbox") ---

    def _routed_record(self, client_id: str | None) -> dict | None:
        kept = self.store.idempotency.get(f"route:{client_id}") if client_id else None
        return kept[2] if kept else None

    def _default_topic(self) -> Topic:
        return self.store.topics.by_agent(self.core.default_agent)

    def _candidates(self) -> tuple[list[TopicCandidate], list[ConversationCandidate]]:
        tree = self.wire.tree()
        descriptions = self.core.runtime.agent_descriptions()
        topics = []
        for topic in tree.topics.values():
            if topic.parent_id is None or topic.state != "open" or self._agent(topic.id) not in self.core.runtime.labels():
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

    async def _decide(self, text: str) -> tuple[Topic, Any, str]:
        """(topic, a live conversation of it to continue or None, why). Never raises: a failure, a timeout or
        no fit is a new conversation in the default topic."""
        default = self._default_topic()
        topics, conversations = self._candidates()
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

    async def _route(self, request: Request) -> Response:
        """``POST /route``: a message with no topic, sent where the router decides; a retry is the stored answer.

        The decision is kept (``idempotency``, ``route:<client_id>``) before the
        message is stored, so a retry never routes again, and a message is never
        held: whatever the router does, it ends in a conversation.
        """
        body = await self._body(request)
        client_id, text, ids, _ = self._parts(body)
        mode = self._want(body, "mode", str, optional=True) or "chat"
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
                topic, conversation, reason = await self._decide(text)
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
        agent = self._agent(topic.id)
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
                                                    client_id=key.removeprefix("route:"), source=self._source(request),
                                                    guard=guard)
        except (StaleRoute, sqlite3.IntegrityError):
            if made is not None:
                self.store.conversations.delete_empty(made)
            raise
        return accepted, record

    def _routed_answer(self, message, record: dict, status: int) -> JSONResponse:
        return JSONResponse({"conversation": self.conversation_json(message.conversation_id),
                             "message": self.wire.message_json(message),
                             "disposition": message.disposition or "started", "routed": dict(record)},
                            status_code=status)

    async def _send(self, request: Request) -> Response:
        """``POST /conversations/{id}/messages``: 201 with the message and what the send did; a retry is 200."""
        conversation = self._conversation_or_404(request.path_params["id"])
        body = await self._body(request)
        client_id, text, ids, _ = self._parts(body)
        prior = await self._settled(client_id)
        if prior is not None:
            if (not self._same(prior, conversation.id, text, ids) or self._opened(prior)
                    or self._routed_record(prior.client_id) is not None):
                raise Refusal(409, "client_id_reused", "That client_id was used for another message.")
            return JSONResponse(self._send_answer(prior))
        agent = self._workspace_of(conversation.topic_id)
        uploads = self.connector._claimable(ids)
        if not text and not uploads:
            raise Refusal(400, "bad_request", "A message needs text or attachments.")
        self._take_message(conversation)
        kind = "quick" if conversation.origin == "quick" else "chat"
        self._begin_send(client_id)
        try:
            accepted = await self.connector._accept(agent, conversation.id, text, uploads, kind=kind,
                                                    client_id=client_id, source=self._source(request))
        except sqlite3.IntegrityError:
            prior = await self._settled(client_id)
            if prior is None:
                raise
            if not self._same(prior, conversation.id, text, ids):
                raise Refusal(409, "client_id_reused", "That client_id was used for another message.") from None
            return JSONResponse(self._send_answer(prior))
        finally:
            self._end_send(client_id)
        message = await self._admit(accepted)
        self.connector._spawn(self.connector._mark_replied(conversation.id))
        return JSONResponse(self._send_answer(message), status_code=201)

    async def _interrupt(self, request: Request) -> Response:
        """``POST /conversations/{id}/interrupt``: stop its running turn and drop its queued ones; no notice."""
        conversation = self._conversation_or_404(request.path_params["id"])
        return JSONResponse({"interrupted": await self.connector.interrupt(conversation.id)})

    # --- Reading (spec section 6) ---

    async def _read(self, request: Request) -> Response:
        """``POST /conversations/{id}/read {"through": "m_…"}``: the mark moves forward (never back)."""
        conversation = self._conversation_or_404(request.path_params["id"])
        through = parse_message_id(self._want(await self._body(request), "through", str))
        try:
            if through is None:
                raise KeyError
            moved = self.store.conversations.read(conversation.id, through)
        except KeyError:
            raise Refusal(400, "bad_request", "through names no message of this conversation.") from None
        if moved:
            self.connector._was_read(conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    async def _unread(self, request: Request) -> Response:
        """``POST /conversations/{id}/unread``: shown as unread again, from its newest agent message."""
        conversation = self._conversation_or_404(request.path_params["id"])
        self.store.conversations.unread(conversation.id)
        return JSONResponse(self.conversation_json(conversation.id))

    # --- Devices and push registration (spec section 11) ---

    def _device_json(self, device: Device) -> dict:
        return {"id": device.device_id, "kind": device.kind, "name": device.name, "client": device.client,
                "capabilities": list(device.capabilities), "actor": device.actor,
                "last_seen_at": device.last_seen_at, "push": self.connector.notifications.device_health(device)}

    async def _devices(self, request: Request) -> Response:
        """``GET /devices``: every registered device."""
        return JSONResponse({"devices": [self._device_json(d) for d in self.store.devices.all()]})

    async def _models(self, request: Request) -> Response:
        """``GET /models``: selectable models across Claub's configured CLI backends (protocol 2.22; ``pinned`` 2.24)."""
        from claude_assistant import model_catalog

        refresh = request.query_params.get("refresh") in ("1", "true", "yes")
        try:
            options = await model_catalog.get_models(force=refresh)
        except Exception:
            log.warning("GET /models failed", exc_info=True)
            options = []
        options = model_catalog.with_pins(options, self.core.reach_engine.pinned_models())
        return JSONResponse({"models": [{"value": m.value, "label": m.label, "backend": m.backend, "pinned": m.pinned}
                                       for m in options]})

    async def _put_device(self, request: Request) -> Response:
        """``PUT /devices/{id}``: register this client for pushes, or replace what it registered before."""
        device_id = request.path_params["id"]
        body = await self._body(request)
        kind = self._want(body, "kind", str)
        name = self._want(body, "name", str)
        capabilities = [c for c in self._want(body, "capabilities", list) if isinstance(c, str) and len(c) <= 64]
        if len(device_id) > MAX_DEVICE_ID or len(name) > 200 or len(capabilities) > 32:
            raise Refusal(400, "bad_request", "The device id, name or capabilities are too long.")
        if kind == "fcm":
            target = self._want(body, "token", str).strip()
            if not target or len(target) > 4096:
                raise Refusal(400, "bad_request", "token must be the device's FCM token.")
        elif kind == "webpush":
            if self.connector.webpush is None:
                raise Refusal(503, "unavailable", "This server has no Web Push.")
            try:
                target = checked_subscription(body.get("subscription"), self._origin(request))
            except ValueError as exc:
                raise Refusal(400, "bad_request", f"{exc}.") from None
        else:
            raise Refusal(400, "bad_request", "kind is fcm or webpush.")
        device = self.store.devices.register(
            device_id, kind=kind, target=target, name=name, capabilities=capabilities,
            client=request.headers.get("x-claub-client"), actor=request.state.actor.name)
        log.info("Device registered: %s (%s, %s) by %s", device_id, name, kind, device.actor)
        return JSONResponse(self._device_json(device))

    @staticmethod
    def _origin(request: Request) -> str:
        """The origin of the page that registers: the subject Web Push names to the browser's push service."""
        origin = request.headers.get("origin", "")
        if origin.startswith(("https://", "http://")) and len(origin) <= 300:
            return origin
        return "https://" + request.headers.get("host", "localhost")

    async def _delete_device(self, request: Request) -> Response:
        """``DELETE /devices/{id}``: 204 whether or not it was registered."""
        self.store.devices.remove(request.path_params["id"])
        return Response(status_code=204)

    async def _webpush_key(self, request: Request) -> Response:
        """``GET /push/webpush-key``: the key a browser subscribes with (the VAPID public key)."""
        if self.connector.webpush is None:
            raise Refusal(503, "unavailable", "This server has no Web Push.")
        return JSONResponse({"key": self.connector.webpush.public_key})

    # --- The Android app's release (2.9; app_android.py) ---

    def _app_id(self, request: Request) -> str:
        try:
            return self.android.app_id(request.query_params.get("app_id"))
        except ReleaseError as e:
            raise Refusal(e.status, e.code, e.message) from None

    async def _android_releases(self, request: Request) -> Response:
        """``GET /android/releases`` (2.30): every app's ``AndroidRelease``."""
        return JSONResponse({"releases": self.android.all()}, headers={"Cache-Control": "no-store"})

    async def _android_release(self, request: Request) -> Response:
        """``GET /android/release?app_id=``: that app's ``AndroidRelease`` (no app_id: Claub's); 404 when none was published."""
        release = self.android.current(self._app_id(request))
        if release is None:
            raise Refusal(404, "not_found", "No Android release of that app was published here.")
        return JSONResponse(release, headers={"Cache-Control": "no-store"})

    async def _android_apk(self, request: Request) -> Response:
        """``GET /android/release/apk?app_id=``: the release's APK."""
        app_id = self._app_id(request)
        if self.android.current(app_id) is None:
            raise Refusal(404, "not_found", "No Android release of that app was published here.")
        return FileResponse(self.android.apk(app_id), media_type=APK_MIME, filename=f"{app_id}.apk",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def _publish_android_release(self, request: Request) -> Response:
        """``PUT /android/release?version_code=&version_name=&app_id=&label=``: the APK as the body, with a
        ``Content-Length``. Then every device with ``app_update`` is pushed ``UpdatePush``."""
        declared = request.headers.get("content-length", "")
        if not declared.isdigit():
            raise Refusal(411, "length_required", "A release needs a Content-Length.")
        raw_code = request.query_params.get("version_code", "")
        if not raw_code.isdigit():
            raise Refusal(400, "bad_request", "version_code must be a positive integer.")
        app_id = self._app_id(request)
        try:
            release = await self.android.publish(
                request.stream(), length=int(declared), version_code=int(raw_code),
                version_name=request.query_params.get("version_name", ""), actor=request.state.actor.name,
                app_id=app_id, label=request.query_params.get("label", ""))
        except ReleaseError as e:
            raise Refusal(e.status, e.code, e.message) from None
        log.info("Android release %s %s (%s) published by %s", app_id, release["version_code"],
                 release["version_name"], release["published_by"])
        self.connector.announce_release(app_id, release["version_code"])
        return JSONResponse(release)

    def device_seen(self, device_id: str, now: float) -> None:
        """A presence frame came from *device_id*: its ``last_seen_at``, written at most once a minute."""
        if now - self._seen.get(device_id, 0.0) >= 60:
            self._seen[device_id] = now
            self.store.devices.seen(device_id, now)

    # --- Calls (spec section 9) ---

    def _call_json(self) -> dict | None:
        call = self.connector.current_call()
        return call.to_json() if call is not None else None

    async def _start_call(self, request: Request) -> Response:
        """``POST /calls``: the user calls, in a conversation or in a new ``voice`` conversation of a topic.

        201 with the call once it exists (the client then opens its audio
        socket); ``409 call_in_progress`` while the one call slot is taken
        (with the running app call in ``details.call``), except by this
        device's own call while it has no audio socket (reopening, or never
        opened): that call ends ``lost`` and this one starts. ``409 topic_closed`` /
        ``409 closed`` for a closed topic or conversation, ``503 unavailable``
        when the call cannot start, ``403 no_calls`` for a device registered
        without the ``calls`` capability.
        """
        body = await self._body(request)
        device_id = self._want(body, "device_id", str, optional=True)
        device = self.store.devices.get(device_id) if device_id else None
        if device is not None and not device.can(CALLS):
            raise Refusal(403, "no_calls", "This device cannot carry calls.")
        made = None
        if "conversation_id" in body:
            conversation = self._conversation_or_404(body["conversation_id"])
            topic = self._topic_or_404(conversation.topic_id)
        elif "topic_id" in body:
            conversation, topic = None, self._topic_or_404(body["topic_id"])
            if topic.parent_id is None:
                raise Refusal(400, "bad_request", "The root takes no calls; name a topic.")
        else:
            raise Refusal(400, "bad_request", "A call needs a conversation_id or a topic_id.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", "This topic is closed; reopen it first.")
        agent = self._workspace_of(topic.id)
        if device_id:
            await self.connector.end_stale_call(device_id)
        self._refuse_busy()
        if not (os.environ.get("CLAUB_VOICE_SERVER_URL") or "").strip():
            raise Refusal(503, "unavailable", "Voice is not set up on this server.")
        if conversation is not None:
            self._take_message(conversation)
        if conversation is None:
            made = self.connector._new_conversation(agent, "voice", "Call", topic_id=topic.id, title="Call")
        placed = await self.connector.place_call(agent, made or conversation.id, device_id)
        if isinstance(placed, str):
            if made is not None:
                self.store.conversations.delete_empty(made)
            self._refuse_busy()
            raise Refusal(503, "unavailable", placed)
        log.info("Call %s started by %s in %s", placed.call_id, request.state.actor.name, placed.conversation_id)
        return JSONResponse({"call": placed.to_json()}, status_code=201)

    def _refuse_busy(self) -> None:
        if self.core.voice.voice_busy:
            call = self._call_json()
            raise Refusal(409, "call_in_progress", "A call is already running.",
                          {"call": call} if call is not None else None)

    async def _current_call(self, request: Request) -> Response:
        """``GET /calls/current``: the call ringing or up, for a client that starts meanwhile."""
        return JSONResponse({"call": self._call_json()})

    async def _decline_call(self, request: Request) -> Response:
        """``POST /calls/{id}/decline``: 204; a call already answered on another device is left alone."""
        call = self.connector._calls.get(request.path_params["id"])
        if call is None:
            raise Refusal(404, "not_found", "There is no such call, or it is over.")
        if call.decline():
            log.info("Call %s declined by %s", call.call_id, request.state.actor.name)
        return Response(status_code=204)

    async def _authorized_socket(self, websocket: WebSocket) -> Actor | None:
        """Authorise a socket's upgrade as ``/events`` does: its caller, or None once a refusal is sent as the
        HTTP error."""
        headers: Any = websocket.headers
        token = websocket.query_params.get("access_token")
        if self.auth.mode == "token" and token and "authorization" not in headers:
            headers = {**dict(headers), "authorization": f"Bearer {token}"}
        try:
            return await self.authorize(headers)
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return None

    async def _call_audio_socket(self, websocket: WebSocket) -> None:
        """``WS /calls/{id}/audio``: opening it answers the call; 20 ms frames of 16 kHz mono PCM both ways,
        ``hangup`` up, ``connected`` and ``ended`` down. Reopening it replaces the socket of an answered call
        (``AppConnector.serve_call_audio``). ``404`` unknown or over."""
        if await self._authorized_socket(websocket):
            await self.connector.serve_call_audio(websocket, websocket.path_params["id"])

    # --- The quick question (spec section 10) ---

    async def _ask_socket(self, websocket: WebSocket) -> None:
        """``WS /ask?topic=`` or ``?conversation=`` or neither (the question is routed): see ``QuickQuestion``."""
        from claude_assistant.app_connector import QuickQuestion  # noqa: PLC0415 (it imports this module)

        if not await self._authorized_socket(websocket):
            return
        params = websocket.query_params
        try:
            conversation = topic = None
            if "conversation" in params:
                conversation = self._conversation_or_404(params["conversation"])
                self._take_message(conversation)
                topic = self._topic_or_404(conversation.topic_id)
            elif "topic" in params:
                topic = self._topic_or_404(params["topic"])
                if topic.parent_id is None:
                    raise Refusal(400, "bad_request", "The root takes no questions; leave topic out to route it.")
            if topic is not None and topic.state != "open":
                raise Refusal(409, "topic_closed", "This topic is closed; reopen it first.")
            agent = self._workspace_of(topic.id) if topic is not None else None
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return
        await websocket.accept()
        question = QuickQuestion(
            self.connector, websocket, self, agent=agent, topic_id=topic.id if topic is not None else None,
            conversation_id=conversation.id if conversation is not None else None)
        try:
            await question.run()
        except Exception:
            log.exception("Quick question failed")
        finally:
            question.abandon()

    async def _dictate_socket(self, websocket: WebSocket) -> None:
        """``WS /dictate[?dictation=<id>]``: speech in, its transcript out, nothing stored; see ``dictation``."""
        from claude_assistant import dictation  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        actor = await self._authorized_socket(websocket)
        if actor is None:
            return
        dictation_id = websocket.query_params.get("dictation")
        if not dictation.valid_id(dictation_id):
            await websocket.send_denial_response(
                Refusal(400, "invalid", "dictation: 1 to 64 letters, digits, '-' or '_'.").response())
            return
        await websocket.accept()
        url = dictation.stt_url()
        if url is None:
            log.error("Dictation refused: %s is not set", dictation.STT_ENV)
            with contextlib.suppress(Exception):
                await websocket.send_text(json.dumps({"type": "ended", "reason": "error"}))
                await websocket.close()
            return
        try:
            await self._dictations.serve(websocket, f"{actor.kind}:{actor.name}", dictation_id, url,
                                         self._dictation_words)
        except Exception:
            log.exception("Dictation failed")

    def _dictation_words(self) -> str:
        """Whisper's words to expect: claub.yaml's ``dictation_words``, then the open topics' titles."""
        from claude_assistant.dictation import vocabulary  # noqa: PLC0415

        titles = [t.title for t in self.store.topics.all() if t.state == "open"]
        return vocabulary([*self.core.config.dictation_words, *titles])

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

    # --- The feed (spec section 5) ---

    async def _changes(self, request: Request) -> Response:
        """``GET /changes?after=&limit=``: items after the cursor, in increasing seq; 410 when it cannot be served."""
        after = _int(request, "after", 0)
        limit = _int(request, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
        try:
            page = self.store.feed.items(after, limit)
        except ResyncRequired:
            raise Refusal(410, "resync_required", "This cursor cannot be served; bootstrap with GET /sync.") from None
        return JSONResponse({"items": self.wire.feed_items(page.rows), "seq": page.seq, "more": page.more})

    async def _events_socket(self, websocket: WebSocket) -> None:
        """``GET /events?after=``: authorised on the upgrade (a refusal is the HTTP error), then ``EventsSocket``.

        In token mode (the conformance server) a page may send the bearer as ``?access_token=``, since a
        browser's WebSocket cannot set headers; in production the Access cookie makes Cloudflare add its header.
        """
        if not await self._authorized_socket(websocket):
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
        await EventsSocket(self, websocket, after).run()

    async def _upload(self, request: Request) -> Response:
        """``POST /uploads``: one ``file`` part, ``Content-Length``, 20 MiB."""
        return await self.connector._upload(request)

