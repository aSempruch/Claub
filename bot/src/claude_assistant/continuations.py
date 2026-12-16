"""The continuation lane: one more turn an agent asked for in its own conversation.

An agent about to restart Claub (a deploy) calls ``continue_here`` (the
schedules MCP) and ends its turn. Its row (``store.continuations``) fires
once, whichever comes first:

- at the next start, once the connectors are ready: every row set before
  this process started (``restart``);
- at its ``due_at`` with no restart (``deadline``), found by a loop that
  sleeps until the earliest one (at most ``MAX_SLEEP_S``).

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
MIN_MINUTES, MAX_MINUTES = 1, 240

# run(continuation, prompt): the turn in its conversation.
Runner = Callable[[Continuation, str], Awaitable[object]]


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%A %I:%M %p")


def continuation_prompt(c: Continuation, fired_by: str, *, started_at: float) -> str:
    """What the agent gets: one line of context, then its own message."""
    if fired_by == "restart":
        why = f"Claub restarted at {_stamp(started_at)}"
    else:
        why = f"no restart happened within {round((c.due_at - c.created_at) / 60)} minutes"
    return f"[Continuation you set at {_stamp(c.created_at)}; {why}]\n{c.message}"


def _clock_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")


def continuation_wake(c: Continuation) -> str:
    """The divider the user sees above a continuation's turn (a ``wake`` notice, protocol 2.19): why the agent
    is back without being asked, and when it asked for it."""
    if c.fired_by == "deadline":
        why = f"Woke after {round((c.due_at - c.created_at) / 60)} min without a restart"
    else:
        why = "Woke after Claub restarted"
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
        """Fire every pending row set before this process started."""
        now = self._clock()
        return [t for c in self._store.continuations.created_before(self._started_at)
                if (t := self._fire(c, "restart", now)) is not None]

    async def tick(self, now: float | None = None) -> list[asyncio.Task]:
        """Fire every pending row past its deadline."""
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
