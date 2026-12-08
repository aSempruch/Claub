"""The schedule lane: one loop that fires what is due.

Schedules live in the store (``schedule_store``). Each active schedule is
*armed* with its next planned time (``fire_at``: a one-shot's one time, a
recurring schedule's next cron occurrence) and the time it actually fires,
``next_fire_at`` = ``fire_at`` + a jitter drawn when it is armed. The loop
sleeps until the earliest ``next_fire_at`` (at most ``MAX_SLEEP_S``, and it
is woken when a schedule is added), then fires everything due:

- A one-shot is marked ``done`` and its firing row written as the firing
  starts, so a crash mid-turn never fires it twice and nothing is lost
  before the jitter. One overdue by more than ``ONE_SHOT_GRACE_S`` (the bot
  was down) is marked ``missed`` instead, and its agent is told at its next
  heartbeat.
- A recurring schedule is re-armed for its next occurrence with fresh
  jitter, then rolls its ``skip_chance`` (a skip is recorded) and fires
  otherwise; one whose previous firing is still running is skipped, as
  only one firing of a schedule runs at a time. At startup, one whose
  planned time is more than ``RECURRING_GRACE_S`` old waits for its next
  occurrence instead of firing.
- A schedule whose agent is not configured here is disarmed (left alone,
  as before), and armed again once its agent is back. One that raises (a
  cron that cannot advance) is disarmed and reported, never retried in a
  loop. Firings that were running when the bot stopped are ended
  ``interrupted`` at the next start; ones cancelled at shutdown ``cancelled``.
- An agent without a heartbeat is told of its missed one-shots through
  ``report_missed`` (its channel), outside quiet hours; one with a heartbeat
  is told at its next beat.

Every time-driven activation keeps randomized timing (the jitter), a skip
(``skip_chance``) and quiet hours (checked when a schedule is created).
Firings run as their own tasks, so a long turn never holds up the loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta

from claude_assistant.cron_compat import fires, next_fire_ts, zone
from claude_assistant.firing_history import FiringHistory
from claude_assistant.health import Health
from claude_assistant.quiet_hours import QuietHours
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.store import Schedule

log = logging.getLogger(__name__)

JITTER_MEDIAN_LOW = 270    # 4.5 minutes in seconds
JITTER_MEDIAN_HIGH = 390   # 6.5 minutes in seconds
JITTER_SIGMA = 0.4         # lognormal spread parameter; mean delay ≈ 6 min
JITTER_MAX = 900           # hard cap in seconds (15min)

# Recurring schedules get much wider jitter so firings feel natural
RECURRING_JITTER_MEDIAN_LOW = 900    # 15 minutes in seconds
RECURRING_JITTER_MEDIAN_HIGH = 1500  # 25 minutes in seconds
RECURRING_JITTER_SIGMA = 0.6        # wider lognormal spread
RECURRING_JITTER_MAX = 3300          # hard cap 55 minutes

# --- The skip chance of a recurring schedule ---
# Until 2026-11-14 each firing rolled a skip with a human-like model: a
# weekday-weighted base (0.19 × the day's weight), shifted 0.03 per
# consecutive fire (down) or skip (up), at most 0.12, clamped to 0.05-0.60,
# and compared with a beta(2, 5) roll. A schedule now has one flat
# ``skip_chance``: the long-run rate that model gave *its* cron (the streak
# folded in), so no schedule skips more or less often than it did. Daily is
# about 0.22, Mon-Fri 0.15, Wednesday only 0.05, weekends 0.44.
_DAY_SKIP_WEIGHT = (1.35, 0.80, 0.75, 0.85, 1.10, 1.40, 1.30)  # Mon .. Sun
_BASE_SKIP_PROB = 0.19
_STREAK_SHIFT = 0.03
_MAX_STREAK = 4  # 0.12 / 0.03: longer streaks shift no further
_SKIP_SAMPLE_DAYS = 364  # 52 whole weeks of a cron's firings
_SKIP_SAMPLE_MAX = 2000  # enough firings of a frequent cron to cover every weekday


def _beta_2_5_cdf(x: float) -> float:
    """P(beta(2, 5) < x)."""
    return 1 - (1 - x) ** 6 - 6 * x * (1 - x) ** 5


def _old_skip_p(weekday: int, streak: int) -> float:
    p = _BASE_SKIP_PROB * _DAY_SKIP_WEIGHT[weekday] - streak * _STREAK_SHIFT
    return _beta_2_5_cdf(max(0.05, min(0.60, p)))


def skip_chance_for(cron: str, tz=None) -> float:
    """The old model's long-run skip rate for *cron*, to two decimals.

    The cron's firings over a year give the order of weekdays it fires on;
    the streak (clamped to ±4, beyond which it shifts nothing) is carried as
    a distribution through that sequence twice, and the second pass's mean
    skip probability is the rate.
    """
    tz = tz or zone()
    start = datetime(2026, 1, 5, tzinfo=tz)  # a Monday
    end = start + timedelta(days=_SKIP_SAMPLE_DAYS)
    days: list[int] = []
    for when in fires(cron, start - timedelta(seconds=1), tz):
        if when >= end or len(days) >= _SKIP_SAMPLE_MAX:
            break
        days.append(when.weekday())
    if not days:
        return 0.0
    states = range(-_MAX_STREAK, _MAX_STREAK + 1)
    dist = {s: 0.0 for s in states}
    dist[0] = 1.0
    total = 0.0
    for measured in (False, True):
        for day in days:
            nxt = {s: 0.0 for s in states}
            for streak, weight in dist.items():
                if not weight:
                    continue
                p = _old_skip_p(day, streak)
                if measured:
                    total += weight * p
                nxt[max(min(streak, 0) - 1, -_MAX_STREAK)] += weight * p
                nxt[min(max(streak, 0) + 1, _MAX_STREAK)] += weight * (1 - p)
            dist = nxt
    return round(total / len(days), 2)

# Longest the loop sleeps between looks at the store.
MAX_SLEEP_S = 60.0
# A one-shot overdue by up to this long (the bot was down) fires late; an older one is missed.
ONE_SHOT_GRACE_S = 24 * 3600
# At startup, a recurring schedule whose planned time is younger than this fires once.
RECURRING_GRACE_S = 2 * 3600


def lognormal_jitter(sigma: float = JITTER_SIGMA, max_delay: float = JITTER_MAX, rng: random.Random = random) -> float:
    """A lognormal delay in seconds for a one-shot: median uniform in 4.5-6.5 min, at most 15 min."""
    median = rng.uniform(JITTER_MEDIAN_LOW, JITTER_MEDIAN_HIGH)
    return min(rng.lognormvariate(math.log(median), sigma), max_delay)


def recurring_jitter(rng: random.Random = random) -> float:
    """A wide lognormal delay for a recurring firing: median 15-25 min, at most 55 min."""
    median = rng.uniform(RECURRING_JITTER_MEDIAN_LOW, RECURRING_JITTER_MEDIAN_HIGH)
    return min(rng.lognormvariate(math.log(median), RECURRING_JITTER_SIGMA), RECURRING_JITTER_MAX)


def scheduled_prompt(prompt: str, now: float) -> str:
    stamp = datetime.fromtimestamp(now).strftime("%A, %B %d, %Y at %I:%M %p")
    return f"[scheduled — current time: {stamp}] {prompt}"


# callback(agent, prefixed prompt, firing_id) -> the firing's outcome ("replied", "no_post", …) or None.
ScheduleCallback = Callable[..., Awaitable[str | None]]


class Scheduler:
    def __init__(
        self,
        store: ScheduleStore,
        callback: ScheduleCallback,
        valid_agents: set[str] | None = None,
        history: FiringHistory | None = None,
        health: Health | None = None,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random = random,
        report_missed: Callable[[str, list[Schedule]], Awaitable[None]] | None = None,
        report_agents: Callable[[], Iterable[str]] | None = None,
        quiet: QuietHours | None = None,
    ) -> None:
        self._store = store
        self._db = store.store
        self._callback = callback
        self._valid = valid_agents
        self._history = history
        # Each firing reports to ``scheduler``.
        self._health = health or Health()
        self._clock = clock
        self._rng = rng
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._firings: set[asyncio.Task] = set()
        # Agents told of missed one-shots here (those without a heartbeat), outside quiet hours; asked each time, so a
        # topic made or given a heartbeat while Claub runs counts at once.
        self._report_missed = report_missed
        self._report_agents = report_agents or (lambda: ())
        self._quiet = quiet or QuietHours()

    # --- Arming ---

    def _agent(self, s: Schedule) -> str | None:
        """The schedule's agent, or None when it is not one this instance runs (left alone)."""
        agent = self._store.agent_of(s)
        if agent is None or (self._valid is not None and agent not in self._valid):
            return None
        return agent

    def _jitter(self, s: Schedule) -> float:
        return lognormal_jitter(rng=self._rng) if s.one_shot else recurring_jitter(rng=self._rng)

    def arm(self, s: Schedule, now: float) -> None:
        """Plan *s*'s next firing: a one-shot at its ``fire_at``, a recurring one at its next occurrence."""
        fire_at = s.fire_at if s.one_shot else next_fire_ts(s.cron, now)
        self._db.schedules.arm(s.id, fire_at=fire_at, next_fire_at=fire_at + self._jitter(s))

    def add_job(self, agent_name: str, entry_id: str, cron: str, prompt: str, *, one_shot: bool) -> None:
        """Arm a schedule just created (the schedules MCP) and wake the loop for it."""
        s = self._db.schedules.get(entry_id)
        if s is not None:
            self.arm(s, self._clock())
        self._wake.set()

    def wake(self) -> None:
        """The schedules changed outside the loop (a client paused, resumed or deleted one): look again."""
        self._wake.set()

    def remove_job(self, agent_name: str, entry_id: str) -> None:
        """A deleted schedule is simply gone from the store; the loop re-reads it."""
        self._wake.set()

    def catch_up(self, now: float | None = None) -> None:
        """At startup: arm what is unarmed, and let long-missed recurring times go.

        A recurring schedule whose planned time is over ``RECURRING_GRACE_S``
        old waits for its next occurrence. Overdue one-shots are left to
        ``tick``, which fires or misses them.
        """
        now = self._clock() if now is None else now
        interrupted = self._db.firings.interrupt_running(now)
        if interrupted:
            log.warning("Ended %d firing(s) left running by the last stop as interrupted: %s",
                        len(interrupted), ", ".join(str(f.schedule_id or f.lane) for f in interrupted))
        for s in self._db.schedules.list():
            agent = self._agent(s)
            if agent is None:
                self._leave_alone(s)
                continue
            try:
                if s.next_fire_at is None:
                    self.arm(s, now)
                elif not s.one_shot and s.next_fire_at <= now and now - s.fire_at > RECURRING_GRACE_S:
                    log.info("Recurring schedule %s for %s missed %s while down; waiting for its next time",
                             s.id, agent, datetime.fromtimestamp(s.fire_at))
                    self.arm(s, now)
            except Exception as exc:
                self._broken(s, agent, exc)

    def _leave_alone(self, s: Schedule) -> None:
        """A schedule of an agent not configured here: disarmed, so the loop never spins on it."""
        log.warning("Leaving schedule %s alone: agent of topic %s is not running here", s.id, s.topic_id)
        if s.next_fire_at is not None:
            self._db.schedules.disarm(s.id)

    def _broken(self, s: Schedule, agent: str, exc: Exception) -> None:
        """A schedule that raised: disarmed (it cannot be retried in a loop) and reported."""
        log.error("Schedule %s for %s (%s) disarmed: %s: %s", s.id, agent, s.cron, type(exc).__name__, exc)
        self._health.fail("scheduler", f"{agent} {s.id} ({s.cron}) disarmed: {type(exc).__name__}: {exc}")
        self._db.schedules.disarm(s.id)

    # --- Firing ---

    async def tick(self, now: float | None = None) -> list[asyncio.Task]:
        """Fire (or skip, or miss) every due schedule; returns the firings started."""
        now = self._clock() if now is None else now
        started: list[asyncio.Task] = []
        for s in self._db.schedules.due(now):
            agent = self._agent(s)
            if agent is None:
                self._leave_alone(s)
                continue
            try:
                task = self._due(s, agent, now)
            except Exception as exc:
                self._broken(s, agent, exc)
                continue
            if task is not None:
                started.append(task)
        if self._history is not None:
            self._history.prune()
        await self._tell_missed()
        return started

    def _due(self, s: Schedule, agent: str, now: float) -> asyncio.Task | None:
        """Handle one due schedule; the firing's task, or None when it was missed or skipped."""
        topic_id = s.topic_id
        if s.one_shot:
            if now - s.fire_at > ONE_SHOT_GRACE_S:
                self._db.schedules.set_state(s.id, "missed")
                self._db.firings.start(
                    lane="schedule", topic_id=topic_id, schedule_id=s.id, cron=s.cron, prompt=s.prompt,
                    one_shot=True, planned_at=s.fire_at, started_at=now, ended_at=now, outcome="missed",
                )
                log.warning("One-shot %s for %s missed: it was due %s", s.id, agent,
                            datetime.fromtimestamp(s.fire_at))
                return None
            self._db.schedules.set_state(s.id, "done")
            log.info("One-shot schedule %s for %s firing", s.id, agent)
        else:
            planned = s.fire_at
            nxt = next_fire_ts(s.cron, max(now, planned))
            self._db.schedules.arm(s.id, fire_at=nxt, next_fire_at=nxt + self._jitter(s))
            skipped = None
            if self._db.firings.running(s.id):
                skipped = "its previous firing is still running"
            elif self._rng.random() < s.skip_chance:
                skipped = f"skip chance {s.skip_chance:.2f}"
            if skipped:
                self._db.firings.start(
                    lane="schedule", topic_id=topic_id, schedule_id=s.id, cron=s.cron, prompt=s.prompt,
                    one_shot=False, planned_at=planned, started_at=now, ended_at=now, outcome="skipped",
                )
                log.info("Skipping scheduled task %s for %s (%s)", s.id, agent, skipped)
                return None
        firing_id = self._db.firings.start(
            lane="schedule", topic_id=topic_id, schedule_id=s.id, cron=s.cron, prompt=s.prompt,
            one_shot=s.one_shot, planned_at=s.fire_at, started_at=now,
        )
        task = asyncio.create_task(self._fire(agent, s, firing_id, scheduled_prompt(s.prompt, now)))
        self._firings.add(task)
        task.add_done_callback(self._firings.discard)
        return task

    async def _tell_missed(self) -> None:
        """Tell agents without a heartbeat about their missed one-shots, outside quiet hours."""
        if self._report_missed is None:
            return
        agents = sorted(self._report_agents())
        if not agents or self._quiet.contains(datetime.fromtimestamp(self._clock())):
            return
        for agent in agents:
            missed = self._store.missed(agent)
            if not missed:
                continue
            try:
                await self._report_missed(agent, missed)
            except Exception as exc:
                log.exception("Could not tell %s about its missed one-shots", agent)
                self._health.fail("scheduler", f"missed one-shots of {agent}: {type(exc).__name__}: {exc}")
                continue
            self._store.mark_reported([m.id for m in missed])

    async def _fire(self, agent: str, s: Schedule, firing_id: int, prefixed: str) -> None:
        """Run the callback and end the firing with its outcome; a failure is reported to health."""
        try:
            outcome = await self._callback(agent, prefixed, firing_id=firing_id)
        except asyncio.CancelledError:
            self._db.firings.end(firing_id, "cancelled")
            raise
        except Exception as exc:
            self._db.firings.end(firing_id, "failed")
            self._health.fail("scheduler", f"{agent} {s.id}: {type(exc).__name__}: {exc}")
            log.exception("Scheduled task %s for %s failed", s.id, agent)
            return
        self._db.firings.end(firing_id, outcome or "fired")
        self._health.ok("scheduler")

    # --- The loop ---

    def _delay(self) -> float:
        nxt = self._db.schedules.next_due()
        if nxt is None:
            return MAX_SLEEP_S
        return min(max(nxt - self._clock(), 0.0), MAX_SLEEP_S)

    async def run(self, *, catch_up: bool = True) -> None:
        if catch_up:
            self.catch_up()
        try:
            while True:
                try:
                    await self.tick()
                except Exception as exc:
                    log.exception("Schedule tick failed")
                    self._health.fail("scheduler", f"tick: {type(exc).__name__}: {exc}")
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._delay())
        except asyncio.CancelledError:
            log.info("Scheduler stopped")
            raise

    def get_jobs(self) -> list[Schedule]:
        """The armed active schedules, soonest first (for ``/status``)."""
        return sorted(
            (s for s in self._db.schedules.list() if s.next_fire_at is not None and self._agent(s) is not None),
            key=lambda s: s.next_fire_at,
        )

    def start(self) -> None:
        self.catch_up()
        self._task = asyncio.create_task(self.run(catch_up=False))
        log.info("Scheduler started with %d schedules", len(self.get_jobs()))

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        for task in list(self._firings):
            task.cancel()
