"""The due-loop: arming, firing, skipping, missing, and catching up after downtime."""
import asyncio
import random
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from claude_assistant.scheduler import (
    JITTER_MAX, MAX_SLEEP_S, ONE_SHOT_GRACE_S, RECURRING_GRACE_S, Scheduler, lognormal_jitter,
    skip_chance_for,
)
from tests.fakes import schedule_state

# A Thursday, 2026-11-12 12:00 local.
T0 = datetime(2026, 11, 12, 12, 0)


class Clock:
    def __init__(self, at: datetime) -> None:
        self.now = at.timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs).total_seconds()


class NoJitter(random.Random):
    """Jitter of zero (lognormvariate) and skip rolls from a list (random)."""

    def __init__(self, rolls=()) -> None:
        super().__init__(0)
        self.rolls = list(rolls)

    def lognormvariate(self, mu, sigma):
        return 0.0

    def uniform(self, a, b):
        return a

    def random(self):
        return self.rolls.pop(0) if self.rolls else 0.99


@pytest.fixture
def clock() -> Clock:
    return Clock(T0)


@pytest.fixture
def store(tmp_path: Path):
    return schedule_state(tmp_path / "claub.sqlite3")[0]


@pytest.fixture
def callback() -> AsyncMock:
    return AsyncMock(return_value="replied")


def _scheduler(store, callback, clock, rng=None, **kwargs) -> Scheduler:
    return Scheduler(store, callback, clock=clock, rng=rng or NoJitter(), **kwargs)


def _one_shot(store, clock, at: datetime, prompt: str = "once") -> str:
    return store.create("main", cron=f"{at.minute} {at.hour} {at.day} {at.month} *", prompt=prompt,
                        one_shot=True, now=clock())["id"]


async def _fire_due(scheduler: Scheduler) -> None:
    await asyncio.gather(*await scheduler.tick())


def _firings(store):
    return store.store.firings.since(0)


def test_arming_stores_the_planned_time_plus_jitter(store, callback, clock) -> None:
    entry = _one_shot(store, clock, T0 + timedelta(hours=1))
    weekly = store.create("main", cron="0 9 * * 1", prompt="weekly", one_shot=False)["id"]
    scheduler = _scheduler(store, callback, clock, rng=random.Random(5))
    scheduler.catch_up()
    once, recurring = store.store.schedules.get(entry), store.store.schedules.get(weekly)
    assert once.fire_at == (T0 + timedelta(hours=1)).timestamp()
    assert 0 < once.next_fire_at - once.fire_at <= JITTER_MAX
    assert recurring.fire_at == datetime(2026, 11, 16, 9, 0).timestamp()  # the next Monday (standard cron)
    assert 0 < recurring.next_fire_at - recurring.fire_at <= 3300
    assert [s.id for s in scheduler.get_jobs()] == [entry, weekly]


@pytest.mark.asyncio
async def test_a_one_shot_is_done_when_its_firing_starts_and_its_firing_is_logged(store, callback, clock) -> None:
    entry = _one_shot(store, clock, T0 + timedelta(minutes=10))
    scheduler = _scheduler(store, callback, clock)
    scheduler.catch_up()
    await _fire_due(scheduler)
    callback.assert_not_awaited()  # not yet due
    clock.advance(minutes=10)
    release = asyncio.Event()

    async def turn(agent, prompt, *, firing_id):
        assert store.store.schedules.get(entry).state == "done"  # before the turn runs
        assert store.store.firings.get(firing_id).outcome == "running"
        await release.wait()
        return "replied"

    scheduler._callback = turn
    [task] = await scheduler.tick()
    await asyncio.sleep(0)
    release.set()
    await task
    [firing] = _firings(store)
    assert (firing.schedule_id, firing.outcome, firing.one_shot, firing.cron) == (entry, "replied", True, "10 12 12 11 *")
    assert firing.planned_at == clock() and firing.ended_at is not None
    assert store.list("main") == [] and store.store.schedules.get(entry) is not None  # kept, not deleted
    assert await scheduler.tick() == []  # never twice


