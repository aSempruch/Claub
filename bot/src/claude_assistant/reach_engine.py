"""The reach engine: agents' ``reach_user`` messages and reminders, and the phone's actions on them.

``ReachEngine`` sends a message at a step (``reach_user``), applies the
actions taken on a reminder from the phone (``reminder_action``), runs the
loop that escalates reminders nobody acted on (``escalate_reminders``; rules in
``reach``) and holds the settings the app edits. A reminder's call step rings
the phone (``start_app_call``) through the core's one call slot
(``VoiceCalls.join_voice``). The core owns one, as ``ClaubCore.reach_engine``;
without the app it has no store, and only the settings defaults answer.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from typing import TYPE_CHECKING

from claude_assistant.connector import VoiceCall
from claude_assistant.reach import (
    CALL_ATTEMPTS, OPEN_STATES, Outcome, ReachStore, Reminder, Settings, Step, due, lowered, schedule_next,
)
from claude_assistant.voice import Declined, NoAnswer

if TYPE_CHECKING:
    from claude_assistant.claub_core import ClaubCore

log = logging.getLogger(__name__)

# The opening prompt of an agent's call about a reminder (the reach engine's call step).
REMINDER_CALL_PROMPT = "[You are calling the user about this reminder: {text}] Open by telling them why you called."
# Longest the escalation loop waits, under its lock, for a reminder's call to ring or be refused.
CALL_RING_WAIT_S = 15

# How often the escalation loop looks for due reminders.
REACH_INTERVAL_S = 30
# Longest one reach push may take. Pushes run under _reach_lock, so a hung one
# would otherwise stall every phone action and the escalation loop with it.
REACH_PUSH_TIMEOUT_S = 10
REMINDER_ACTIONS = ("done", "skip", "snooze", "decline", "seen", "replied")
# A one-off message (``reminder: false``) still open this long after it was sent is closed.
ONE_OFF_KEEP_S = 86400

# Actions that close a reminder, and the state each leaves (also its outcome event).
_CLOSING_ACTIONS = {"done": "done", "skip": "skipped", "replied": "replied"}


class ReachEngine:
    """The core's reach engine: messages and reminders to the user, the phone's actions on them, escalation."""

    def __init__(self, core: ClaubCore, store: ReachStore | None) -> None:
        # The connectors a message goes through, the runtime and the call slot.
        self._core = core
        # None on Discord-only instances: nothing is stored or escalated, and only the settings defaults answer.
        self.store = store
        # Reminder calls the reach engine started; each runs until its call is up, over or refused.
        self._app_calls: set[asyncio.Task] = set()
        # Every read-then-write of reminders (reach_user, phone actions, the
        # escalation loop) runs under this, so an action and a due escalation
        # cannot interleave: whichever takes it first is seen by the other.
        self._reach_lock = asyncio.Lock()
        # Reminder deliveries that failed since the escalation loop last reported.
        self._reach_errors: list[str] = []

    def _reach_store(self) -> ReachStore:
        if self.store is None:
            raise RuntimeError("This instance has no reach engine (the app is not enabled)")
        return self.store

    def _ceiling(self, settings, conversation_id: str, agent: str, now: float) -> Step:
        """The loudest step a message in *conversation_id* may be shown at now: its topic's ceiling, lowered
        in quiet hours."""
        topic = self._core.runtime.conversation_topic(agent, conversation_id)
        return lowered(self._reach_store().ceiling(topic.id, settings.default_ceiling), settings,
                       datetime.fromtimestamp(now, timezone.utc))

    async def reach_user(
        self, agent: str, message: str, *, step: Step, reminder: bool, top_step: Step | None,
        conversation: str | None = None,
    ) -> Reminder | None:
        """Send *message* from *agent* to the user at *step*; a ``reminder`` stays open and climbs.

        The message goes into the calling *conversation* when that one
        belongs to the outreach connector (the agent is talking with the user
        in the app), and otherwise opens a ``reminder`` conversation there.
        The first delivery is capped by the conversation's topic's ceiling now, and the
        reminder starts at that step, so it climbs from where the user
        actually saw it; ``top_step`` stays as asked, for when the ceiling
        rises. ``top_step`` defaults to *step* for a one-off message and to
        at least nag for a reminder.

        While no connector is ready for outreach (no device registered, or
        no push configured), the message is an ordinary post in ``home``
        (Discord), a connector without ``keeps_reminders``: nothing is
        stored and nothing escalates, so None is returned.

        An empty or whitespace-only *message* is a ValueError, and nothing
        is posted or stored.
        """
        if not message.strip():
            raise ValueError("message is empty")
        store = self._reach_store()
        if top_step is None:
            top_step = max(step, Step.NAG) if reminder else step
        if top_step < step:
            raise ValueError(f"top_step {top_step.label} is below step {step.label}")
        connector = self._core.outreach
        # Reserved now so the message carries its reminder's ID from the start.
        reminder_id = store.new_id()
        conversation_id = await self._post_reach_message(connector, agent, message, reminder_id, conversation)
        if not connector.keeps_reminders:  # an ordinary post: nothing is stored and nothing escalates
            log.info("reach_user for %s posted in %s; the app is not ready for outreach", agent, connector.name)
            return None
        if conversation_id is None:
            raise RuntimeError(f"Could not open a conversation for {agent} in {connector.name}")
        async with self._reach_lock:
            now = time.time()
            settings = store.settings()
            first = min(step, self._ceiling(settings, conversation_id, agent, now))
            r = store.create(agent, conversation_id, message, first, top_step, reminder, reminder_id=reminder_id)
            await self._deliver(connector, r, first, "delivered", now)
            schedule_next(r, settings, now)  # a call just used one of its attempts
            store.update(r)
        log.info(
            "Reached the user for %s: %s %s at %s (top %s)",
            agent, "reminder" if reminder else "message", r.id, first.label, top_step.label,
        )
        return r

    async def _post_reach_message(
        self, connector, agent: str, message: str, reminder_id: str, current: str | None,
    ) -> str | None:
        """Post *message* in conversation *current* when *connector* shows it, else in a new one."""
        if current is not None and self._core.owns(connector, current):
            if await connector.post(agent, current, message, reminder_id=reminder_id):
                return current
        # A new conversation in the calling conversation's topic (a child topic's reminder stays there).
        topic = self._core.runtime.conversation_topic(agent, current) if current is not None else None
        return await connector.post_new_conversation(
            agent, self._core.runtime.new_conversation(agent, "reminder", topic_id=topic.id if topic else None), message,
            kind="reminder", title_source=message, reminder_id=reminder_id,
        )

    async def _deliver(self, connector, r: Reminder, at: Step, event: str, now: float) -> None:
        """Show *r* at step *at* and record it; a call step rings. Runs under ``_reach_lock``.

        A failed push is logged, not raised: the reminder is stored and keeps
        its schedule, and the app lists it on its next sync.
        """
        r.outcomes.append(Outcome(at=now, event=event, step=at))
        r.last_delivered_step = at
        if at == Step.CALL:
            r.call_attempts += 1
        if connector is None:
            return
        try:
            if at == Step.CALL:
                await self._start_reminder_call(connector, r)
            else:
                await self._push(connector, r)
        except Exception as exc:
            log.exception("Could not deliver reminder %s for %s at %s", r.id, r.agent, at.label)
            self._reach_errors.append(f"delivering {r.id}: {type(exc).__name__}: {exc}")

    @staticmethod
    async def _push(connector, r: Reminder) -> None:
        """``deliver_reach``, given up after ``REACH_PUSH_TIMEOUT_S`` so it cannot hold ``_reach_lock``.

        A timeout is logged, not raised, like a failed push: the app lists
        the reminder on its next sync.
        """
        try:
            await asyncio.wait_for(connector.deliver_reach(r.agent, r), REACH_PUSH_TIMEOUT_S)
        except TimeoutError:
            log.warning(
                "Reach push for reminder %s (%s, state %s) timed out after %ss",
                r.id, r.agent, r.state, REACH_PUSH_TIMEOUT_S,
            )

    async def _start_reminder_call(self, connector, r: Reminder) -> None:
        """Ring the user for *r* (``start_app_call``); a call that cannot ring now is shown as a nag.

        Runs under ``_reach_lock``, so it waits only until the phone rings or
        the call is refused (the slot is taken, say by a Discord voice call),
        at most ``CALL_RING_WAIT_S``; the call itself runs in the background.
        Either way it counted as a call attempt.
        """
        ringing = asyncio.get_running_loop().create_future()

        def rang() -> None:
            if not ringing.done():
                ringing.set_result(None)

        task = asyncio.create_task(self.start_app_call(r.agent, r, on_ringing=rang))
        self._app_calls.add(task)
        task.add_done_callback(self._app_calls.discard)
        task.add_done_callback(partial(self._log_app_call_failure, r))
        await asyncio.wait({ringing, task}, timeout=CALL_RING_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
        if ringing.done():
            # Published at the call step for the app's list; the call push is the alert.
            await self._push(connector, r)
            return
        if not task.done():
            log.warning("The call for reminder %s did not ring within %ss", r.id, CALL_RING_WAIT_S)
            return
        reason = task.result() if task.exception() is None else type(task.exception()).__name__
        log.info("The call for reminder %s (%s) could not ring: %s; shown as a nag", r.id, r.agent, reason)
        r.last_delivered_step = Step.NAG
        await self._push(connector, r)

    @staticmethod
    def _log_app_call_failure(r: Reminder, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("The call for reminder %s (%s) failed", r.id, r.agent, exc_info=task.exception())

    async def start_app_call(
        self, agent: str, reminder: Reminder, *, on_ringing: Callable[[], None] | None = None,
    ) -> str:
        """Call the user's phone about *reminder*, as the agent; returns once the call is up, over or refused.

        The call goes through the reminder's connector (the app), which
        pushes ``type=call`` so the phone rings; *on_ringing* runs then. The
        voice copy writes its opening while the phone rings, as
        ``VoiceSession`` does before ``connect``, so the user hears it as
        they answer. The one call slot is checked first and refuses at once
        when taken. Not answered within ``ring_s``, the call is recorded
        ``unanswered`` (``due`` retries it once). Declined, it is a snooze
        (``reminder_action(decline)``) applied at once: the join races the
        call's ``declined`` future, and a decline that comes while the
        opening is still being written cancels the opening, which frees the
        slot for the next call. Answered, it is recorded ``seen`` and rings
        no more: the user has heard it, and the reminder stays open for
        them to close.
        """
        connector = self._core.owner(reminder.conversation_id)
        prepared: asyncio.Future[VoiceCall] = asyncio.get_running_loop().create_future()
        joined = False

        async def ring(call: VoiceCall) -> None:
            if not prepared.done():
                prepared.set_result(call)
            if call.ring is not None:
                await call.ring()
            if on_ringing is not None:
                on_ringing()

        def on_joined() -> None:
            nonlocal joined
            joined = True

        async def call() -> str:
            # Checked in the task, with no await before join_voice takes the slot.
            if self._core.voice.voice_busy:
                return self._core.voice.voice_in_use()
            return await self._core.voice.join_voice(
                agent, REMINDER_CALL_PROMPT.format(text=reminder.text), via=connector,
                on_prepared=ring, on_joined=on_joined, conversation_id=reminder.conversation_id,
                reminder_id=reminder.id,
            )

        join = asyncio.create_task(call())
        try:
            await asyncio.wait({join, prepared}, return_when=asyncio.FIRST_COMPLETED)
            declined = prepared.result().declined if prepared.done() else None
            if declined is not None:
                await asyncio.wait({join, declined}, return_when=asyncio.FIRST_COMPLETED)
                if not join.done():
                    join.cancel()
                    await asyncio.gather(join, return_exceptions=True)
                    await self.reminder_action(reminder.id, "decline")
                    return "The call was declined."
            result = await join
        except NoAnswer:
            await self._record_call_outcome(reminder.id, "unanswered")
            return "The call was not answered."
        except Declined:
            await self.reminder_action(reminder.id, "decline")
            return "The call was declined."
        finally:
            if not join.done():  # this task itself was cancelled
                join.cancel()
        if joined:
            await self._record_call_outcome(reminder.id, "seen", answered=True)
        return result

    async def _record_call_outcome(self, reminder_id: str, event: str, *, answered: bool = False) -> None:
        """Record how a reminder's call went; an answered one uses up its calls."""
        store = self._reach_store()
        async with self._reach_lock:
            r = store.get(reminder_id)
            if r is None or r.state not in OPEN_STATES:
                return
            r.outcomes.append(Outcome(at=time.time(), event=event, step=Step.CALL))
            if answered and r.state == "open":
                r.call_attempts = max(r.call_attempts, CALL_ATTEMPTS)
                r.next_escalation_at = None
            store.update(r)
        log.info("Reminder %s call for %s: %s", reminder_id, r.agent, event)

    async def _withdraw(self, r: Reminder) -> None:
        """Tell the reminder's connector it was acted on, so every device drops it."""
        try:
            await self._push(self._core.owner(r.conversation_id), r)
        except Exception as exc:
            log.exception("Could not withdraw reminder %s for %s", r.id, r.agent)
            self._reach_errors.append(f"withdrawing {r.id}: {type(exc).__name__}: {exc}")

    async def reminder_action(self, reminder_id: str, action: str, seconds: float | None = None) -> Reminder:
        """Apply an action from the phone (or ``replied`` from the app connector) to a reminder.

        ``done``, ``skip`` and ``replied`` close it; ``snooze`` hides it for
        *seconds* (default ``snooze_s``); ``decline`` (a declined call) is a
        snooze for ``snooze_s``, recorded as declined; ``seen`` only records.
        A one-off message never comes back, so snoozing or declining it
        closes it as ``done`` (recorded as snoozed or declined) rather than
        leaving it snoozed forever, and seeing it closes it as ``done`` too:
        it was read, and nothing more is asked. That one is not withdrawn,
        since the device that saw it is showing it.
        Each records its outcome. A reminder already closed, say from another
        device, is returned unchanged. ``KeyError`` for an unknown reminder,
        ``ValueError`` for an unknown action or a snooze that is not positive.
        """
        store = self._reach_store()
        if action not in REMINDER_ACTIONS:
            raise ValueError(f"unknown reminder action {action!r}")
        async with self._reach_lock:
            r = store.get(reminder_id)
            if r is None:
                raise KeyError(reminder_id)
            if r.state not in OPEN_STATES:
                return r
            now = time.time()
            shown_at = r.last_delivered_step if r.last_delivered_step is not None else r.step
            if action == "seen":
                r.outcomes.append(Outcome(at=now, event="seen", step=shown_at))
                if not r.reminder:
                    r.state, r.next_escalation_at = "done", None
                return store.update(r)
            if action in _CLOSING_ACTIONS:
                r.state = event = _CLOSING_ACTIONS[action]
                r.snoozed_until = None
            else:
                snooze_s = store.settings().escalation.snooze_s
                length = seconds if action == "snooze" and seconds is not None else snooze_s
                if length <= 0:
                    raise ValueError(f"snooze seconds must be positive, got {length!r}")
                if r.reminder:
                    r.state, r.snoozed_until = "snoozed", now + length
                else:
                    r.state, r.snoozed_until = "done", None
                event = "snoozed" if action == "snooze" else "declined"
            r.next_escalation_at = None
            r.outcomes.append(Outcome(at=now, event=event, step=shown_at))
            store.update(r)
            await self._withdraw(r)
        log.info("Reminder %s for %s: %s", r.id, r.agent, action)
        return r

    async def escalate_reminders(self) -> None:
        """Every ``REACH_INTERVAL_S``, deliver the reminders that are due (see ``_escalate_due``)."""
        try:
            while True:
                await asyncio.sleep(REACH_INTERVAL_S)
                try:
                    await self._escalate_due()
                except Exception as exc:
                    log.exception("Reminder escalation failed")
                    self._reach_errors.append(f"{type(exc).__name__}: {exc}")
                errors, self._reach_errors = self._reach_errors, []
                if errors:
                    more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
                    self._core.health.fail("reminders", errors[0] + more)
                else:
                    self._core.health.ok("reminders")
        except asyncio.CancelledError:
            log.info("Reminder escalation cancelled")
            return

    async def _escalate_due(self) -> None:
        """One pass: deliver every open reminder that ``due`` says is due, and schedule its next step.

        Under ``_reach_lock``, reading each reminder fresh, so an action that
        took the lock first has closed or snoozed it and nothing is due. A
        step above the current one is an escalation. A re-delivery below it
        (a snooze ending in quiet hours, or after a call's attempts are used)
        keeps ``step``, recording what was shown in ``last_delivered_step``:
        lowering it would let the nag → call rung ring again.
        """
        store = self._reach_store()
        async with self._reach_lock:
            now = time.time()
            settings = store.settings()
            for r in store.open():
                # One bad reminder is logged and skipped; the rest of the tick still runs.
                try:
                    await self._escalate_one(store, settings, r, now)
                except Exception as exc:
                    log.exception("Could not escalate reminder %s for %s", r.id, r.agent)
                    self._reach_errors.append(f"escalating {r.id}: {type(exc).__name__}: {exc}")

    async def _escalate_one(self, store: ReachStore, settings, r: Reminder, now: float) -> None:
        if not r.reminder and now - r.created_at >= ONE_OFF_KEEP_S:
            await self._close_one_off(store, r, now)
            return
        at = due(r, settings, now)
        if at is None:
            return
        try:
            connector = self._core.owner(r.conversation_id)
        except KeyError:
            log.warning("Reminder %s is in %s, which no connector owns", r.id, r.conversation_id)
            connector = None
        if r.state == "snoozed":
            r.state, r.snoozed_until = "open", None
            event = "delivered"
        elif at > r.step:
            r.step = at
            event = "escalated"
        else:
            event = "delivered"
        await self._deliver(connector, r, at, event, now)
        schedule_next(r, settings, now)
        store.update(r)

    async def _close_one_off(self, store: ReachStore, r: Reminder, now: float) -> None:
        """Close a one-off message nobody acted on within a day, so it leaves every device's list."""
        shown_at = r.last_delivered_step if r.last_delivered_step is not None else r.step
        r.state, r.snoozed_until, r.next_escalation_at = "done", None, None
        r.outcomes.append(Outcome(at=now, event="ignored", step=shown_at))
        store.update(r)
        await self._withdraw(r)
        log.info("One-off message %s for %s closed after a day", r.id, r.agent)

    def pinned_models(self) -> tuple[str, ...]:
        """The models pickers show first (``Settings.pinned_models``; the default without a store)."""
        if self.store is None:
            from claude_assistant.model_catalog import DEFAULT_PINNED_MODELS
            return DEFAULT_PINNED_MODELS
        return self.store.settings().pinned_models

    def model_efforts(self) -> dict[str, str]:
        """Per-model default effort levels (``Settings.model_efforts``; empty without a store)."""
        if self.store is None:
            return {}
        return dict(self.store.settings().model_efforts)

    async def update_settings(self, patch: dict) -> Settings:
        """Apply a ``PATCH /settings`` body and save it; ``ValueError`` for a bad value, saving nothing.

        Under ``_reach_lock``, so a tick never reads half-applied settings and
        two patches never lose each other's keys.
        """
        store = self._reach_store()
        async with self._reach_lock:
            settings = store.settings().merged(patch)
            store.save_settings(settings)
        return settings

    def reminder_outcomes(self, agent: str, days: int = 7) -> list[dict]:
        """The agent's reminders of the last *days* and every open one, with outcomes, for ``list_reminders``."""
        return [r.to_json() for r in self._reach_store().for_agent(agent, days)]
