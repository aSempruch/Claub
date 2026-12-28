"""What the core needs from a connector, the place where people talk to agents.

The core starts conversations itself (schedules, heartbeats, voice-call
requests) and reaches the user through one
of its connectors for each of them. Every conversation ID here is the core's
(``c_…``, from the store); what a connector calls it (a Discord thread; the
app uses the core id) is a connector link in the store, and the connector with a link
to a conversation is its owner (``ClaubCore.owner``), which the core sends
everything about it to. An instance has Discord, the app, or both; the
core picks among them by what each says it can do (``serves_as_home``,
``has_voice_channel``, ``rings_user``, ``keeps_reminders``), never by name. A
conversation the core starts itself goes to a connector that is
``outreach_ready``, else to ``ClaubCore.home``.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from claude_assistant.reach import Reminder
from claude_assistant.store.messages import Message
from claude_assistant.turn_events import OnEvent
from claude_assistant.voice import VoiceEndpoint


@dataclass(frozen=True)
class Request:            # a message for an agent that nobody typed in the connector
    shown: str            # displayed as is, e.g. VOICE_REQUEST_HEADER + text
    prompt: str           # what the agent receives
    label: str            # logs and failure notices, e.g. "voice request"
    kind: str             # archive kind: "voice" (old archives also hold "agent" and "api")
    said: str             # archived as what the user side said
    steerable: bool = False
    title_source: str | None = None


@dataclass(frozen=True)
class TurnOutcome:
    """How a conversation turn ended, decided by the core so every connector renders the same policy."""
    status: str                      # "replied" | "steered" | "dropped" | "failed"
    text: str = ""                   # the reply without [FILE:] markers (replied), or the notice to show (failed)
    files: tuple[Path, ...] = ()     # readable files the reply attached
    raw: str = ""                    # the reply as the agent wrote it (replied)
    message_id: int | None = None    # the reply's recorded message, to add what is shown to (replied)


@dataclass(frozen=True)
class Notice:
    """Something Claub itself tells a conversation; each connector shows it its own way.

    ``kind`` is how it is stored (``store.messages.NOTICES``) and ``text``
    is plain, without any connector's markup. ``passing`` marks a remark
    nobody has to act on (an idle compaction), which a connector may show
    smaller. A notice never notifies.
    """
    kind: str
    text: str
    passing: bool = False


@dataclass(frozen=True)
class VoiceCall:
    endpoint: VoiceEndpoint
    conversation_id: str | None   # where the call's requests and debrief go
    # Makes the user's phone ring for this call (an agent calling them);
    # None where the user is already on the call's channel (Discord voice).
    ring: Callable[[], Awaitable[None]] | None = None
    # Called when the call could not start, so the far end is told it ended.
    abandon: Callable[[], Awaitable[None]] | None = None
    # Resolved when the user declines the ringing call, so its caller can
    # act on it at once instead of when the opening is ready.
    declined: asyncio.Future[None] | None = None


class Connector(Protocol):
    name: str  # also its name in connector links
    # Whether this connector is ``home`` whenever it is attached: where notices go, and conversations the core
    # starts while no connector is ready for outreach. Without one that is, the first attached is home.
    serves_as_home: bool
    # Whether agents' calls happen in a voice channel the user joins: with such a connector the voice tools exist
    # when a voice channel is configured (``voice_channel_id``), and a call starts without ringing anyone.
    has_voice_channel: bool
    # Whether an agent's call rings the user, who answers it (``VoiceCall.ring``); used when no connector has a voice
    # channel.
    rings_user: bool
    # Whether a ``reach_user`` message here is a stored reminder that escalates (``deliver_reach``); elsewhere it is
    # an ordinary post, shown once.
    keeps_reminders: bool
    # Shows a secret request in a conversation (``secret_requests.SecretRequests``), or None without a place for them.
    show_secret: Callable[[str, str, str], Message | None] | None

    def reachable(self, agent: str) -> bool: ...

    def outreach_ready(self) -> bool:
        """Whether conversations the core starts itself should come here.

        A connector that ``serves_as_home`` (Discord) answers False: it is
        where they go when nothing is ready (or the instance has nothing
        else). The app answers True only when it can actually get the
        user's attention: a device is registered and push is configured
        (``CLAUB_FCM_CREDENTIALS``), so a test or emulator registration
        alone cannot pull them off Discord.
        """
        ...

    async def run_request(self, agent: str, request: Request, *, conversation_id: str | None = None,
                          on_conversation: Callable[[str], None] | None = None) -> str | None: ...

    async def post_new_conversation(
        self, agent: str, conversation_id: str, text: str, *, kind: str, title_source: str,
        reminder_id: str | None = None, message_id: int | None = None,
    ) -> str | None:
        """Show conversation *conversation_id*, which has no place here yet, with *text* in it.

        The connector opens its side (a thread, an app conversation) and
        links it to the conversation, so a reply there continues it. Returns
        *conversation_id*, or None when nothing could be opened.
        *reminder_id* marks the message as the one carrying that reminder
        (``reach_user``); a connector without reminders ignores it.
        *message_id* is the stored message *text* is the reply of (its turn
        recorded what the agent said); a connector that shows messages adds
        what it shows to that row instead of storing another.
        """
        ...

    async def post(
        self, agent: str, conversation_id: str, text: str, *, reminder_id: str | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Show the agent's message *text* in an existing conversation; False when it has no place here."""
        ...

    async def note(self, agent: str, conversation_id: str, notice: Notice) -> bool:
        """Show Claub's own *notice* in an existing conversation, without notifying; False when it has no place here."""
        ...

    def showing_turn(
        self, agent: str, conversation_id: str, turn_id: int | None,
    ) -> contextlib.AbstractAsyncContextManager[OnEvent | None]:
        """A context for a turn nobody sent here (the agent's process began it on its own, on a background task's
        notification): it yields the turn's event consumer, which shows the turn as it runs like a sent one, and is
        left when the turn ends, before its reply is ``post``-ed. None when the conversation has no place here."""
        ...

    async def has_conversation(self, agent: str, conversation_id: str) -> bool: ...

    def retitle_kept(self, agent: str | None, conversation_id: str) -> None:
        """An ephemeral conversation was kept: give it a real title if it still has none (only the app has them)."""

    async def notify(self, agent: str, text: str, *, failure: bool = True) -> None:
        """Tell the user *text* about *agent*'s work outside any conversation: a failure (a scheduled task failed),
        or with ``failure=False`` just news (a schedule was created)."""
        ...

    async def alert(self, agent: str, text: str) -> None:
        """Tell the user something about Claub itself (``ClaubCore.alert``), from *agent*."""
        ...

    async def wait_until_connected(self) -> None:
        """Return once the connector can show notices (its channels resolve); at once with nothing to wait for."""
        ...

    async def prepare_voice_call(
        self, agent: str, initial_prompt: str, *, conversation_id: str | None = None, outgoing: bool = False,
        reminder_id: str | None = None,
    ) -> VoiceCall | str:
        """A call with *agent* about to start, or why there cannot be one.

        *conversation_id* is the conversation the call is in (a connector
        that has no place for it picks its own), *outgoing* says the user
        started it, and *reminder_id* names the reminder it rings for.
        """
        ...

    async def deliver_reach(self, agent: str, reminder: Reminder) -> None:
        """Show *reminder* to the user, or withdraw it.

        ``ReachEngine`` calls this under its reach lock, for reminders in
        conversations this connector owns. An ``open`` reminder is shown at
        ``reminder.last_delivered_step`` (quiet, bubble or nag; a call that
        cannot ring yet is shown as a nag), which can be below its ``step``.
        At ``call`` the phone is already ringing (the call's own push is the
        alert), so only the reminder's new state is shown, without a push.
        Any other state (snoozed, done, skipped, replied) means it was acted
        on: remove what was shown, on every device.
        """
        ...

    async def run(self) -> None: ...

    async def close(self) -> None: ...