@pytest.mark.asyncio
async def test_the_prompt_says_it_is_scheduled_and_when(store, callback, clock) -> None:
    _one_shot(store, clock, T0 + timedelta(minutes=1), prompt="water the plants")
    scheduler = _scheduler(store, callback, clock)
    scheduler.catch_up()
    clock.advance(minutes=1)
    await _fire_due(scheduler)
    agent, prompt = callback.await_args.args
    assert agent == "main"
    assert prompt == "[scheduled — current time: Thursday, November 12, 2026 at 12:01 PM] water the plants"
    assert isinstance(callback.await_args.kwargs["firing_id"], int)


@pytest.mark.asyncio
async def test_a_recurring_schedule_fires_and_is_rearmed_with_fresh_jitter(store, callback, clock) -> None:
    entry = store.create("main", cron="0 13 * * *", prompt="daily", one_shot=False, skip_chance=0.5)["id"]
    scheduler = _scheduler(store, callback, clock, rng=NoJitter(rolls=[0.9, 0.1]))
    scheduler.catch_up()
    clock.advance(hours=1)
    await _fire_due(scheduler)
    callback.assert_awaited_once()
    s = store.store.schedules.get(entry)
    assert s.state == "active" and s.fire_at == datetime(2026, 11, 13, 13, 0).timestamp()
    clock.advance(days=1)
    await _fire_due(scheduler)  # the second roll (0.1 < 0.5) skips
    callback.assert_awaited_once()
    assert [f.outcome for f in _firings(store)] == ["replied", "skipped"]
    assert store.store.schedules.get(entry).fire_at == datetime(2026, 11, 14, 13, 0).timestamp()


@pytest.mark.asyncio
async def test_a_failed_firing_is_recorded_and_reported_and_a_good_one_clears_it(store, clock) -> None:
    from claude_assistant.health import Health
    health = Health()
    callback = AsyncMock(side_effect=[RuntimeError("connector gone"), "replied"])
    scheduler = _scheduler(store, callback, clock, health=health)
    _one_shot(store, clock, T0 + timedelta(minutes=1))
    _one_shot(store, clock, T0 + timedelta(minutes=2))
    scheduler.catch_up()
    clock.advance(minutes=1)
    await _fire_due(scheduler)
    state = health.snapshot()["scheduler"]
    assert state["ok"] is False and "connector gone" in state["error"]
    clock.advance(minutes=1)
    await _fire_due(scheduler)
    assert health.snapshot()["scheduler"]["ok"] is True
    assert [f.outcome for f in _firings(store)] == ["failed", "replied"]


def test_schedules_of_agents_not_running_here_are_left_alone(store, callback, clock) -> None:
    store.create("deleted_agent", cron="0 9 * * *", prompt="orphan", one_shot=False)
    scheduler = _scheduler(store, callback, clock, valid_agents={"main"})
    scheduler.catch_up()
    assert scheduler.get_jobs() == []
    assert store.store.schedules.list()[0].next_fire_at is None


def test_add_job_arms_at_once_and_wakes_the_loop(store, callback, clock) -> None:
    scheduler = _scheduler(store, callback, clock)
    scheduler._wake.clear()
    entry = store.create("main", cron="0 9 * * *", prompt="x", one_shot=False)
    scheduler.add_job("main", entry["id"], "0 9 * * *", "x", one_shot=False)
    assert scheduler._wake.is_set() and [s.id for s in scheduler.get_jobs()] == [entry["id"]]
    store.delete("main", entry["id"])
    scheduler.remove_job("main", entry["id"])
    assert scheduler.get_jobs() == []


def test_the_loop_sleeps_until_the_earliest_firing_at_most_a_minute(store, callback, clock) -> None:
    scheduler = _scheduler(store, callback, clock)
    assert scheduler._delay() == MAX_SLEEP_S
    _one_shot(store, clock, T0 + timedelta(minutes=3))
    scheduler.catch_up()
    assert scheduler._delay() == MAX_SLEEP_S
    clock.advance(seconds=150)
    assert scheduler._delay() == 30


