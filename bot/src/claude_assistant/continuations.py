"""The continuation lane: one more turn an agent asked for in its own conversation.

An agent pauses its work and carries on later in the same conversation (a
schedule starts a new one). Its row (``store.continuations``) fires once:

- ``continue_here(message, in_minutes)`` (the schedules server): at its
  ``due_at`` (``deadline``), whatever restarts in between;
- ``continue_after_restart(message)`` (the restart server, only for a
  machine's topics, whose agents may deploy Claub): at the next start, once
  the connectors are ready (``restart``), or after ``RESTART_WAIT_MINUTES``
  without one, so a deploy that failed is still looked at (``deadline``).

A loop finds the due ones; it sleeps until the earliest (at most ``MAX_SLEEP_S``).

A row is claimed (``done``) before its turn starts, so a crash mid-turn
never fires it twice. The turn itself is the core's
(``ScheduledTurns.handle_continuation``). Each firing reports to
``continuations`` in the health registry.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from claude_assistant.health import Health
from claude_assistant.store import Continuation, Store

log = logging.getLogger(__name__)

MAX_SLEEP_S = 60.0
MAX_MESSAGE_CHARS = 4000
MIN_MINUTES, MAX_MINUTES = 1, 24 * 60
# How long one waits for a restart that does not come. A deploy waits up to 3 hours for busy conversations.
RESTART_WAIT_MINUTES = 240

# run(continuation, prompt): the turn in its conversation.
Runner = Callable[[Continuation, str], Awaitable[object]]


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%A %I:%M %p")


def _span(c: Continuation) -> str:
    """How long it was set for: "10 min", "4 h", "1 h 30 min"."""
    hours, minutes = divmod(round((c.due_at - c.created_at) / 60), 60)
    return " ".join(part for part in (f"{hours} h" if hours else "", f"{minutes} min" if minutes else "") if part)


def continuation_prompt(c: Continuation, fired_by: str, *, started_at: float) -> str:
    """What the agent gets: one line of context, then its own message."""
    if fired_by == "restart":
        why = f"Claub restarted at {_stamp(started_at)}"
    elif c.after_restart:
        why = f"Claub did not restart within {_span(c)}"
    else:
        why = f"{_span(c)} have passed"
    return f"[Continuation you set at {_stamp(c.created_at)}; {why}]\n{c.message}"


def _clock_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")


def continuation_wake(c: Continuation) -> str:
    """The divider the user sees above a continuation's turn (a ``wake`` notice, protocol 2.19): why the agent
    is back without being asked, and when it asked for it."""
    if c.fired_by == "restart":
        why = "Woke after Claub restarted"
    elif c.after_restart:
        why = f"Woke after {_span(c)} without a restart"
    else:
        why = f"Woke after {_span(c)}"
    return f"{why} · continuation set {_clock_time(c.created_at)}"


def restart_wake(tasks: tuple[dict, ...] | list[dict]) -> str:
    """The divider above a turn a restart started because it ended the conversation's background tasks."""
    n = len(tasks)
    return f"Woke after Claub restarted · {n} background task{'' if n == 1 else 's'} stopped"


def restart_wake_prompt(tasks: tuple[dict, ...] | list[dict], *, started_at: float) -> str:
    """What a conversation gets when a restart ended its background tasks (``ClaubCore.start``): one line of
    context, each task, and what to do about it."""
    listed = "\n".join(
        f"- subagent {t.get('id')} “{t.get('description') or 'subagent'}”: interrupted (message_subagent resumes "
        "it in its session)" if t.get("kind") == "subagent"
        else f"- {t.get('description') or t.get('kind') or 'a task'}" for t in tasks)
    return (f"[Claub restarted at {_stamp(started_at)} and stopped this conversation's background tasks]\n{listed}\n"
            "They ended with your process; programs you started detached may still be running. Check where that "
            "work stands and carry on with it. If something was lost, say so.")


class ContinuationLane:
    def __init__(
        self, store: Store, run: Runner, *, started_at: float, health: Health | None = None,
        clock: Callable[[], float] = time.time, ready: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._run = run
        self._started_at = started_at
        self._health = health or Health()
        self._clock = clock
        # Awaited before anything fires: the connectors can post.
        self._ready = ready
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._firings: set[asyncio.Task] = set()

    def fire_at_start(self) -> list[asyncio.Task]:
        """Fire every pending row that waited for this start."""
        now = self._clock()
        return [t for c in self._store.continuations.awaiting_restart(self._started_at)
                if (t := self._fire(c, "restart", now)) is not None]

    async def tick(self, now: float | None = None) -> list[asyncio.Task]:
        """Fire every pending row past its ``due_at``."""
        now = self._clock() if now is None else now
        return [t for c in self._store.continuations.due(now) if (t := self._fire(c, "deadline", now)) is not None]

    def _fire(self, c: Continuation, by: str, now: float) -> asyncio.Task | None:
        if not self._store.continuations.claim(c.id, by, at=now):
            return None
        log.info("Continuation %d of conversation %s firing (%s)", c.id, c.conversation_id, by)
        c = dataclasses.replace(c, state="done", fired_at=now, fired_by=by)
        task = asyncio.create_task(self._turn(c, continuation_prompt(c, by, started_at=self._started_at)))
        self._firings.add(task)
        task.add_done_callback(self._firings.discard)
        return task

    async def _turn(self, c: Continuation, prompt: str) -> None:
        try:
            await self._run(c, prompt)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Continuation %d of conversation %s failed", c.id, c.conversation_id)
            self._health.fail("continuations", f"{c.conversation_id}: {type(exc).__name__}: {exc}")
            return
        self._health.ok("continuations")

    def wake(self) -> None:
        """A continuation was set: look at the deadlines again."""
        self._wake.set()

    def _delay(self) -> float:
        nxt = self._store.continuations.next_due()
        if nxt is None:
            return MAX_SLEEP_S
        return min(max(nxt - self._clock(), 0.0), MAX_SLEEP_S)

    async def run(self) -> None:
        try:
            if self._ready is not None:
                await self._ready()
            try:
                self.fire_at_start()
            except Exception as exc:
                log.exception("Could not fire the continuations set before the start")
                self._health.fail("continuations", f"start: {type(exc).__name__}: {exc}")
            while True:
                try:
                    await self.tick()
                except Exception as exc:
                    log.exception("Continuation tick failed")
                    self._health.fail("continuations", f"tick: {type(exc).__name__}: {exc}")
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._delay())
        except asyncio.CancelledError:
            log.info("Continuations stopped")
            raise

    def start(self) -> None:
        self._task = asyncio.create_task(self.run())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        for task in list(self._firings):
            task.cancel()
