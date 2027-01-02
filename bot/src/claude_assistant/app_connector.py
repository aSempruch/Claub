"""Claub's app connector: the Connector the core reaches the app through, and the server protocol v2 runs on.

The wire protocol is protocol v2 (``protocol/v2/schema.json``; ``app_v2``
serves its routes on this connector's server, the web app's files after
them). A conversation is the app's when it has an ``app`` connector link,
which names it by its core id; the connector owns exactly those
(``ClaubCore.owner``).

A message from the app is stored, as one row with what the app shows and
what the agent is told; its turn runs in the background through
``ClaubCore.run_conversation_turn``, like a Discord chat message, and the
reply's recorded message gets the text the app shows. Every stored agent
message goes to ``notifications``, which decides who is pushed.

A turn's tool calls and narration are live ``activity`` frames on v2's
``/events`` (``app_activity.LiveTurn``); when the turn ends they are kept as
one ``activity`` notice before the reply.

App calls (``POST /calls`` and the agent's reminder calls) run through
``VoiceCalls.join_voice`` like Discord voice, so they share its one call slot;
their audio is the ``/calls/{call_id}/audio`` socket (see ``app_voice``).

A quick question (the ``/ask`` socket, ``QuickQuestion``) is heard through
``speech.SttStream``, run as an ordinary text turn, and its reply spoken back
through ``speech.TtsStream`` while it is written.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import mimetypes
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path

import aiohttp
import uvicorn
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request as HttpRequest
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from claude_assistant import speech
from claude_assistant.access import AccessVerifier, AppAuth
from claude_assistant.agent_process import AuthenticationError
from claude_assistant.agent_runtime import Cleared
from claude_assistant.app_activity import LiveTurn
from claude_assistant.app_files import AppFiles
from claude_assistant.app_v2 import AppV2
from claude_assistant.app_voice import AppCallEndpoint
from claude_assistant.app_wire import LIMITS, BadRequest, error, message_wire_id
from claude_assistant.attachments import SavedFile, footer_for, prune_attachments, sanitize_filename
from claude_assistant.claub_core import ClaubCore
from claude_assistant.connector import Notice, Request, TurnOutcome, VoiceCall
from claude_assistant.file_sender import extract_files
from claude_assistant.idle_compaction import Compacted
from claude_assistant.notifications import Notifications, failing_notice
from claude_assistant.providers import authentication_message
from claude_assistant.push import PushSender
from claude_assistant.reach import ReachStore, Reminder
from claude_assistant.reply_summary import split_summary
from claude_assistant.speech import FrameConverter, MarkerFilter, SttStream, TtsStream, paced
from claude_assistant.store import Store
from claude_assistant.store.messages import Message
from claude_assistant.features import Titles
from claude_assistant.thread_titles import generate_title, provisional_title
from claude_assistant.turn_events import TextDelta, TurnEvent
from claude_assistant.web_files import WebFiles
from claude_assistant.voice import MAX_UTTERANCE_BYTES, STT_PATH, TTS_PATH, CallNotAnswered
from claude_assistant.voice_calls import VoiceUnavailable

log = logging.getLogger(__name__)

# The limits clients are told (``app_wire.LIMITS``); beyond them, 413. The agent gets a message's files as
# paths, not inlined, so the per-message ones only stop a runaway client.
MAX_UPLOAD_BYTES = LIMITS["upload_bytes"]
MAX_MESSAGE_BYTES = LIMITS["message_bytes"]
MAX_MESSAGE_FILES = LIMITS["message_files"]
# Uploads no message claimed within a week are swept at startup. A message the server refused waits on the
# phone for a retry that names its uploads, so they have to outlive a restart.
ORPHAN_UPLOAD_AGE_S = 7 * 86400
# Added to a quick question: the app reads the reply aloud.
SPOKEN_SUFFIX = "\n\nThe user is listening: answer in one to three plain spoken sentences first."
# The repo's assets/avatars, copied into the image beside bot/ (/app/assets/avatars). A topic whose avatar
# names one of these files by its file name gets it from GET /topics/{id}/avatar, so the app shows it without
# any public host (the repo is private).
DEFAULT_AVATARS_DIR = Path(__file__).resolve().parents[3] / "assets" / "avatars"
# The origins an app conversation the core starts may have; any other kind of turn opens a ``chat`` one.
ORIGINS = ("chat", "quick", "schedule", "heartbeat", "voice", "reminder")

# Longest the background push for one message may take.
PUSH_TIMEOUT_S = 10
# How long close() lets pushes under way finish before cancelling them.
PUSH_GRACE_S = 2.0
# The title of the conversation a notice opens when an agent has none and the instance has no Discord.
NOTICE_CONVERSATION_TITLE = "Claub"
# How often each WebSocket is pinged, and how long its pong may take.
WS_PING_S = 5.0
# How long close() lets uvicorn shut down on its own before cancelling it.
SERVER_EXIT_GRACE_S = 2.0
# Reply markers the agent writes for Discord, never shown in the app.
_REPLY_MARKERS = ("[NO_POST]", "[SILENCE]")
# The opening prompt of a call the user starts from the app (POST /calls).
USER_CALL_PROMPT = "[The user started a voice call from the app]"


@dataclass(frozen=True)
class Accepted:
    """A user's message, stored, and what its send did: queued, steered into the running turn, and the turn
    that answers it (``turns.id``; None for a steered one)."""

    message: Message
    queued: bool
    steered: bool
    turn_id: int | None


def _clean(text: str) -> str:
    for marker in _REPLY_MARKERS:
        text = text.replace(marker, "")
    return text.strip()


class AppConnector:
    """Claub's app connector: the server protocol v2 runs on, and the core's Connector for the app's conversations."""

    name = "app"
    serves_as_home = False    # home only on an instance with nothing else
    has_voice_channel = False
    rings_user = True         # an agent's call rings the user's phone
    keeps_reminders = True    # a reach_user message is a reminder that escalates (``deliver_reach``)

    def __init__(
        self, core: ClaubCore, *, port: int, reach: ReachStore, push: PushSender, files_dir: Path,
        avatars_dir: Path = DEFAULT_AVATARS_DIR,
        v2_auth: AppAuth | None = None, min_clients: dict[str, int] | None = None, host: str = "0.0.0.0",
        router: object = None, webpush: object = None,
    ) -> None:
        self.core = core
        self.port = port
        self.reach = reach
        self.files = AppFiles(core.runtime.store, files_dir)
        # The push senders by device kind: FCM (``NoPush`` when it is not configured), and Web Push when the
        # instance has its key. ``push`` is the FCM one.
        self._senders: dict[str, PushSender] = {"fcm": push}
        if webpush is not None:
            self._senders["webpush"] = webpush
        self._avatars_dir = avatars_dir
        self._tasks: set[asyncio.Task] = set()
        self._pushes: set[asyncio.Task] = set()  # background pushes (messages, withdrawals), also in _tasks
        # The turn running in each conversation (its token), set once it has the agent.
        self._running: dict[str, object] = {}
        # Turns an interrupt ended: each ends as done, without a failure notice.
        self._stopped: set[object] = set()
        # Calls still ringing or up, by call ID; a call leaves when it ends.
        self._calls: dict[str, AppCallEndpoint] = {}
        # Calls whose phones were rung and not yet told to stop.
        self._ringing: set[str] = set()
        # Quick questions whose /ask socket is still open: the user hears the reply, so it is not pushed.
        self._asking: set[str] = set()
        self._server: uvicorn.Server | None = None
        # Set once run's uvicorn server has returned, so close() can wait for it.
        self._served = asyncio.Event()
        self.host = host
        # Protocol v2; without ``app.access`` it refuses every request.
        self.v2 = AppV2(self, v2_auth, min_clients=min_clients, router=router)
        # Every push (who is told what: ``notifications``).
        self.notifications = Notifications(
            core.runtime.store, self.v2.wire, reach, self._senders, on_failing=self._push_started_failing,
            is_private=core.runtime.is_private)
        self.app = Starlette(routes=self._routes())

    @property
    def store(self) -> Store:
        return self.core.runtime.store

    @property
    def push(self) -> PushSender:
        """The FCM sender."""
        return self._senders["fcm"]

    @push.setter
    def push(self, sender: PushSender) -> None:
        self._senders["fcm"] = sender

    @property
    def webpush(self) -> PushSender | None:
        """The Web Push sender, when this instance has one."""
        return self._senders.get("webpush")

    # --- Connector ---

    def reachable(self, agent: str) -> bool:
        return agent in self.core.runtime.known

    def outreach_ready(self) -> bool:
        """A phone that can ring is registered and FCM is configured and not failing (``Notifications.ready``).

        A browser alone does not count. After ``notifications.FAILURE_LIMIT`` FCM errors
        in a row outreach falls back to Discord until a push succeeds again.
        """
        return self.notifications.ready()

    async def run_request(
        self, agent: str, request: Request, *, conversation_id: str | None = None,
        on_conversation: Callable[[str], None] | None = None,
    ) -> str | None:
        """Show a request the user did not type, run it, store the reply; as Discord's ``run_request``.

        A voice request is shown as the user's message. Returns the reply,
        or None when the turn failed (the notice is stored), was dropped or
        steered into the running turn.
        """
        if conversation_id is not None:
            if not await self.has_conversation(agent, conversation_id):
                raise ValueError(
                    f"thread {conversation_id} is not one of {agent}'s conversations; leave "
                    "thread_id out to start a new conversation"
                )
        else:
            conversation_id = self._new_conversation(
                agent, request.kind if request.kind in ORIGINS else "chat", request.title_source or request.shown,
            )
        self._store(conversation_id, "user", request.shown, said=request.said, kind=request.kind)
        if on_conversation is not None:
            on_conversation(conversation_id)
        outcome = await self._turn(
            agent, conversation_id, request.prompt, kind=request.kind, said=request.said,
            label=request.label, steerable=request.steerable,
        )
        return outcome.raw if outcome.status == "replied" else None

    async def post_new_conversation(
        self, agent: str, conversation_id: str, text: str, *, kind: str, title_source: str,
        reminder_id: str | None = None, message_id: int | None = None,
    ) -> str | None:
        """Make the conversation of a turn Claub started itself the app's, post *text* in it, return it.

        It is titled from *title_source* in the background.
        """
        self._new_conversation(agent, kind if kind in ORIGINS else "chat", title_source, conversation_id=conversation_id)
        clean, files = extract_files(text, self.core.runtime.layout.agent_file_roots(agent))
        await self._store_reply(agent, conversation_id, clean, files, reminder_id=reminder_id, message_id=message_id)
        return conversation_id

    async def post(
        self, agent: str, conversation_id: str, text: str, *, reminder_id: str | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Store *text* as the agent's message in an existing conversation; False when there is none."""
        if not await self.has_conversation(agent, conversation_id):
            return False
        clean, files = extract_files(text, self.core.runtime.layout.agent_file_roots(agent))
        await self._store_reply(agent, conversation_id, clean, files, reminder_id=reminder_id, message_id=message_id)
        return True

    def live_turn(self, conversation_id: str) -> LiveTurn | None:
        """The conversation's running turn as its sockets see it, if one is running."""
        return self.v2.live_turns.get(conversation_id)

    @contextlib.asynccontextmanager
    async def showing_turn(self, agent: str, conversation_id: str, turn_id: int | None):
        """Show a turn the agent's process began on its own as a live turn, like ``_turn``'s: its items and reply
        stream to the sockets, Stop stops it, and its activity is kept before ``post`` stores its reply."""
        if not await self.has_conversation(agent, conversation_id):
            yield None
            return
        token = object()
        live = LiveTurn(self.v2.events, conversation_id, self._topic_folder(conversation_id))
        live.turn(turn_id)
        self._running[conversation_id] = token
        self.v2.live_turns[conversation_id] = live
        try:
            yield live.show
        finally:
            self._keep_activity(conversation_id, live, replied=token not in self._stopped)
            self._stopped.discard(token)
            if self._running.get(conversation_id) is token:
                del self._running[conversation_id]
            if self.v2.live_turns.get(conversation_id) is live:
                del self.v2.live_turns[conversation_id]

    async def note(self, agent: str, conversation_id: str, notice: Notice) -> bool:
        """Store Claub's own *notice* in an existing conversation; False when there is none.

        A ``failure`` is pushed (it needs Alan); a ``note`` is only stored.
        """
        if not await self.has_conversation(agent, conversation_id):
            return False
        message = self._store(conversation_id, "notice", notice.text.strip(), notice=notice.kind)
        self._push_in_background(message)  # only a failure is a notification (``notifications``)
        return True

    def show_secret(self, conversation_id: str, request: str, label: str) -> Message | None:
        """Store a ``secret`` notice carrying *request* (``secret_requests``) in an app conversation and push it as
        needing Alan; None when *conversation_id* is not the app's."""
        if self.store.conversations.external_id(conversation_id, self.name) is None:
            return None
        message = self._store(conversation_id, "notice", f"🔒 Asks for: {label}", notice="secret", secret=request)
        self._push_in_background(message, alert=True)
        return message

    async def has_conversation(self, agent: str, conversation_id: str) -> bool:
        """Whether *conversation_id* is the app's and *agent*'s."""
        if self.store.conversations.external_id(conversation_id, self.name) is None:
            return False
        conversation = self.store.conversations.get(conversation_id)
        return conversation is not None and self.store.topics.agent_of(conversation.topic_id) == agent

    def _notice_conversation(self, agent: str) -> str | None:
        """The conversation a notice for *agent* goes in: its latest open app conversation.

        When it has none, a new one when the app is ``home`` (an instance
        without Discord: nothing else would show the notice), else none and
        the notice is dropped.
        """
        topic = self.store.topics.by_agent(agent)
        latest = self.store.conversations.linked_to(
            self.name, topic_ids=self.store.topics.subtree(topic.id), limit=1, include_closed=False,
        ) if topic is not None else []
        if latest:
            return latest[0][0].id
        if self.core.home is not self:
            log.info("No app conversation for %s to show a notice in", agent)
            return None
        return self._new_conversation(agent, "chat", "", title=NOTICE_CONVERSATION_TITLE)

    async def notify(self, agent: str, text: str, *, failure: bool = True) -> None:
        """Store *text* as a ``failure`` notice (a scheduled task failed, say) for *agent*, or a ``note`` (a schedule
        was created) with ``failure=False``, and push it.

        The core sends these here only when the app is ``home`` (an instance without Discord).
        """
        conversation_id = self._notice_conversation(agent)
        if conversation_id is not None:
            self._push_in_background(self._store(conversation_id, "notice", text, notice="failure" if failure else "note"))

    async def alert(self, agent: str, text: str) -> None:
        """A notice about Claub itself for *agent* (``_notice_conversation``).

        It is pushed, except during quiet hours, when it is only stored.
        """
        conversation_id = self._notice_conversation(agent)
        if conversation_id is None:
            return
        message = self._store(conversation_id, "notice", text, notice="note")
        if self.core.config.quiet_hours.contains(datetime.now().astimezone()):
            log.info("Alert for %s stored without a push: quiet hours", agent)
            return
        self._push_in_background(message, alert=True)

    async def prepare_voice_call(
        self, agent: str, initial_prompt: str, *, conversation_id: str | None = None, outgoing: bool = False,
        reminder_id: str | None = None,
    ) -> VoiceCall | str:
        """A new app call, ringing until a client opens its audio socket.

        It is in *conversation_id* when that is the app's (the conversation
        ``POST /calls`` named, a reminder's), else in the agent's most
        recently active app conversation, else in a new ``voice``
        conversation. *outgoing* says the user started it (nothing rings);
        *reminder_id* is the reminder it rings for. The call rings for
        ``settings.escalation.ring_s``. ``ring`` pushes it to the devices;
        ``abandon`` ends it with ``error`` when the session could not start.
        """
        conversations = self.store.conversations
        if conversation_id is None or conversations.external_id(conversation_id, self.name) is None:
            current = self.core.runtime.last_active(agent, self.name)
            if current is not None and await self.has_conversation(agent, current):
                conversation_id = current
            else:
                conversation_id = self._new_conversation(agent, "voice", initial_prompt)
        topic = self.core.runtime.conversation_topic(agent, conversation_id)
        endpoint = AppCallEndpoint(
            "call_" + uuid.uuid4().hex[:12], self.reach.settings().escalation.ring_s,
            agent=agent, conversation_id=conversation_id, direction="outgoing" if outgoing else "incoming",
            on_state=self._call_changed, topic_id=topic.id, title=topic.title, reminder_id=reminder_id,
        )
        self._calls[endpoint.call_id] = endpoint
        self._call_frame(endpoint)
        log.info("App call %s prepared for %s in %s", endpoint.call_id, agent, conversation_id)
        return VoiceCall(
            endpoint, conversation_id, ring=partial(self._ring, endpoint),
            abandon=partial(endpoint.end, "error"), declined=endpoint.declined,
        )

    def current_call(self) -> AppCallEndpoint | None:
        """The app call that is ringing or up, if there is one (there is one call slot)."""
        return next((c for c in self._calls.values() if c.state != "ended"), None)

    def _call_frame(self, endpoint: AppCallEndpoint) -> None:
        """The ``call`` frame: the call as it is now, to every ``/events`` socket."""
        self.v2.events.ephemeral({"type": "call", "call": endpoint.to_json()})

    async def _ring(self, endpoint: AppCallEndpoint) -> None:
        """The call rings on every phone (``Notifications.call_ringing``). A failed push is logged, and the
        call goes unanswered."""
        self._ringing.add(endpoint.call_id)
        try:
            await asyncio.wait_for(self.notifications.call_ringing(endpoint.to_json()), PUSH_TIMEOUT_S)
        except Exception:
            log.warning("Could not push call %s for %s", endpoint.call_id, endpoint.agent, exc_info=True)

    def _call_changed(self, endpoint: AppCallEndpoint, state: str) -> None:
        """Answered or over: the other devices stop ringing. Over: the call is forgotten, its voice session
        ends, and one that connected leaves a ``call`` notice in its conversation."""
        if state in ("answered", "ended") and endpoint.call_id in self._ringing:
            self._ringing.discard(endpoint.call_id)
            self._spawn(self._stop_ringing(endpoint.call_id))
        if state in ("connected", "ended"):
            self._call_frame(endpoint)
        if state == "ended":
            self._calls.pop(endpoint.call_id, None)
            log.info("App call %s for %s ended: %s", endpoint.call_id, endpoint.agent, endpoint.reason)
            session = self.core.voice.voice_session
            if session is not None and session.endpoint is endpoint:
                self._spawn(self.core.voice.finish_voice(session))
            if endpoint.connected_at is not None:
                minutes = max(1, round((time.time() - endpoint.connected_at) / 60))
                try:
                    self._store(endpoint.conversation_id, "notice", f"Call, {minutes} min", notice="call")
                except Exception:
                    log.exception("Could not note call %s in its conversation", endpoint.call_id)
                self.title_call(endpoint.agent, endpoint.conversation_id)

    async def _stop_ringing(self, call_id: str) -> None:
        try:
            await asyncio.wait_for(self.notifications.call_over(call_id), PUSH_TIMEOUT_S)
        except Exception:
            log.warning("Could not push the end of ringing for call %s", call_id, exc_info=True)

    async def deliver_reach(self, agent: str, reminder: Reminder) -> None:
        """Push an open reminder at the step it is shown at, or withdraw one that was acted on.

        ``ReachEngine`` calls this under its reach lock, so it never calls back
        into ``ReachEngine.reminder_action`` (that lock is not re-entrant).
        """
        await self.notifications.reminder(reminder)

    async def wait_until_connected(self) -> None:
        """At once: the app stores and pushes a notice without connecting to anything first."""

    def connected(self) -> bool:
        """The API server is listening (for ``/status``)."""
        return self._server is not None and self._server.started and not self._served.is_set()

    # --- Lifecycle ---

    async def run(self) -> None:
        """Sweep abandoned uploads, then serve the API (on all interfaces unless *host* says otherwise) until ``close``."""
        await asyncio.to_thread(self.files.sweep_orphans, max_age_s=ORPHAN_UPLOAD_AGE_S)
        if isinstance(self.v2.auth.verifier, AccessVerifier):  # Authentik's has no keys to fetch
            self._spawn(self.v2.auth.verifier.refresh())  # the Access keys, so /status shows their health early
            self._spawn(self.v2.auth.verifier.refresh_forever())
        self._spawn(self.v2.sweep_forever())
        self._server = uvicorn.Server(
            # Pinged every WS_PING_S and dropped after WS_PING_S without a pong: a call's socket that died
            # without a close (a phone that changed networks) is noticed within seconds, not 40.
            uvicorn.Config(self.app, host=self.host, port=self.port, log_level="warning",
                           ws_ping_interval=WS_PING_S, ws_ping_timeout=WS_PING_S)
        )
        log.info("Starting the app API on %s:%d", self.host, self.port)
        self._spawn(self._log_listening())
        try:
            with contextlib.suppress(asyncio.CancelledError):
                await self._server.serve()
        finally:
            self._served.set()

    async def _log_listening(self) -> None:
        """Log ``App connector ready`` once the API serves: the line a deploy waits for on an instance
        without Discord (as ``Discord connected`` with it)."""
        while self._server is not None and not self._server.started:
            if self._served.is_set():
                return
            await asyncio.sleep(0.1)
        log.info("App connector ready on %s:%d", self.host, self.port)

    async def close(self) -> None:
        """Stop serving, let pushes under way land, then cancel background work.

        uvicorn gets ``SERVER_EXIT_GRACE_S`` to shut down on its own (its
        lifespan ends cleanly instead of printing a CancelledError); after
        that the core cancels ``run``.
        """
        if self._server is not None:
            self._server.should_exit = True
        # Pushes already under way get a moment to land; a cancelled one is logged.
        pushes = [t for t in self._pushes if not t.done()]
        if pushes:
            await asyncio.wait(pushes, timeout=PUSH_GRACE_S)
        await self.notifications.close()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None and not self._served.is_set():
            try:
                await asyncio.wait_for(self._served.wait(), SERVER_EXIT_GRACE_S)
            except asyncio.TimeoutError:
                log.warning("The app API did not stop within %.0f s; cancelling it", SERVER_EXIT_GRACE_S)

    # --- Storing and pushing ---

    def _push_started_failing(self, kind: str) -> None:
        """A push service began failing: one notice (``ClaubCore.notify``) for the default agent. The next
        success ends the streak, so a later one notifies again."""
        self._spawn(self.core.notify(self.core.default_agent, failing_notice(kind)))

    def _push_in_background(self, message: Message, *, alert: bool = False) -> None:
        """Notify of *message* without making its turn wait for a push service."""
        task = self._spawn(self._push_message(message, alert=alert))
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    def announce_release(self, app_id: str, version_code: int) -> None:
        """A new Android release: the devices that install them are pushed, without making the publish wait."""
        task = self._spawn(self.notifications.released(app_id, version_code))
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    def _was_read(self, conversation_id: str) -> None:
        """The conversation's read mark moved: what was pushed for it is withdrawn from the other devices."""
        task = self._spawn(self.notifications.read(conversation_id))
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self._log_failure)
        return task

    @staticmethod
    def _log_failure(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("App background task failed", exc_info=task.exception())

    def _new_conversation(
        self, agent: str, kind: str, title_source: str, *, conversation_id: str | None = None,
        topic_id: str | None = None, title: str | None = None, start_dir: str | None = None,
        model_override: str | None = None, effort_override: str | None = None, adopt: bool = False,
        title_later: bool = False,
    ) -> str:
        """A new app conversation under a provisional title; returns its id.

        It is *conversation_id* when given (a conversation the core started),
        else a new core conversation, in *topic_id* (default the agent's
        topic). Its real title follows in the background, unless *title* is
        given (``POST /conversations``), starting in *start_dir* and on
        *model_override* / *effort_override* when given. With *adopt* (a
        person's new conversation) it takes the agent prepared for its topic
        (``AgentRuntime.prepare``), unless it starts in a directory or on a
        model or effort of its own, which that process was not started with.
        With *title_later*, *title* is provisional and is not replaced here: a
        call's conversation is named when the call ends (``title_call``).
        """
        store = self.store
        shown = title or provisional_title(title_source)
        provisional = title is None or title_later
        with store.transaction():
            if conversation_id is None:
                topic_id = topic_id or store.topics.id_of(agent)
                plain = start_dir is None and model_override is None and effort_override is None
                conversation_id = store.conversations.create(
                    topic_id, kind, link=(self.name, None),
                    title=shown, title_provisional=provisional, start_dir=start_dir,
                    conversation_id=self.core.runtime.claim_prepared(agent, topic_id) if adopt and plain else None,
                ).id
                if model_override is not None:
                    store.conversations.set_model_override(conversation_id, model_override)
                if effort_override is not None:
                    store.conversations.set_effort_override(conversation_id, effort_override)
            else:
                store.conversations.link(conversation_id, self.name, conversation_id)
                store.conversations.set_title(conversation_id, shown, provisional=True)
        if title is None:
            self._spawn(self._retitle(agent, conversation_id, title_source))
        return conversation_id

    def title_call(self, agent: str, conversation_id: str) -> None:
        """A call ended: its conversation, still under its provisional "Call", is named from everything said
        in it. The whole call, so a false start that opened it does not name it."""
        conversation = self.store.conversations.get(conversation_id)
        if conversation is None or not conversation.title_provisional:
            return
        lines = [f"{'User' if m.role == 'user' else 'Agent'}: {m.said.strip()}"
                 for m in self.store.messages.said_in(conversation_id) if m.role in ("user", "agent") and m.said.strip()]
        if lines:
            self._spawn(self._retitle(agent, conversation_id, "\n\n".join(lines)))

    async def _retitle(self, agent: str, conversation_id: str, title_source: str) -> None:
        if self.core.feature(Titles) is None:
            return  # titles.enabled: false keeps the provisional title, with no model call
        conversation = self.store.conversations.get(conversation_id)
        if conversation is not None and conversation.ephemeral:
            return  # an ephemeral one keeps its first words as its title; Keep titles it (``retitle_kept``)
        if self.core.runtime.is_private(conversation_id):
            return  # a private machine's text never goes to the one-shot (cloud) model; its backend may name it
        title = await generate_title(title_source, self.core.small_model_for(agent, conversation_id),
                                    self.core.config.providers)
        if title:
            self.core.runtime.set_title(agent, conversation_id, title)

    def retitle_kept(self, agent: str | None, conversation_id: str) -> None:
        """An ephemeral conversation was kept: one still under its provisional title gets a real one, from its
        first message, as a new conversation does."""
        conversation = self.store.conversations.get(conversation_id)
        first = self.store.messages.first_shown(conversation_id)
        if agent is None or conversation is None or not conversation.title_provisional or first is None:
            return
        source = first.shown or " ".join(a.name for a in first.attachments)
        if source.strip():
            self._spawn(self._retitle(agent, conversation_id, source))

    def _store(self, conversation_id: str, role: str, text: str, attachments: list[str] = (),
               reminder_id: str | None = None, *, said: str | None = None, kind: str | None = None,
               client_id: str | None = None, source: str | None = None, notice: str | None = None,
               activity: str | None = None, turn_id: int | None = None, summary: str | None = None,
               secret: str | None = None) -> Message:
        """Store a message the app shows, with what the agent is told (*said*) in the same row.

        Claims its attachments in the same transaction. ``KeyError`` for an
        unknown attachment; ``sqlite3.IntegrityError`` for a *client_id*
        another message has.
        """
        conversation = self.store.conversations.get(conversation_id)
        if conversation is None:
            raise KeyError(f"unknown conversation {conversation_id!r}")
        return self.store.messages.record(
            conversation_id, role, kind or conversation.origin, shown=text, said=said, reminder_id=reminder_id,
            attachments=list(attachments), client_id=client_id, source=source, notice=notice, activity=activity,
            turn_id=turn_id, summary=summary, secret=secret,
        )

    async def _store_reply(
        self, agent: str, conversation_id: str, text: str, files: list[Path] | tuple[Path, ...],
        *, reminder_id: str | None = None, message_id: int | None = None,
    ) -> Message | None:
        """Show the agent's message with its files attached, and push it.

        With *message_id* (the reply as its turn recorded it) the shown text
        is added to that message; otherwise it is a message of its own. The
        message carrying a reminder is not pushed as a message: the
        reminder's own push shows it. Nothing is shown for an empty reply
        without files.
        """
        summary, text = split_summary(_clean(text))
        attachment_ids = []
        for path in files:
            try:
                mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                attachment_ids.append((await asyncio.to_thread(self.files.add, path.name, mime, path)).id)
            except (OSError, ValueError):
                log.exception("Could not attach %s to %s's reply", path, agent)
        if not text and not attachment_ids:
            log.warning("Agent %s returned an empty reply", agent)
            return None
        if message_id is not None:
            message = self.store.messages.show(
                message_id, text, attachments=attachment_ids, reminder_id=reminder_id, summary=summary)
        else:
            message = self._store(conversation_id, "agent", text, attachment_ids, reminder_id, summary=summary)
        if conversation_id not in self._asking:
            # In the background: the turn's end must not wait for a push service. Who is pushed, if anyone
            # (not a device showing it, nobody while Alan is active on it), is ``notifications``' call.
            self._push_in_background(message)
        return message

    def _topic_folder(self, conversation_id: str) -> Path | None:
        """The folder of a conversation's topic, which activity details are relative to."""
        conversation = self.store.conversations.get(conversation_id)
        try:
            return self.core.runtime.layout.folder_path(conversation.topic_id).absolute() if conversation else None
        except Exception:  # noqa: BLE001 (a detail shown with its full path is no harm)
            return None

    async def _push_message(self, message: Message, *, alert: bool = False) -> None:
        """Hand a shown message to ``notifications``."""
        try:
            await asyncio.wait_for(self.notifications.message_shown(message.id, alert=alert), PUSH_TIMEOUT_S)
        except asyncio.CancelledError:
            log.warning("Push for message %s cancelled at shutdown; it was not sent", message.id)
            raise
        except Exception:
            log.warning("Could not push message %s", message.id, exc_info=True)

    # --- Turns ---

    def _queued(self, conversation_id: str) -> bool:
        """A turn in *conversation_id* would wait now for a process slot."""
        return self.core.runtime.would_wait(conversation_id)

    def _keep_activity(self, conversation_id: str, live: LiveTurn, *, replied: bool) -> None:
        """Keep the turn's activity as one ``notice`` message (never pushed), before its reply and its end: its
        items (``activity``) and a plain summary as what is shown. A turn that showed nothing leaves none."""
        activity = live.close(replied=replied)
        if activity is None:
            return
        try:
            turn = int(live.turn_id[2:]) if live.turn_id else None
            self._store(conversation_id, "notice", live.summary, notice="activity", activity=activity, turn_id=turn)
        except Exception:
            log.exception("Could not keep the activity of the turn in %s", conversation_id)

    async def _turn(
        self, agent: str, conversation_id: str, prompt: str, *, kind: str,
        steerable: bool = True, said: str | None = None, label: str | None = None, clear_count: int | None = None,
        decided: asyncio.Future | None = None, on_text: Callable[[str], None] | None = None,
        on_stored: Callable[[Message], None] | None = None, on_turn: Callable[[int | None], None] | None = None,
        source: str | None = None, message_id: int | None = None,
    ) -> TurnOutcome:
        """Run one turn in the conversation and store how it ended.

        Its tool calls and narration are live items (``LiveTurn``) as it
        runs. ``on_text`` sees the reply as it is written (a quick question
        speaks it), and ``on_stored`` the message the turn ended with: the
        reply, or the failure notice.

        ``decided`` is resolved with whether the message steered into the
        running turn, as soon as the core knows; when that turn takes it in,
        the stored message *message_id* says so (``Messages.taken``). A failed turn's failure is
        stored as a notice; a turn an interrupt ended stores none.
        """
        token = object()
        live = LiveTurn(self.v2.events, conversation_id, self._topic_folder(conversation_id))

        def on_turn_logged(turn_id: int | None) -> None:
            live.turn(turn_id)
            if on_turn is not None:
                on_turn(turn_id)

        def on_steer(steered: bool) -> None:
            if decided is not None and not decided.done():
                decided.set_result(steered)

        def on_taken(accepted_only: bool = False) -> None:
            if message_id is not None:
                self.store.messages.taken(message_id, accepted_only=accepted_only)

        def on_start() -> None:
            self._running[conversation_id] = token
            # The live turn once it has its slot: a turn still waiting behind another never replaces it.
            self.v2.live_turns[conversation_id] = live

        def on_event(event: TurnEvent) -> None:
            live.show(event)
            if on_text is not None and isinstance(event, TextDelta):
                on_text(event.text)

        replied = False
        try:
            try:
                # The user's message is already stored, shown and said in one row.
                outcome = await self.core.run_conversation_turn(
                    agent, conversation_id, prompt, kind=kind, said=said,
                    steerable=steerable, label=label, clear_count=clear_count,
                    on_steer=on_steer, on_taken=on_taken, on_start=on_start, on_event=on_event, record_user=False,
                    on_turn=on_turn_logged, source=source,
                )
                replied = outcome.status == "replied"
            finally:
                self._keep_activity(conversation_id, live, replied=replied)
        except Exception:
            log.exception("App turn for %s in %s failed", agent, conversation_id)
            outcome = TurnOutcome(status="failed", text="Agent stalled: the turn could not run. Check the Claub logs.")
        finally:
            if decided is not None and not decided.done():
                decided.set_result(False)
            if self._running.get(conversation_id) is token:
                del self._running[conversation_id]
            if self.v2.live_turns.get(conversation_id) is live:
                del self.v2.live_turns[conversation_id]
        stopped = token in self._stopped
        self._stopped.discard(token)
        if outcome.status == "steered":
            return outcome
        if outcome.status == "failed" and not stopped:
            notice = self._store(conversation_id, "notice", outcome.text, notice="failure")
            self._push_in_background(notice)  # a failed turn needs Alan
            if on_stored is not None:
                on_stored(notice)
            return outcome
        if outcome.status == "replied":
            reply = await self._store_reply(
                agent, conversation_id, outcome.text, outcome.files, message_id=outcome.message_id,
            )
            if reply is not None and on_stored is not None:
                on_stored(reply)
        return outcome

    async def _start_turn(
        self, agent: str, conversation_id: str, prompt: str, *, kind: str, clear_count: int,
        source: str | None = None, message_id: int | None = None,
    ) -> tuple[bool, bool, int | None]:
        """Start a chat turn in the background; return (queued, steered, its turn's id) once the steer is decided.

        The turn's id (``turns.id``) is known then: the runtime logs the turn
        right after the steer is decided, with nothing awaited between. A
        message that steered has no turn of its own (None).
        """
        queued = self._queued(conversation_id) or self.core.runtime.is_running(conversation_id)
        decided: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        turns: list[int | None] = []
        task = self._spawn(self._turn(
            agent, conversation_id, prompt, kind=kind, clear_count=clear_count, decided=decided, on_turn=turns.append,
            source=source, message_id=message_id,
        ))
        await asyncio.wait({decided, task}, return_when=asyncio.FIRST_COMPLETED)
        steered = decided.done() and decided.result()
        return (queued and not steered), steered, (turns[0] if turns and not steered else None)

    # --- Attachments ---

    def _claimable(self, ids: object) -> list:
        """The uploads a message names, checked against the protocol's limits."""
        if ids is None:
            return []
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise BadRequest(400, "bad_request", "attachments must be a list of upload IDs")
        if len(ids) > MAX_MESSAGE_FILES:
            raise BadRequest(413, "too_large", f"At most {MAX_MESSAGE_FILES} attachments per message")
        found = []
        for att_id in ids:
            # Checked unclaimed here, so a reused upload fails before a conversation is made.
            entry = self.files.get(att_id, unclaimed=True)
            if entry is None:
                raise BadRequest(400, "unknown_attachment", f"Unknown or already sent attachment {att_id!r}")
            found.append(entry)
        if sum(att.size for att, _ in found) > MAX_MESSAGE_BYTES:
            raise BadRequest(413, "too_large", f"Attachments may total at most {MAX_MESSAGE_BYTES // (1024 * 1024)} MiB")
        return found

    def _copy_for_agent(self, agent: str, uploads: list) -> str:
        """Copy a message's uploads where the agent reads them, and return the footer listing them."""
        base = self.core.runtime.layout.attachments_dir
        prune_attachments(base)
        files = []
        for att, source in uploads:
            dest = base / agent / att.id / sanitize_filename(att.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            files.append(SavedFile(dest, att.mime, att.size))
        return footer_for(files)

    # --- HTTP ---

    def _routes(self) -> list[BaseRoute]:
        return [
            *self.v2.routes(),
            # Then each feature's (``Feature.app_routes``): hosted pages (``features.Pages``).
            *(route for feature in self.core.features for route in feature.app_routes(self)),
            # Last: the web app's files (app.web), so the API comes first.
            *([WebFiles(Path(self.core.config.app_web_root), lambda: self.v2.auth).route()]
              if self.core.config.app_web_root else []),
        ]

    # --- Calls ---

    async def place_call(
        self, agent: str, conversation_id: str | None, device_id: str | None = None,
    ) -> AppCallEndpoint | str:
        """Start the user's call from *device_id* with *agent* in *conversation_id* (None: the agent's current
        one, or a new one); the call once it exists, or why there is none. It runs in the background."""
        prepared: asyncio.Future[VoiceCall] = asyncio.get_running_loop().create_future()
        task = self._spawn(self._place_call(agent, conversation_id, prepared, device_id))
        await asyncio.wait({prepared, task}, return_when=asyncio.FIRST_COMPLETED)
        if prepared.done():
            return prepared.result().endpoint
        return task.result() if task.exception() is None else "The call could not start."

    async def _place_call(
        self, agent: str, conversation_id: str | None, prepared: asyncio.Future, device_id: str | None,
    ) -> str:
        """Run the user's call; *prepared* gets the call once it exists."""
        async def on_prepared(call: VoiceCall) -> None:
            call.endpoint.device_id = device_id
            if not prepared.done():
                prepared.set_result(call)

        # Checked again here, with no await before join_voice takes the slot.
        if self.core.voice.voice_busy:
            return self.core.voice.voice_in_use()
        try:
            return await self.core.voice.join_voice(agent, USER_CALL_PROMPT, via=self, on_prepared=on_prepared,
                                                    conversation_id=conversation_id, outgoing=True)
        except CallNotAnswered as exc:
            log.info("App call for %s ended before it connected: %s", agent, type(exc).__name__)
            return "The call ended before it connected."

    async def end_stale_call(self, device_id: str) -> None:
        """*device_id* starts a new call: its own call that has no audio socket now (reopening, or never
        opened) is over, so it ends ``lost`` and its voice slot is freed (its handoff carries on)."""
        call = self.current_call()
        if call is None or call.device_id != device_id or call.has_socket():
            return
        log.info("App call %s replaced by a new call from %s", call.call_id, device_id)
        session = self.core.voice.voice_session
        await call.end("lost")
        if session is not None and session.endpoint is call:
            await self.core.voice.finish_voice(session, wait=False)

    async def serve_call_audio(self, websocket: WebSocket, call_id: str) -> None:
        """A call's audio socket, once its upgrade was authorised: opening it answers the call, or replaces
        the socket of an answered one; frames flow until a ``hangup`` frame ends the call (Claub sends
        ``ended`` while the socket is still open, and closes it) or the socket closes, which leaves the call
        waiting for a new one (``AppCallEndpoint.detach``). An unknown, finished or rung-out call is a 404."""
        endpoint = self._calls.get(call_id)
        if endpoint is None or not endpoint.can_attach():
            await websocket.send_denial_response(error(404, "not_found", "No such call, or it is over"))
            return
        await websocket.accept()
        if not endpoint.attach(websocket):  # declined or over during the accept
            await websocket.close(code=1008)
            return
        hung_up = False
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    endpoint.receive_audio(message["bytes"])
                    continue
                try:
                    frame = json.loads(message.get("text") or "")
                except ValueError:
                    continue
                if isinstance(frame, dict) and frame.get("type") == "hangup":
                    hung_up = True
                    break
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        if hung_up:
            await endpoint.end("hangup")  # its voice session ends from _call_changed
        else:
            endpoint.detach(websocket)

    # --- Sending ---

    async def _accept(self, agent: str, conversation_id: str, text: str, uploads: list, *, kind: str,
                      spoken: bool = False, client_id: str | None = None, source: str | None = None,
                      guard: Callable[[], None] | None = None) -> Accepted:
        """Store the user's message, start its turn, and return the message and what became of it.

        The conversation counts as read up to the user's own message. A
        *client_id* already used raises ``sqlite3.IntegrityError`` and
        nothing is stored or started. *guard* runs in the transaction that
        stores the message, and whatever it raises leaves nothing stored (a
        routed send checks that its target is still there).
        """
        clear_count = self.core.runtime.clear_count(conversation_id)
        prompt = text
        if uploads:
            footer = await asyncio.to_thread(self._copy_for_agent, agent, uploads)
            prompt = (text + footer) if text else footer.lstrip()
        if spoken:
            prompt += SPOKEN_SUFFIX
        try:
            # One row: what the app shows and what the agent is told.
            with self.store.transaction():
                if guard is not None:
                    guard()
                message = self._store(conversation_id, "user", text, [att.id for att, _ in uploads],
                                      said=prompt, kind=kind, client_id=client_id, source=source or "app")
        except KeyError as e:  # sent with another message meanwhile
            raise BadRequest(400, "unknown_attachment", str(e)) from None
        if self.store.conversations.mark_read(conversation_id, message.id):
            self._was_read(conversation_id)
        queued, steered, turn_id = await self._start_turn(
            agent, conversation_id, prompt, kind=kind, clear_count=clear_count, source=message.source,
            message_id=message.id)
        return Accepted(message, queued, steered, turn_id)

    async def _mark_replied(self, conversation_id: str) -> None:
        """A reply in a reminder's conversation answers it."""
        for r in self.reach.open():
            if r.conversation_id == conversation_id:
                await self.core.reach_engine.reminder_action(r.id, "replied")

    async def interrupt(self, conversation_id: str) -> bool:
        """Stop *conversation_id*'s turns (``AgentRuntime.stop_conversation``); whether there was one.

        Others are left alone, and the stopped turn stores no failure notice.
        """
        runtime = self.core.runtime
        # The flag names the running turn, not the conversation, and that turn
        # clears it when it ends: one that finished before the stop took
        # effect never leaves it for a later turn here.
        token = self._running.get(conversation_id)
        if token is None and not runtime.is_queued(conversation_id):
            return False
        log.info("App stop in %s", conversation_id)
        if token is not None:
            self._stopped.add(token)
        await runtime.stop_conversation(conversation_id)
        return True

    async def send_now(self, conversation_id: str) -> bool:
        """Interrupt *conversation_id*'s running turn so the user's messages waiting for it are answered now
        (``AgentRuntime.send_now``); whether it did. The interrupted turn keeps what it wrote, as any reply."""
        return await self.core.runtime.send_now(conversation_id)

    def compact(self, agent: str, conversation_id: str) -> None:
        """Compact *conversation_id*'s context now, in the background (``POST /conversations/{id}/compact``).

        ``/compact`` runs as a turn of its own after any running or queued one, so the conversation shows as
        running and Stop ends it. Once it ran, a ``compaction`` notice marks where the summary starts (the
        context before and after it); when the CLI did not compact, or the turn failed, a ``note`` says why.
        A stopped compaction, or one a /clear dropped, stores nothing.
        """
        self._spawn(self._compact(agent, conversation_id))

    async def _compact(self, agent: str, conversation_id: str) -> None:
        runtime = self.core.runtime
        token = object()
        before: list[float | None] = []

        def on_start() -> None:
            self._running[conversation_id] = token
            conversation = self.store.conversations.get(conversation_id)
            before.append(conversation.context_pct if conversation is not None else None)

        log.info("App compaction in %s", conversation_id)
        try:
            result = (await runtime.run_turn(
                agent, "/compact", raw=True, conv=conversation_id,
                clear_count=runtime.clear_count(conversation_id), on_start=on_start,
            )).text.strip()
        except Cleared:
            return
        except AuthenticationError as exc:
            result = authentication_message(exc.backend)
        except Exception as exc:
            log.exception("App compaction in %s failed", conversation_id)
            result = f"Compaction failed: {exc}"
        finally:
            if self._running.get(conversation_id) is token:
                del self._running[conversation_id]
            stopped = token in self._stopped
            self._stopped.discard(token)
        if stopped:
            return
        if result:
            # The CLI's reason it did not compact ("Not enough messages to compact."), or the failure.
            await self.note(agent, conversation_id, Notice("note", result))
            return
        # The process's own reading (the compact_boundary's), not the stored one, which keeps the last reading.
        process = runtime.process_of(conversation_id)
        after = process.context_pct if process is not None else None
        compacted = Compacted(before[0] if before else None, after, idle=False)
        await self.note(agent, conversation_id, Notice("compaction", compacted.text, passing=True))

    async def _upload(self, request: HttpRequest) -> Response:
        """``POST /uploads``: one ``file`` part, with a ``Content-Length``; 201 with the ``Attachment``."""
        # A declared length, so the size is known before the body is read (the
        # server holds the body to it); a chunked body could be any size.
        declared = request.headers.get("content-length")
        if not declared or not declared.isdigit():
            return error(411, "length_required", "Uploads need a Content-Length")
        if int(declared) > MAX_UPLOAD_BYTES + 64 * 1024:
            return error(413, "too_large", f"Files may be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")
        async with request.form(max_files=1, max_fields=4) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise BadRequest(400, "bad_request", "Send one file part named 'file'")
            if upload.size is not None and upload.size > MAX_UPLOAD_BYTES:
                return error(413, "too_large", f"Files may be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")
            name = upload.filename or "attachment"
            mime = upload.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
            try:
                attachment = await asyncio.to_thread(self._save_upload, upload, name, mime)
            except ValueError as e:
                raise BadRequest(400, "bad_request", str(e)) from None
            except OSError as e:
                if e.errno != errno.ENAMETOOLONG:
                    raise
                raise BadRequest(400, "bad_request", "The file name is too long") from None
        return JSONResponse({"id": attachment.id, "name": attachment.name, "mime": attachment.mime,
                             "size": attachment.size}, status_code=201)

    def _save_upload(self, upload: UploadFile, name: str, mime: str):
        upload.file.seek(0)
        with tempfile.NamedTemporaryFile() as tmp:
            shutil.copyfileobj(upload.file, tmp)
            tmp.flush()
            return self.files.add(name, mime, Path(tmp.name))


class QuickQuestion:
    """One ``/ask`` socket: hear a question, run it as a spoken text turn, and speak the reply.

    The phone's frames go through ``FrameConverter.from_phone`` into an
    ``SttStream`` opened with the first loud frame, as a call's utterance
    is; the question ends on ``end``, or ``END_OF_SPEECH_PAUSE_SECONDS``
    without loud audio, counted from the socket opening while nothing has
    been said. Its transcript goes to the conversation named, or a new
    ``quick`` one in the topic named, or where the message router sends it
    (``final`` says where, then ``queued`` when the agent is busy
    elsewhere), with ``SPOKEN_SUFFIX``, and runs as an ordinary turn.

    The reply goes to the phone as it is written: each delta, with Claub's
    markers filtered out (``MarkerFilter``), as ``reply_text``, and into a
    ``TtsStream``, whose frames are sent in real time (``paced``) through
    ``to_phone``. A reply that is the silence marker is neither shown nor
    spoken, as a call never speaks it. Then ``done``, with how the turn
    ended (``replied``, ``silent`` or ``failed``) and the stored message:
    the sheet shows it in place of the streamed text, which may hold
    ``[REPLY]`` scratch text.

    While the socket is open the user is listening, so the reply is not
    pushed. The turn is a connector task, so the phone closing the socket
    (or the server cancelling the handler) leaves it running and its reply
    still lands in the conversation, pushed as usual; only the speech is
    abandoned.
    """

    def __init__(self, connector: AppConnector, websocket: WebSocket, v2: AppV2, *, agent: str | None,
                 topic_id: str | None = None, conversation_id: str | None = None) -> None:
        self._connector = connector
        self._ws = websocket
        # A topic, or a conversation to continue, or neither: the question is then routed once it is heard
        # (*agent* is None).
        self._agent = agent
        self._v2 = v2
        self._topic_id = topic_id
        self._continues = conversation_id
        self._routed: dict | None = None
        self._out: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        self._incoming: asyncio.Queue[dict | None] = asyncio.Queue()
        self._listening = True
        self._closed = asyncio.Event()
        self._sender: asyncio.Task | None = None
        self._receiver: asyncio.Task | None = None
        self._speaker: asyncio.Task | None = None
        self._http: aiohttp.ClientSession | None = None
        self._tts: TtsStream | None = None
        self._streamed = False
        self._markers = MarkerFilter()
        self._conversation_id: str | None = None
        self._stored: Message | None = None  # the reply or failure notice the turn ended with

    async def run(self) -> None:
        self._sender = asyncio.create_task(self._send_frames())
        self._receiver = asyncio.create_task(self._receive_frames())
        core = self._connector.core
        try:
            url, _ = core.voice.speech_server(self._agent or core.default_agent)
        except VoiceUnavailable as exc:
            log.error("Quick question to %s refused: %s", self._agent, exc)
            await self._end({"type": "ended", "reason": "error"})
            return
        url = url.rstrip("/")
        self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=3))
        try:
            transcript = await self._listen(url + STT_PATH)
        except Exception as exc:
            log.warning("Speech recognition failed for a quick question to %s: %s", self._agent, exc)
            await self._end({"type": "ended", "reason": "error"})
            return
        if transcript is None or self._closed.is_set():
            return  # the phone closed the socket before the question was heard: nothing is asked
        if not any(char.isalnum() for char in transcript):
            await self._end({"type": "ended", "reason": "no_speech"})
            return

        connector = self._connector
        store = connector.store
        try:
            agent, conversation_id, kind = await self._place(transcript)
        except Exception:
            log.exception("A quick question could not be placed in a conversation")
            await self._end({"type": "ended", "reason": "error"})
            return
        self._agent = agent
        self._conversation_id = conversation_id
        connector._asking.add(conversation_id)
        clear_count = connector.core.runtime.clear_count(conversation_id)
        asked = connector._store(
            conversation_id, "user", transcript, said=transcript + SPOKEN_SUFFIX, kind=kind,
            client_id="ask-" + uuid.uuid4().hex, source="ask")
        if store.conversations.mark_read(conversation_id, asked.id):
            connector._was_read(conversation_id)  # what Alan asked is read up to itself, as a typed send is
        queued = connector._queued(conversation_id)
        self._send({"type": "final", "text": transcript, "conversation_id": conversation_id,
                    "message_id": message_wire_id(asked.id), "routed": self._routed})
        if queued:
            self._send({"type": "queued"})
        log.info("Quick question for %s in %s (queued=%s)", agent, conversation_id, queued)
        _, voice = core.voice.speech_server(agent, conversation_id)  # the conversation's topic's voice
        self._tts = TtsStream(self._http, url + TTS_PATH, voice)
        self._speaker = asyncio.create_task(self._speak())

        def admitted(turn_id: int | None) -> None:
            if turn_id is not None:
                store.messages.admit(asked.id, turn_id=turn_id, disposition="queued" if queued else "started",
                                     steered=False)

        turn = connector._spawn(connector._turn(
            agent, conversation_id, transcript + SPOKEN_SUFFIX, kind=kind,
            clear_count=clear_count, on_text=self._reply_text, on_stored=self._on_stored, on_turn=admitted,
        ))
        closed = asyncio.create_task(self._closed.wait())
        try:
            # Waited on, never awaited: cancelling this handler must not cancel the turn.
            await asyncio.wait({turn, closed}, return_when=asyncio.FIRST_COMPLETED)
            if not turn.done() or turn.cancelled():
                return
            if turn.exception() is not None:
                # An internal error (already logged by ``_spawn``): the turn left no message to show.
                if not self._closed.is_set():
                    await self._end({"type": "done", "status": "failed", "message": None})
                return
            outcome = turn.result()
            if outcome.status == "steered":
                # It joined the turn already running in the conversation, which answers it there.
                running = store.conversations.facts([conversation_id])[conversation_id].turn_id
                store.messages.admit(asked.id, turn_id=running, disposition="steered", steered=True)
            if not self._streamed and outcome.status == "replied":
                self._reply_text(outcome.text)  # the backend did not stream this reply
            if rest := self._markers.finish():
                self._send({"type": "reply_text", "text": rest})
            self._tts.finish()
            await asyncio.wait({self._speaker, closed}, return_when=asyncio.FIRST_COMPLETED)
            if not self._closed.is_set():
                await self._end(self._done())
        finally:
            closed.cancel()

    def _on_stored(self, message: Message) -> None:
        self._stored = message

    def _done(self) -> dict:
        """The ``done`` frame: how the turn ended, and the message it left."""
        message = self._stored
        stored = self._connector.store.messages.get(message.id) if message is not None else None
        if stored is None:
            return {"type": "done", "status": "silent", "message": None}
        return {"type": "done", "status": "failed" if stored.role == "notice" else "replied",
                "message": self._v2.wire.message_json(stored)}

    async def _place(self, transcript: str) -> tuple[str, str, str]:
        """Where the question goes: (the agent it runs as, the conversation, the turn's kind).

        The conversation to continue, or a new ``quick`` one in the topic
        named; with neither, the message router picks a topic and perhaps a
        live conversation of it, and ``final`` says where it went.
        """
        connector, v2 = self._connector, self._v2
        store = connector.store
        topic_id, continues = self._topic_id, self._continues
        if topic_id is None and continues is None:
            topic, conversation, reason = await v2.messages.decide(transcript)
            topic_id, continues = topic.id, conversation.id if conversation is not None else None
            self._routed = {"topic_id": topic_id, "conversation_id": continues, "continued": continues is not None,
                            "reason": reason}
        if continues is not None:
            conversation = store.conversations.get(continues)
            agent = v2.workspace_of(conversation.topic_id)
            conversation_id, kind = continues, "quick" if conversation.origin == "quick" else "chat"
        else:
            agent = v2.workspace_of(topic_id)
            conversation_id, kind = connector._new_conversation(agent, "quick", transcript, topic_id=topic_id,
                                                                    adopt=True), "quick"
        if self._routed is not None:
            self._routed["conversation_id"] = conversation_id
        return agent, conversation_id, kind

    def abandon(self) -> None:
        """Stop talking to the phone; the turn, if one started, carries on."""
        self._closed.set()
        # From now on the user is not listening: a reply still to come is pushed.
        if self._conversation_id is not None:
            self._connector._asking.discard(self._conversation_id)
        for task in (self._sender, self._receiver, self._speaker):
            if task is not None:
                task.cancel()
        # In a task of its own: the server may be cancelling this handler.
        self._connector._spawn(self._release())

    async def _release(self) -> None:
        if self._tts is not None:
            result = await self._tts.close()
            if isinstance(result, Exception):
                log.warning("Speech synthesis failed for a quick question to %s: %s", self._agent, result)
        if self._http is not None:
            await self._http.close()

    async def _listen(self, stt_uri: str) -> str | None:
        """The question's transcript ("" when nothing loud was heard), or None if the socket closed first."""
        loop = asyncio.get_running_loop()
        converter = FrameConverter()
        stt: SttStream | None = None
        last_loud = loop.time()
        heard = 0
        try:
            while (wait := last_loud + speech.END_OF_SPEECH_PAUSE_SECONDS - loop.time()) > 0:
                try:
                    message = await asyncio.wait_for(self._incoming.get(), wait)
                except TimeoutError:
                    break
                if message is None:
                    break  # the socket closed
                data = message.get("bytes")
                if data is None:
                    if _frame_type(message.get("text")) == "end":
                        break
                    continue
                if len(data) % 2:
                    continue  # not 16-bit audio
                pcm = converter.from_phone(data)
                if speech.loud(pcm):
                    last_loud = loop.time()
                    if stt is None:
                        stt = SttStream(self._http, stt_uri, self._partial)
                if stt is not None:
                    stt.send(pcm)
                    heard += len(pcm)
                    if heard >= MAX_UTTERANCE_BYTES:
                        break
        except BaseException:
            if stt is not None:
                stt.cancel()
            raise
        finally:
            self._listening = False
        if self._closed.is_set():
            if stt is not None:
                stt.cancel()
            return None
        if stt is None:
            return ""
        stt.finish()
        return await stt.final()

    def _partial(self, text: str) -> None:
        if text.strip():
            self._send({"type": "partial", "text": text})

    def _reply_text(self, delta: str) -> None:
        """Show and speak one piece of the reply, without Claub's markers."""
        self._streamed = True
        if self._closed.is_set():
            return
        if shown := self._markers.feed(delta):
            self._send({"type": "reply_text", "text": shown})
        if self._tts is not None:
            self._tts.feed(delta)

    async def _speak(self) -> None:
        """Send the spoken reply's frames to the phone in real time, as they are synthesized."""
        converter = FrameConverter()
        async for frame in paced(self._tts):
            self._send(converter.to_phone(frame))

    def _send(self, frame: dict | bytes) -> None:
        if not self._closed.is_set():
            self._out.put_nowait(frame if isinstance(frame, bytes) else json.dumps(frame))

    async def _end(self, frame: dict) -> None:
        """Send *frame* after everything queued, then close the socket."""
        self._send(frame)
        self._out.put_nowait(None)
        await self._sender
        if not self._closed.is_set():
            with contextlib.suppress(WebSocketDisconnect, OSError, RuntimeError):
                await self._ws.close()

    async def _send_frames(self) -> None:
        try:
            while (item := await self._out.get()) is not None:
                if isinstance(item, bytes):
                    await self._ws.send_bytes(item)
                else:
                    await self._ws.send_text(item)
        except (WebSocketDisconnect, OSError, RuntimeError):
            self._closed.set()

    async def _receive_frames(self) -> None:
        """Hand the phone's frames to ``_listen`` while it listens; notice the socket closing."""
        try:
            while True:
                message = await self._ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if self._listening:
                    self._incoming.put_nowait(message)
        except (WebSocketDisconnect, OSError, RuntimeError):
            pass
        finally:
            self._closed.set()
            self._incoming.put_nowait(None)


def _frame_type(text: str | None) -> str | None:
    """The ``type`` of a JSON text frame, or None for anything else."""
    try:
        frame = json.loads(text or "")
    except ValueError:
        return None
    return frame.get("type") if isinstance(frame, dict) else None