@pytest.mark.asyncio
async def test_the_loop_runs_and_stops(store, callback) -> None:
    scheduler = Scheduler(store, callback, rng=NoJitter())
    store.store.schedules.create(
        store.store.topics.id_of("main"), kind="once", cron="* * * * *", prompt="soon", fire_at=time.time() + 0.2,
    )
    scheduler.start()
    for _ in range(100):
        if callback.await_count:
            break
        await asyncio.sleep(0.02)
    scheduler.stop()
    callback.assert_awaited_once()


# --- Review focus 3: the bot down across a one-shot's time ---


@pytest.mark.asyncio
@pytest.mark.parametrize(("down", "fires"), [(timedelta(minutes=5), True), (timedelta(hours=5), True),
                                              (timedelta(days=3), False)])
async def test_a_one_shot_missed_while_down_fires_late_or_is_missed(store, callback, clock, down, fires) -> None:
    entry = _one_shot(store, clock, T0 + timedelta(minutes=30))
    _scheduler(store, callback, clock).catch_up()  # armed, then the bot goes down
    clock.advance(minutes=30)
    clock.advance(seconds=down.total_seconds())
    scheduler = _scheduler(store, callback, clock)  # the restart
    scheduler.catch_up()
    await _fire_due(scheduler)
    [firing] = _firings(store)
    if fires:
        callback.assert_awaited_once()
        assert store.store.schedules.get(entry).state == "done" and firing.outcome == "replied"
    else:
        callback.assert_not_awaited()
        assert store.store.schedules.get(entry).state == "missed" and firing.outcome == "missed"
        assert firing.planned_at == (T0 + timedelta(minutes=30)).timestamp()
        assert [s.id for s in store.missed("main")] == [entry]  # the heartbeat tells the agent
    assert ONE_SHOT_GRACE_S == 24 * 3600


@pytest.mark.asyncio
@pytest.mark.parametrize(("down", "fires"), [(timedelta(minutes=90), True), (timedelta(hours=3), False)])
async def test_a_recurring_schedule_overdue_at_startup_fires_once_only_if_recent(
    store, callback, clock, down, fires,
) -> None:
    entry = store.create("main", cron="30 12 * * *", prompt="daily", one_shot=False)["id"]
    _scheduler(store, callback, clock).catch_up()
    clock.advance(minutes=30)
    clock.advance(seconds=down.total_seconds())
    scheduler = _scheduler(store, callback, clock)
    scheduler.catch_up()
    await _fire_due(scheduler)
    assert callback.await_count == (1 if fires else 0)
    assert store.store.schedules.get(entry).fire_at == datetime(2026, 11, 13, 12, 30).timestamp()
    await _fire_due(scheduler)
    assert callback.await_count == (1 if fires else 0)  # once, not once per missed day
    assert RECURRING_GRACE_S == 2 * 3600


# --- Jitter and the skip chance ---


def test_one_shot_jitter_averages_six_minutes() -> None:
    random.seed(1234)
    delays = [lognormal_jitter() for _ in range(20_000)]
    assert 5.7 * 60 < statistics.mean(delays) < 6.2 * 60
    assert max(delays) <= JITTER_MAX == 15 * 60


def _main_skip_rate(weekdays: list[int], firings: int, rng: random.Random) -> float:
    """main's ``_should_skip_human`` (weekday weight, streak, beta roll), run over *firings* firings."""
    weights = {0: 1.35, 1: 0.80, 2: 0.75, 3: 0.85, 4: 1.10, 5: 1.40, 6: 1.30}
    streak = skips = 0
    for n in range(firings):
        p = 0.19 * weights[weekdays[n % len(weekdays)]]
        shift = min(abs(streak), int(0.12 / 0.03)) * 0.03
        p = p - shift if streak > 0 else p + shift if streak < 0 else p
        p = max(0.05, min(0.60, p))
        if rng.betavariate(2.0, 5.0) < p:
            skips += 1
            streak = min(streak, 0) - 1
        else:
            streak = max(streak, 0) + 1
    return skips / firings


