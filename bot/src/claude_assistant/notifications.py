"""Who is notified of what: the one place that decides and sends pushes (protocol v2, section 12).

Four things reach a device: an agent's message was shown, a reminder is at
a step, a call rings, and something is withdrawn (a reminder acted on, a
call answered or over, a conversation read elsewhere). The decisions are the pure ``plan_*`` functions below,
over the registered devices, what each is showing (``presence``), the
topic's ``notify`` setting and quiet hours. ``Notifications`` (further down)
builds the payloads, sends them through the device's sender (FCM or Web
Push), keeps each sender's health and forgets a device its push service
says is gone.

The rules for a message, in order:

1. Never pushed: a user's message; a notice of kind ``activity``, ``note``
   or ``call``; the message that carries a reminder (the reminder's own push
   is the alert).
2. Its level is the conversation's ``attention`` once it is stored:
   ``needs_you`` or ``unread``. ``none`` (it was read as it arrived) pushes
   nothing.
3. The topic's resolved ``notify``: ``none`` drops it, ``needs_you`` drops
   level ``unread``.
4. While Alan is active on a device showing the conversation, nobody is
   pushed: the message is held, and pushed by these same rules once he is
   no longer active there (his last touch is 30 s old, the device stopped
   showing it, its socket closed), unless he read it meanwhile. Otherwise
   every device not showing it is pushed. A tab left open and untouched gets
   no push and silences nobody.
5. In quiet hours a device with ``silent_push`` gets it silent; one
   without (a browser) does not get it.

An agent's message while its conversation is still working, its process
running a background task or a continuation pending, is not pushed at all:
it stays unread, and the message once that work is over pushes as usual
(Alan, 2026-12-11: only "it's done" should notify). An agent that needs him
meanwhile uses ``reach_user``. The exception is a phone call holding for his
answer: the question pushes. Failures and Claub's alerts push regardless.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from claude_assistant import icons
from claude_assistant import push as push_module
from claude_assistant import webpush as webpush_module
from claude_assistant.health import Health
from claude_assistant.presence import Presence
from claude_assistant.push import (
    ERROR, OK, UNREGISTERED, NoPush, PushSender, Where, call_push, cancel_push, message_push, reminder_push,
    update_push,
)
from claude_assistant.store.devices import APP_UPDATE, CALLS, SILENT_PUSH, Device

log = logging.getLogger(__name__)

NEEDS_YOU, UNREAD = "needs_you", "unread"
# Notices that are never a notification: a turn's tool activity, Claub's own remark, a call's marker.
_QUIET_NOTICES = ("activity", "note", "call", "compaction", "wake")
# What a private machine's message and reminder pushes say in place of their text.
PRIVATE_BODY = "New message"
PRIVATE_REMINDER = "Reminder"

Payload = tuple[dict[str, str], int]  # (data, ttl_s)


@dataclass(frozen=True)
class Push:
    """One payload for one device."""

    device: Device
    data: dict[str, str]
    ttl_s: int


def pushable(*, role: str, notice: str | None, reminder_id: str | None) -> bool:
    """Rule 1: whether a shown message can be a notification at all."""
    if role == "user" or reminder_id is not None:
        return False
    return role == "agent" or (role == "notice" and notice not in _QUIET_NOTICES)


def plan_message(
    devices: list[Device], *, level: str, notify: str, showing: set[str], active: bool, quiet: bool,
    payload: Payload, silent: Payload | None = None,
) -> list[Push]:
    """Rules 2 to 5 for one shown message.

    *showing* holds the ids of the devices that show its conversation, and
    *active* says Alan is using one of them. *silent* is the payload's
    quiet-hours form.
    """
    if level not in (NEEDS_YOU, UNREAD):
        return []
    if notify == "none" or (notify == NEEDS_YOU and level != NEEDS_YOU):
        return []
    if active:
        return []
    out: list[Push] = []
    for device in devices:
        if device.device_id in showing:
            continue
        chosen = payload if not quiet else silent if device.can(SILENT_PUSH) else None
        if chosen is not None:
            out.append(Push(device, chosen[0], chosen[1]))
    return out


def plan_reminder(devices: list[Device], *, step: str, payload: Payload) -> list[Push]:
    """A reminder shown at *step*: to every device, a ``quiet`` one only where a push can show nothing."""
    return [Push(d, *payload) for d in devices if step != "quiet" or d.can(SILENT_PUSH)]


def plan_cancel(devices: list[Device], *, payload: Payload) -> list[Push]:
    """Something is withdrawn: only a device that accepts a push showing nothing can be told."""
    return [Push(d, *payload) for d in devices if d.can(SILENT_PUSH)]


# --- The service ---

# Errors in a row from one push service after which it counts as failing.
FAILURE_LIMIT = 3
# A device with this many errors in a row from its push service shows as ``failing``.
FAILING_AFTER = 3
SENDER_NAMES = {"fcm": "FCM", "webpush": "Web Push"}
# What is said once when a push service starts failing (``FAILURE_LIMIT`` errors in a row).
PUSH_FAILING_NOTICE = (
    "Push notifications to the Claub app are failing (FCM returned errors on the last "
    f"{FAILURE_LIMIT} sends). Until a push gets through again, the phone does not ring, and on an "
    "instance with Discord conversations agents start go there instead of the app. Check the Claub "
    "logs and CLAUB_FCM_CREDENTIALS."
)
WEBPUSH_FAILING_NOTICE = (
    "Notifications to the Claub web app are failing (browser push services returned errors on the last "
    f"{FAILURE_LIMIT} sends). Check the Claub logs."
)


def failing_notice(kind: str) -> str:
    """What is said once when push service *kind* starts failing."""
    return PUSH_FAILING_NOTICE if kind == "fcm" else WEBPUSH_FAILING_NOTICE


class PushUnavailable(RuntimeError):
    """A push service the caller asked for is not set up on this server."""


def build_senders(
    http: aiohttp.ClientSession, data_dir: Path, *, enabled: bool, health: Health | None = None,
) -> tuple[PushSender, webpush_module.WebPushSender | None]:
    """The FCM and Web Push senders for an app-enabled instance.

    With *enabled* false (``app.push: false``) neither is set up: nothing is
    pushed and no Web Push key is made. Otherwise a bad ``CLAUB_FCM_CREDENTIALS``
    raises out of ``push.build_sender`` and stops startup: a phone that silently
    never rings is worse than no start. A Web Push key file that cannot be read
    turns Web Push off (health subsystem ``webpush``) and returns ``None``.
    """
    if not enabled:
        log.info("Push is off (app.push: false)")
        return NoPush(), None
    return push_module.build_sender(http), webpush_module.build_sender(data_dir, http, health=health)


class Notifications:
    """Decides and sends every push of an app-enabled instance.

    *senders* maps a device kind (``fcm``, ``webpush``) to its sender; a
    kind without one, or with ``NoPush``, is not configured, and its
    devices are skipped. *wire* is the app's serialiser (the
    conversation's attention and titles, the topic's resolved settings).
    *on_failing(kind)* is called once each time a sender starts failing;
    *on_sent(device, data, ttl_s, result)* after every send (the
    conformance server records them).

    What was pushed for each conversation is remembered (in memory) only to
    withdraw it when the conversation is read elsewhere.
    """

    def __init__(
        self, store: Any, wire: Any, reach: Any, senders: dict[str, PushSender], *,
        clock: Callable[[], float] | None = None, on_failing: Callable[[str], None] | None = None,
        on_sent: Callable[[Device, dict[str, str], int, str], None] | None = None,
        is_private: Callable[[str], bool] = lambda conversation_id: False,
    ) -> None:
        self.store, self.wire, self.reach = store, wire, reach
        # Whether a conversation is a private machine's: its pushes carry no text of it (FCM is Google's).
        self.is_private = is_private
        self.senders = senders
        self.presence = Presence()
        self.presence.on_change = self.wake
        self._clock = clock if clock is not None else (lambda: time.time())
        # The newest message held back in each conversation while Alan is active on it: (message id, alert), the
        # task that pushes it once he is not, and that task's wake-up.
        self._held: dict[str, tuple[int, bool]] = {}
        self._releasing: dict[str, asyncio.Task] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._on_failing = on_failing
        self.on_sent = on_sent
        self._errors: dict[str, int] = {}
        self.failing: set[str] = set()
        # The newest message pushed, by conversation, until it is read.
        self._pushed: dict[str, int] = {}

    # --- Registration ---

    def check_registration(self, kind: str, body: Mapping[str, Any], headers: Mapping[str, str]) -> str:
        """Validate a device registration's push target for *kind* and return the target to store.

        Raises ``PushUnavailable`` when this server has no sender for that kind,
        or ``ValueError`` when *kind* or the payload cannot be pushed to.
        """
        if kind == "fcm":
            if "token" not in body:
                raise ValueError("token is required")
            return push_module.checked_token(body["token"])
        if kind == "webpush":
            if self.senders.get("webpush") is None:
                raise PushUnavailable("This server has no Web Push.")
            return webpush_module.checked_subscription(
                body.get("subscription"), webpush_module.subscription_origin(headers),
            )
        raise ValueError("kind is fcm or webpush")

    # --- Health ---

    def configured(self, kind: str) -> bool:
        sender = self.senders.get(kind)
        return sender is not None and not isinstance(sender, NoPush)

    def health(self) -> dict[str, str]:
        """``Server.push``: each sender as ``none`` (not configured), ``failing`` or ``ok``."""
        return {kind: "none" if not self.configured(kind) else "failing" if kind in self.failing else "ok"
                for kind in SENDER_NAMES}

    def device_health(self, device: Device) -> str:
        if not self.configured(device.kind):
            return "none"
        return "failing" if device.push_errors >= FAILING_AFTER else "ok"

    def ready(self) -> bool:
        """A phone can be reached: a registered FCM device with ``calls`` whose sender is configured and not
        failing.

        This is what agent-started conversations, reminders and calls need
        before they go to the app instead of Discord. A browser alone is
        not enough: it cannot ring, and it shows nothing while closed.
        """
        return self.configured("fcm") and "fcm" not in self.failing and any(
            d.kind == "fcm" and d.can(CALLS) for d in self.store.devices.all())

    def record(self, kind: str, result: str) -> None:
        """Count one result toward *kind*'s health; entering the failing state calls ``on_failing`` once."""
        if not self.configured(kind):
            return
        if result == OK:
            if kind in self.failing:
                log.warning("%s push is working again", SENDER_NAMES.get(kind, kind))
            self._errors[kind] = 0
            self.failing.discard(kind)
        elif result == ERROR:
            self._errors[kind] = self._errors.get(kind, 0) + 1
            if self._errors[kind] >= FAILURE_LIMIT and kind not in self.failing:
                self.failing.add(kind)
                log.error("%s push is failing (%d errors in a row)", SENDER_NAMES.get(kind, kind), self._errors[kind])
                if self._on_failing is not None:
                    self._on_failing(kind)

    # --- Sending ---

    async def _send(self, push: Push) -> None:
        device = push.device
        if not self.configured(device.kind):
            return
        result = await self.senders[device.kind].send(device.target, push.data, ttl_s=push.ttl_s)
        self.record(device.kind, result)
        if result == UNREGISTERED:
            log.info("Removing unregistered device %s (%s)", device.device_id, device.name)
            self.store.devices.remove(device.device_id)
        elif result in (OK, ERROR) and (result == ERROR or device.push_errors):
            self.store.devices.pushed(device.device_id, result == OK)
        if self.on_sent is not None:
            self.on_sent(device, push.data, push.ttl_s, result)

    async def deliver(self, pushes: list[Push]) -> None:
        """Send *pushes*, each device on its own (a slow push service does not hold the others)."""
        results = await asyncio.gather(*(self._send(p) for p in pushes), return_exceptions=True)
        for push, result in zip(pushes, results):
            if isinstance(result, Exception):
                log.warning("Push to device %s failed", push.device.device_id, exc_info=result)

    # --- What a notification says about its conversation ---

    def _where(self, conversation_id: str) -> tuple[Where, dict, str] | None:
        """(where, the conversation as the app shows it, its topic's resolved ``notify``); None when the app does
        not show it."""
        tree = self.wire.tree()
        body = self.wire.conversations_by_id([conversation_id], tree).get(conversation_id)
        if body is None:
            return None
        topic = tree.topics[body["topic_id"]]
        path = tree.path(topic.id)
        avatar = self.wire.topic_json(topic, tree).get("avatar_url") or ""
        if self.is_private(conversation_id):
            # Only the machine's name: titles are made from the conversation's own words.
            top = tree.chain(topic.id)[1] if len(tree.chain(topic.id)) > 1 else topic
            where = Where(conversation_id=conversation_id, topic_id=topic.id, title="", topic_title=top.title,
                          topic_path=(top.title,), topic_colors=("",), avatar_url="", private=True)
            return where, body, tree.resolved(topic.id)["notify"].value
        where = Where(
            conversation_id=conversation_id, topic_id=topic.id, title=body["title"] or "", topic_title=topic.title,
            topic_path=tuple(p["title"] for p in path), topic_colors=tuple(p["color"] or "" for p in path),
            avatar_url=avatar, topic_emoji=topic.settings.get("emoji") or "", topic_icon=icons.path(topic.settings.get("icon") or "") or "",
        )
        return where, body, tree.resolved(topic.id)["notify"].value

    def _still_working(self, conversation_id: str) -> bool:
        """Its process runs a background task, or a continuation will wake it: the agent is not done yet. A task
        that ``waits_for_user`` (a phone call holding for an answer) does not count: its question must reach him."""
        conversation = self.store.conversations.get(conversation_id)
        return any(not t.get("waits_for_user") for t in (conversation.background if conversation else ())) or self.store.continuations.pending(conversation_id) is not None

    def _quiet(self, now: float) -> bool:
        hours = self.reach.settings().quiet_hours if self.reach is not None else None
        return hours is not None and hours.contains(datetime.fromtimestamp(now, timezone.utc))

    # --- The inputs ---

    async def message_shown(self, message_id: int, *, alert: bool = False) -> None:
        """A message was stored with what is shown: push it where the rules say (see the module).

        *alert* is Claub's own notice about itself: pushed whatever its kind
        and the topic's mute.
        """
        from claude_assistant.app_wire import message_wire_id  # noqa: PLC0415

        message = self.store.messages.get(message_id)
        if message is None:
            return
        if not alert and not pushable(role=message.role, notice=message.notice, reminder_id=message.reminder_id):
            return
        cid = message.conversation_id
        if not alert and message.role == "agent" and self._still_working(cid):
            return
        now = self._clock()
        found = self._where(cid)
        if found is None:
            return
        where, conversation, notify = found
        level = NEEDS_YOU if alert else conversation["attention"]
        body = (PRIVATE_BODY if where.private
                else message.summary or message.shown or ", ".join(a.name for a in message.attachments))
        args = dict(message_id=message_wire_id(message.id), seq=message.seq, body=body, level=level,
                    unread=max(1, int(conversation.get("unread") or 0)))
        payload, silent = message_push(where, **args), message_push(where, silent=True, **args)
        quiet = self._quiet(now)
        if alert:
            notify = "all"
        if level in (NEEDS_YOU, UNREAD) and self.presence.active_on(cid, now):
            self._hold(cid, message.id, alert)
            return
        pushes = plan_message(
            self.store.devices.all(), level=level, notify=notify, showing=self.presence.showing(cid, now),
            active=False, quiet=quiet, payload=payload, silent=silent,
        )
        if pushes:
            self._pushed[cid] = max(self._pushed.get(cid, 0), message.id)
        await self.deliver(pushes)

    # --- A message held while Alan is active on its conversation ---

    def _hold(self, conversation_id: str, message_id: int, alert: bool) -> None:
        self._held[conversation_id] = (message_id, alert)
        if conversation_id not in self._releasing:
            self._releasing[conversation_id] = asyncio.create_task(self._release(conversation_id))

    async def _release(self, conversation_id: str) -> None:
        """Wait until Alan is no longer active on the conversation, then put its held message through the
        rules again: read meanwhile, it pushes nothing; a device still showing it is skipped."""
        wake = self._wake[conversation_id] = asyncio.Event()
        try:
            while True:
                now = self._clock()
                until = self.presence.active_until(conversation_id, now)
                if until is None:
                    break
                wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wake.wait(), min(max(until - now, 0.0) + 0.05, 300.0))
        finally:
            self._releasing.pop(conversation_id, None)
            self._wake.pop(conversation_id, None)
        held = self._held.pop(conversation_id, None)
        if held is not None:
            try:
                await self.message_shown(held[0], alert=held[1])
            except Exception:
                log.exception("Could not push held message %s", held[0])

    def wake(self) -> None:
        """Presence (or the clock) changed: every held message looks again at whether it can go."""
        for event in list(self._wake.values()):
            event.set()

    async def close(self) -> None:
        """Drop what is held (the bot is stopping)."""
        tasks = list(self._releasing.values())
        self._held.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def reminder(self, reminder: Any) -> None:
        """An open reminder is shown at a step, or one that was acted on is withdrawn.

        *reminder* is the core's (its conversation is the core one). An
        open one whose call is ringing pushes nothing: the call is the alert.
        """
        from claude_assistant.app_wire import message_wire_id  # noqa: PLC0415
        from claude_assistant.reach import Step  # noqa: PLC0415

        devices = self.store.devices.all()
        if reminder.state != "open":
            await self.deliver(plan_cancel(devices, payload=cancel_push(reminder_id=reminder.id)))
            return
        if reminder.last_delivered_step == Step.CALL:
            return
        step = reminder.last_delivered_step if reminder.last_delivered_step is not None else reminder.step
        found = self._where(reminder.conversation_id)
        if found is None:
            return
        carrier = self.store.messages.carrying(reminder.id)
        payload = reminder_push(
            found[0], message_id=message_wire_id(carrier) if carrier is not None else "",
            reminder_id=reminder.id, step=step.label, body=PRIVATE_REMINDER if found[0].private else reminder.text,
            one_off=not reminder.reminder,
        )
        await self.deliver(plan_reminder(devices, step=step.label, payload=payload))

    async def call_ringing(self, call: dict) -> None:
        """An incoming call (the protocol's ``Call``) rings on every device that can carry calls. Mute, presence
        and quiet hours do not apply."""
        found = self._where(call["conversation_id"])
        if found is None:
            return
        payload = call_push(found[0], call_id=call["id"], ring_s=call["ring_s"])
        await self.deliver([Push(d, *payload) for d in self.store.devices.all() if d.can(CALLS)])

    async def released(self, app_id: str, version_code: int) -> None:
        """A new Android release was published: every FCM device that installs them is told. Mute, presence and
        quiet hours do not apply (the push shows nothing by itself)."""
        payload = update_push(app_id=app_id, version_code=version_code)
        await self.deliver([Push(d, *payload) for d in self.store.devices.all() if d.kind == "fcm" and d.can(APP_UPDATE)])

    async def call_over(self, call_id: str) -> None:
        """A call that rang was answered or is over: every device that may be ringing or showing it stops."""
        payload = cancel_push(call_id=call_id)
        await self.deliver([Push(d, *payload) for d in self.store.devices.all()
                            if d.can(CALLS) or d.can(SILENT_PUSH)])

    async def read(self, conversation_id: str) -> None:
        """The conversation's read mark moved: withdraw what was pushed for it, once it is read through that."""
        from claude_assistant.app_wire import message_wire_id  # noqa: PLC0415

        pushed = self._pushed.get(conversation_id)
        if pushed is None:
            return
        conversation = self.store.conversations.get(conversation_id)
        mark = conversation.read_through if conversation is not None else None
        if conversation is not None and (mark is None or mark < pushed):
            return  # something pushed is still unread
        del self._pushed[conversation_id]
        if conversation is None:
            return
        await self.deliver(plan_cancel(
            self.store.devices.all(),
            payload=cancel_push(conversation_id=conversation_id, through=message_wire_id(mark))))
