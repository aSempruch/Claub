"""Randomized per-agent heartbeat lane: Claub's own upkeep for an agent.

Design: docs/superpowers/specs/2026-08-13-scheduling-v2-design.md; the memory
tidy-up check: docs/superpowers/specs/2026-10-15-conversation-memory-design.md.

Every check is code, never a model call: one-shots missed while the bot was
down, a schedule chain that ended, a memory tidy-up. What an agent wants to be
woken for at a time is its own one-shot schedule (2026-12-17: the HEARTBEAT.md
checklist and its small-model triage were removed; they woke agents for
nothing).

No cron expressions here by design — every next-beat time is drawn fresh from
a lognormal distribution, a skip roll makes streaks impossible, and the
instance's quiet hours (``quiet_hours.py``, shared with the schedule lane)
displace draws past the window's end with fresh jitter. Next-beat times are
held in memory only; a restart re-draws rather than resumes.

The interval clamps are env-overridable (CLAUB_HEARTBEAT_MIN_INTERVAL_S /
CLAUB_HEARTBEAT_MAX_INTERVAL_S) so empirical soak tests can compress time;
production leaves them unset.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from claude_assistant.archive import ConversationArchive
from claude_assistant.firing_history import FiringHistory
from claude_assistant.health import Health
from claude_assistant.memory_tidy import tidy_due
from claude_assistant.quiet_hours import QuietHours
from claude_assistant.schedule_store import ScheduleStore

log = logging.getLogger(__name__)

HEARTBEAT_MIN_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MIN_INTERVAL_S", 30 * 60))
HEARTBEAT_MAX_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MAX_INTERVAL_S", 3 * 3600))
HEARTBEAT_SIGMA = 0.5
HEARTBEAT_SKIP_PROB = 0.20
MAX_HEARTBEAT_ESCALATIONS_PER_DAY = 4

# After an agent's schedule chain ends, it is asked to rebuild it once, between
# these many hours after the last firing.
CHAIN_GRACE_HOURS = (4.0, 20.0)
# Firing-history schedule_id of that question, so it is asked once per chain.
CHAIN_WAKE_ID = "chain"
# Firing-history schedule_id of telling the agent about one-shots missed while the bot was down.
MISSED_WAKE_ID = "missed"


def chain_grace_s(agent: str, last_fired: str) -> float:
    """How long after *last_fired* the agent is asked about its ended chain.

    Drawn from the firing itself, so a restart keeps the same wait.
    """
    return random.Random(f"{agent}|{last_fired}").uniform(*CHAIN_GRACE_HOURS) * 3600


def draw_interval_s(median_minutes: int, rng: random.Random = random) -> float:
    """Lognormal interval around *median_minutes*, clamped to [30 min, 3 h]."""
    mu = math.log(median_minutes * 60)
    raw = rng.lognormvariate(mu, HEARTBEAT_SIGMA)
    return min(max(raw, HEARTBEAT_MIN_INTERVAL_S), HEARTBEAT_MAX_INTERVAL_S)


def missed_one_shots_text(missed: list, *, for_user: bool = False) -> str:
    """What an agent (or, for one without a heartbeat, its user) is told about one-shots that never fired."""
    lines = "\n".join(
        f"- `{s.cron}`, due {datetime.fromtimestamp(s.fire_at):%Y-%m-%d %H:%M}: {' '.join(s.prompt.split())[:120]}"
        for s in missed
    )
    if for_user:
        return (
            f"{len(missed)} one-shot schedule(s) did not fire: the bot was down when they were due, "
            f"over a day ago, so they were not run late.\n{lines}"
        )
    return (
        f"{len(missed)} of your one-shot schedule(s) did not fire: the bot was down when they were due, "
        f"over a day ago, so they were not run late.\n{lines}\n"
        f"Decide whether each is still worth doing: reschedule what is, and let the rest go. This "
        f"reminder is internal upkeep the user never sees: if you have nothing worth telling them, "
        f"reply [NO_POST]."
    )


class HeartbeatLoop:
    """One randomized heartbeat loop for one agent.

    run() sleeps a freshly drawn interval each cycle, rolls the skip die, and
    on a non-skip runs beat(): a list of checks, each a reason to wake the
    agent, cheapest first. Never raises out of run() except CancelledError.
    """

    def __init__(
        self,
        agent_name: str,
        median_minutes: int,
        store: ScheduleStore,
        history: FiringHistory,
        escalate: Callable[..., Awaitable[None]],
        rng: random.Random = random,
        archive: ConversationArchive | None = None,
        tidy: Callable[[str], Awaitable[None]] | None = None,
        quiet: QuietHours = QuietHours(),
        health: Health | None = None,
        schedules: bool = True,
    ) -> None:
        self.agent_name = agent_name
        # ``schedules.enabled``: off, the agent has no schedule tools, so the
        # missed-schedule and chain checks have nothing to ask it for.
        self._schedules = schedules
        self.median_minutes = median_minutes
        self._store = store
        self._history = history
        self._escalate = escalate
        self._rng = rng
        self._archive = archive
        self._tidy = tidy
        self._quiet = quiet
        # Each beat reports to ``heartbeat:<agent>``.
        self._health = health or Health()

    async def run(self) -> None:
        while True:
            interval = draw_interval_s(self.median_minutes, rng=self._rng)
            fire_at = self._quiet.displace(
                datetime.now() + timedelta(seconds=interval), rng=self._rng
            )
            await asyncio.sleep(max((fire_at - datetime.now()).total_seconds(), 0))
            if self._rng.random() < HEARTBEAT_SKIP_PROB:
                log.info("Heartbeat skip for %s", self.agent_name)
                continue
            try:
                await self.beat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Heartbeat beat failed for %s", self.agent_name)
                self._health.fail(f"heartbeat:{self.agent_name}", f"{type(exc).__name__}: {exc}")
            else:
                self._health.ok(f"heartbeat:{self.agent_name}")

    async def beat(self) -> None:
        """Run the checks in order; the first one that acts ends the beat.

        One action per beat, so an agent is never woken for several things
        at once; whatever else is due waits for a later beat.
        """
        log.info("Heartbeat beat for %s", self.agent_name)
        checks = (self._check_missed, self._check_chain) if self._schedules else ()
        for check in (*checks, self._check_memory):
            if await check():
                return

    async def _check_chain(self) -> bool:
        """Free: ask the agent to rebuild its schedule chain once it has ended.

        Ended means one of its schedules fired in the last week and none is
        pending. The agent is asked a random 4-20 hours after that last
        firing, and only once: if it schedules nothing, it has declined, and
        is not asked again until one of its own schedules fires. Both facts
        come from the firing history, so a restart changes neither.
        """
        if self._store.list(self.agent_name):
            return False
        now = datetime.now()
        fires = self._history.recent_for_agent(self.agent_name, days=7, kind="schedule")
        if not fires:
            return False
        last = max(e["fired_at"] for e in fires)
        last_at = datetime.fromisoformat(last)
        if (now - last_at).total_seconds() < chain_grace_s(self.agent_name, last):
            return False
        asked = any(
            e.get("schedule_id") == CHAIN_WAKE_ID and datetime.fromisoformat(e["fired_at"]) > last_at
            for e in self._history.recent_for_agent(self.agent_name, days=7, kind="heartbeat")
        )
        if asked:
            return False
        reason = (
            f"Your schedule chain ended: your last scheduled check-in fired {last[:16]} "
            f"and nothing is pending. Review your memory and decide your own next "
            f"check-in cadence: create the one-shot(s) you actually need, or none if "
            f"you genuinely have no ongoing work, and you won't be asked again until "
            f"one of your own schedules fires. This reminder is internal upkeep the "
            f"user never sees: if you have nothing worth telling them, reply "
            f"[NO_POST]; otherwise reply as a normal check-in, without mentioning this "
            f"reminder or your scheduling."
        )
        await self._try_escalate(reason, wake_id=CHAIN_WAKE_ID)
        return True

    async def _check_missed(self) -> bool:
        """Free: tell the agent about one-shots that were missed while the bot was down.

        The due-loop marks a one-shot ``missed`` when it was overdue by more
        than a day; the agent is told once, then those are done.
        """
        missed = self._store.missed(self.agent_name)
        if not missed or self._quiet.contains(datetime.now()):
            return False  # in quiet hours they wait for a later beat, as every wake does
        reason = missed_one_shots_text(missed)
        if await self._try_escalate(reason, wake_id=MISSED_WAKE_ID):
            self._store.mark_reported([s.id for s in missed])
            return True
        return False

    async def _check_memory(self) -> bool:
        """Free: tidy the memory notes when enough was said since the last tidy-up."""
        if self._archive is None or self._tidy is None:
            return False
        if not tidy_due(self._archive, time.time()):
            return False
        log.info("Heartbeat memory tidy-up for %s", self.agent_name)
        await self._tidy(self.agent_name)
        return True

    async def _try_escalate(self, reason: str, wake_id: str) -> bool:
        """Wake the agent for *reason*, within the daily cap.

        Returns whether the agent was woken.
        """
        count = self._history.count_recent_kind(self.agent_name, "heartbeat", hours=24)
        if count >= MAX_HEARTBEAT_ESCALATIONS_PER_DAY:
            log.warning(
                "Heartbeat escalation for %s dropped (cap %d/24h reached): %s",
                self.agent_name, MAX_HEARTBEAT_ESCALATIONS_PER_DAY, reason,
            )
            return False
        self._history.record(
            self.agent_name, wake_id, "", reason, one_shot=True, kind="heartbeat"
        )
        await self._escalate(self.agent_name, reason)
        return True