@pytest.mark.parametrize(("cron", "weekdays", "about"), [
    ("0 9 * * *", [0, 1, 2, 3, 4, 5, 6], 0.22),
    ("0 9 * * 1-5", [0, 1, 2, 3, 4], 0.15),
    ("30 8 * * 3", [2], 0.05),
    ("0 10 * * 0,6", [5, 6], 0.44),
])
def test_a_schedule_skips_as_often_as_main_skipped_its_cron(cron, weekdays, about) -> None:
    """MF4c: the flat skip chance is main's long-run rate for that cron, streak included."""
    rate = _main_skip_rate(weekdays, 200_000, random.Random(7))
    assert abs(skip_chance_for(cron) - rate) <= 0.01
    assert abs(skip_chance_for(cron) - about) <= 0.015


# --- Review fixes ---


@pytest.mark.asyncio
async def test_a_due_schedule_of_an_agent_gone_from_the_config_never_makes_the_loop_spin(store, callback, clock) -> None:
    """MF3: disarmed, so the loop sleeps; it is armed again when its agent is back."""
    entry = store.create("coach", cron="* * * * *", prompt="orphan", one_shot=False)["id"]
    _scheduler(store, callback, clock).catch_up()  # armed while the agent was configured
    clock.advance(minutes=5)
    scheduler = _scheduler(store, callback, clock, valid_agents={"main"})
    assert await scheduler.tick() == []
    assert scheduler._delay() > 0 and store.store.schedules.get(entry).next_fire_at is None
    callback.assert_not_awaited()
    back = _scheduler(store, callback, clock, valid_agents={"main", "coach"})
    back.catch_up()
    assert [s.id for s in back.get_jobs()] == [entry]


@pytest.mark.asyncio
async def test_a_schedule_that_raises_is_disarmed_and_the_others_still_fire(store, callback, clock, monkeypatch,
                                                                           caplog) -> None:
    """SF9: one bad schedule neither stops the tick nor makes the loop spin."""
    from claude_assistant import scheduler as scheduler_module
    from claude_assistant.health import Health
    bad = store.create("main", cron="0 13 * * *", prompt="bad", one_shot=False)["id"]
    good = _one_shot(store, clock, T0 + timedelta(minutes=30))
    health = Health()
    scheduler = _scheduler(store, callback, clock, health=health)
    scheduler.catch_up()
    real = scheduler_module.next_fire_ts

    def failing(cron, after, tz=None):
        if cron == "0 13 * * *":
            raise ValueError("cannot advance")
        return real(cron, after, tz)

    monkeypatch.setattr(scheduler_module, "next_fire_ts", failing)
    clock.advance(hours=1)
    await _fire_due(scheduler)
    callback.assert_awaited_once()
    assert store.store.schedules.get(good).state == "done"
    assert store.store.schedules.get(bad).next_fire_at is None and scheduler._delay() > 0
    assert "Schedule %s for main (0 13 * * *) disarmed: ValueError: cannot advance" % bad in caplog.text


@pytest.mark.asyncio
async def test_firings_left_running_are_interrupted_at_startup_and_cancelled_ones_say_so(store, clock) -> None:
    """SF2: no phantom running firings, and neither counts as fired."""
    entry = _one_shot(store, clock, T0 + timedelta(minutes=1))
    started = asyncio.Event()

    async def turn(agent, prompt, *, firing_id):
        started.set()
        await asyncio.Event().wait()

    scheduler = _scheduler(store, turn, clock)
    scheduler.catch_up()
    clock.advance(minutes=1)
    [task] = await scheduler.tick()
    await started.wait()
    scheduler.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [f.outcome for f in _firings(store)] == ["cancelled"]
    orphan = store.store.firings.start(lane="schedule", topic_id=store.store.schedules.get(entry).topic_id,
                                       schedule_id=entry, started_at=clock())  # a crash mid-turn
    _scheduler(store, turn, clock).catch_up()
    assert store.store.firings.get(orphan).outcome == "interrupted"
    from claude_assistant.firing_history import FiringHistory
    assert all(e["skipped"] for e in FiringHistory(store.store).recent_for_agent("main", days=1, kind="schedule"))


@pytest.mark.asyncio
async def test_one_firing_of_a_schedule_at_a_time(store, clock) -> None:
    """N1, as max_instances=1 did: a time that comes while the last firing still runs is skipped."""
    entry = store.create("main", cron="*/5 * * * *", prompt="often", one_shot=False)["id"]
    release = asyncio.Event()
    calls = []

    async def turn(agent, prompt, *, firing_id):
        calls.append(firing_id)
        await release.wait()
        return "replied"

    scheduler = _scheduler(store, turn, clock)
    scheduler.catch_up()
    clock.advance(minutes=5)
    [first] = await scheduler.tick()
    await asyncio.sleep(0)
    clock.advance(minutes=5)
    assert await scheduler.tick() == []
    release.set()
    await first
    assert [f.outcome for f in _firings(store)] == ["replied", "skipped"] and len(calls) == 1
    assert store.store.schedules.get(entry).next_fire_at > clock()


@pytest.mark.asyncio
async def test_an_agent_without_a_heartbeat_is_told_of_missed_one_shots_outside_quiet_hours(store, callback) -> None:
    """N3: through report_missed (its channel), once, and never in quiet hours."""
    from claude_assistant.quiet_hours import QuietHours
    night = Clock(datetime(2026, 11, 12, 3, 0))
    entry = _one_shot(store, night, datetime(2026, 11, 10, 9, 0) + timedelta(days=365))
    store.store.schedules.arm(entry, fire_at=datetime(2026, 11, 10, 9, 0).timestamp(),
                              next_fire_at=datetime(2026, 11, 10, 9, 0).timestamp())
    told = AsyncMock()
    scheduler = _scheduler(store, callback, night, report_missed=told, report_agents=lambda: {"main"}, quiet=QuietHours())
    await scheduler.tick()
    assert store.store.schedules.get(entry).state == "missed"
    told.assert_not_awaited()  # 3 AM: quiet hours
    night.advance(hours=4)
    await scheduler.tick()
    told.assert_awaited_once()
    agent, missed = told.await_args.args
    assert agent == "main" and [s.id for s in missed] == [entry]
    assert store.store.schedules.get(entry).state == "done"
    await scheduler.tick()
    told.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_dst_fall_back_fires_a_daily_schedule_once(store, callback, monkeypatch) -> None:
    """SF1: re-armed in the zone, a 1:30 schedule is not fired again in the repeated hour."""
    from zoneinfo import ZoneInfo
    monkeypatch.setenv("TZ", "America/New_York")
    tz = ZoneInfo("America/New_York")
    clock = Clock(datetime(2026, 11, 1, 0, 0, tzinfo=tz))
    entry = store.create("main", cron="30 1 * * *", prompt="night", one_shot=False, now=clock())["id"]
    scheduler = _scheduler(store, callback, clock)
    scheduler.catch_up()
    for _ in range(4 * 60):  # minute by minute through the night, both 1 AMs included
        clock.advance(minutes=1)
        await _fire_due(scheduler)
    assert callback.await_count == 1
    assert store.store.schedules.get(entry).fire_at == datetime(2026, 11, 2, 1, 30, tzinfo=tz).timestamp()


def test_a_topic_made_after_start_has_its_schedules_armed(store, callback, clock) -> None:
    """``valid_agents`` is a live container (``AgentRuntime.known``): a label that appears later is valid at once."""
    from claude_assistant.agent_runtime import Labels

    labels = ["main"]
    scheduler = _scheduler(store, callback, clock, valid_agents=Labels(lambda: list(labels)))
    entry = store.create("coach", cron="0 9 * * *", prompt="hi", one_shot=False)["id"]
    scheduler.catch_up()
    assert scheduler.get_jobs() == []
    labels.append("coach")  # its topic is made (or reopened) while the bot runs
    scheduler.add_job("coach", entry, "0 9 * * *", "hi", one_shot=False)
    scheduler.catch_up()
    assert [s.id for s in scheduler.get_jobs()] == [entry]
