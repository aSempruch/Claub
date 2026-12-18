import asyncio
import random
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_assistant.heartbeat import (
    HEARTBEAT_MAX_INTERVAL_S,
    HEARTBEAT_MIN_INTERVAL_S,
    draw_interval_s,
)
from claude_assistant.quiet_hours import QuietHours


def test_interval_within_clamps() -> None:
    rng = random.Random(42)
    for _ in range(500):
        s = draw_interval_s(90, rng=rng)
        assert HEARTBEAT_MIN_INTERVAL_S <= s <= HEARTBEAT_MAX_INTERVAL_S


def test_interval_varies() -> None:
    rng = random.Random(42)
    draws = {round(draw_interval_s(90, rng=rng)) for _ in range(50)}
    assert len(draws) > 40  # essentially all distinct — no fixed cadence


def test_interval_scales_with_median() -> None:
    rng = random.Random(42)
    small = sorted(draw_interval_s(45, rng=rng) for _ in range(500))[250]
    rng = random.Random(42)
    large = sorted(draw_interval_s(180, rng=rng) for _ in range(500))[250]
    assert small < large


def test_quiet_hours_untouched_outside_window() -> None:
    rng = random.Random(1)
    t = datetime(2026, 8, 14, 14, 30)
    assert QuietHours().displace(t, rng=rng) == t
    edge_1am = datetime(2026, 8, 14, 1, 30)
    assert QuietHours().displace(edge_1am, rng=rng) == edge_1am  # 1 AM hour allowed


def test_quiet_hours_pushes_past_six() -> None:
    rng = random.Random(1)
    for hour in (2, 3, 4, 5):
        t = datetime(2026, 8, 14, hour, 15)
        out = QuietHours().displace(t, rng=rng)
        assert out.date() == t.date()
        assert out.hour >= 6
        assert out.hour < 8  # 6 AM + up to ~1h jitter


def test_quiet_hours_result_is_jittered() -> None:
    rng = random.Random(7)
    t = datetime(2026, 8, 14, 3, 0)
    outs = {QuietHours().displace(t, rng=rng) for _ in range(20)}
    assert len(outs) > 15  # not a fixed 6:00 landing


from claude_assistant.firing_history import FiringHistory
from claude_assistant.heartbeat import HeartbeatLoop
from claude_assistant.schedule_store import ScheduleStore


@pytest.fixture
def hb_env(tmp_path: Path):
    from tests.fakes import schedule_state
    store, history = schedule_state(tmp_path / "claub.sqlite3")
    escalate = AsyncMock()
    loop = HeartbeatLoop(agent_name="main", median_minutes=90, store=store, history=history, escalate=escalate)
    return store, history, escalate, loop


def _fired(history: FiringHistory, hours_ago: float, agent: str = "main") -> None:
    """Record a schedule firing *hours_ago*."""
    from datetime import timedelta
    history.record(agent, "s1", "0 9 * * *", "p", one_shot=True, fired_at=datetime.now() - timedelta(hours=hours_ago))


@pytest.mark.asyncio
async def test_beat_ended_chain_asks_the_agent_once_as_unseen_upkeep(hb_env) -> None:
    from datetime import timedelta
    store, history, escalate, loop = hb_env
    _fired(history, 30)  # past any grace, nothing pending
    await loop.beat()
    escalate.assert_awaited_once()
    agent, reason = escalate.await_args.args
    assert agent == "main" and "schedule chain ended" in reason.lower() and "[NO_POST]" in reason
    assert escalate.await_args.kwargs == {}
    [wake] = history.recent_for_agent("main", kind="heartbeat")
    assert wake["schedule_id"] == "chain"

    await loop.beat()  # it scheduled nothing: declined, so not asked again
    escalate.assert_awaited_once()

    # It did schedule something after all, which fired after the question and
    # left nothing pending again: once that grace passes, it is asked again.
    history.store.db.execute(
        "UPDATE firings SET started_at=? WHERE lane='chain'", ((datetime.now() - timedelta(hours=25)).timestamp(),),
    )
    _fired(history, 21)
    await loop.beat()
    assert escalate.await_count == 2


@pytest.mark.asyncio
async def test_beat_with_schedules_off_never_asks_about_the_chain(hb_env) -> None:
    store, history, escalate, _ = hb_env
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=store, history=history,
        escalate=escalate, schedules=False,
    )
    _fired(history, 30)  # the chain has ended, but the agent has no schedule tools
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_ended_chain_waits_out_its_grace(hb_env) -> None:
    store, history, escalate, loop = hb_env
    _fired(history, 1)
    await loop.beat()
    escalate.assert_not_awaited()


def test_chain_grace_is_drawn_from_the_firing() -> None:
    from claude_assistant.heartbeat import chain_grace_s
    graces = {chain_grace_s("main", f"2026-10-{d:02d}T09:00:00") for d in range(1, 29)}
    assert len(graces) == 28 and all(4 * 3600 <= g <= 20 * 3600 for g in graces)
    assert chain_grace_s("main", "2026-10-01T09:00:00") == chain_grace_s("main", "2026-10-01T09:00:00")


@pytest.mark.asyncio
async def test_beat_with_nothing_to_do_wakes_no_one_and_calls_no_model(hb_env, tmp_path: Path, caplog) -> None:
    """A beat is code only: a live chain, no tidy-up due and a leftover HEARTBEAT.md wake nobody and run no CLI."""
    import logging
    store, history, escalate, loop = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (tmp_path / "HEARTBEAT.md").write_text("- Thursdays: check the thing\n")
    with caplog.at_level(logging.INFO), patch("asyncio.create_subprocess_exec", AsyncMock()) as spawn:
        await loop.beat()
    escalate.assert_not_awaited()
    spawn.assert_not_awaited()
    assert any("Heartbeat beat for main" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_beat_no_history_no_escalation(hb_env) -> None:
    # Agent that has never fired (no chain to be dead) stays quiet.
    store, history, escalate, loop = hb_env
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_escalation_cap_drops_fifth(hb_env) -> None:
    store, history, escalate, loop = hb_env
    for _ in range(4):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    _fired(history, 21)  # ended chain
    await loop.beat()
    escalate.assert_not_awaited()  # capped
    assert history.count_recent_kind("main", "heartbeat", hours=24) == 4  # not recorded


@pytest.mark.asyncio
async def test_beat_tells_the_agent_about_missed_one_shots_once(hb_env, monkeypatch) -> None:
    """A one-shot the due-loop marked missed (the bot was down over a day) is reported, then done."""
    from claude_assistant import heartbeat
    store, history, escalate, loop = hb_env

    class Afternoon(datetime):
        """Today at 15:00, so the test does not wait out quiet hours when it runs at night."""
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz).replace(hour=15, minute=0, second=0, microsecond=0)

    monkeypatch.setattr(heartbeat, "datetime", Afternoon)
    store.create("main", cron="0 9 20 12 *", prompt="still pending", one_shot=True)
    entry = store.create("main", cron="0 9 1 1 *", prompt="check the  visa  deadline", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")
    await loop.beat()
    escalate.assert_awaited_once()
    agent, reason = escalate.await_args.args
    assert agent == "main" and "did not fire" in reason and "check the visa deadline" in reason
    assert "[NO_POST]" in reason and escalate.await_args.kwargs == {}
    assert store.missed("main") == [] and store.store.schedules.get(entry["id"]).state == "done"
    [wake] = history.recent_for_agent("main", kind="heartbeat")
    assert wake["schedule_id"] == "missed"
    await loop.beat()
    escalate.assert_awaited_once()  # told once


@pytest.mark.asyncio
async def test_missed_one_shots_wait_out_quiet_hours(hb_env, monkeypatch) -> None:
    """As every wake does: a beat in quiet hours does not tell the agent."""
    from claude_assistant import heartbeat
    store, history, escalate, loop = hb_env
    entry = store.create("main", cron="0 9 1 1 *", prompt="missed", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")

    class Night(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 14, 3, 0)

    monkeypatch.setattr(heartbeat, "datetime", Night)
    assert await loop._check_missed() is False
    escalate.assert_not_awaited()
    assert [s.id for s in store.missed("main")] == [entry["id"]]


@pytest.mark.asyncio
async def test_missed_one_shots_wait_while_wakes_are_capped(hb_env) -> None:
    store, history, escalate, loop = hb_env
    for _ in range(4):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    entry = store.create("main", cron="0 9 1 1 *", prompt="missed", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")
    await loop.beat()
    escalate.assert_not_awaited()
    assert [s.id for s in store.missed("main")] == [entry["id"]]  # still to tell


@pytest.mark.asyncio
async def test_run_skip_roll_skips_beat() -> None:
    # rng.random() < 0.20 -> skip: beat() must not be called for that cycle.
    class FixedRng(random.Random):
        def random(self):
            return 0.0  # always below skip prob

        def lognormvariate(self, mu, sigma):
            return 60.0  # fixed interval; must override — the base class's
                         # implementation would loop forever with random()==0.0

        def uniform(self, a, b):
            return a

    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=MagicMock(), history=MagicMock(),
        escalate=AsyncMock(), rng=FixedRng(),
    )
    loop.beat = AsyncMock()
    with patch("claude_assistant.heartbeat.asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])):
        with pytest.raises(asyncio.CancelledError):
            await loop.run()
    loop.beat.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_tidies_memory_when_due_and_stops_there(tmp_path: Path) -> None:
    import time as _time
    from claude_assistant.archive import ArchiveRegistry
    from claude_assistant.memory_tidy import IDLE_S, MIN_NEW_CHARS
    from tests.fakes import Said, schedule_state

    schedules, firings = schedule_state(tmp_path / "claub.sqlite3")
    store = schedules.store
    archive = ArchiveRegistry(store).get("main")
    Said(store).record("111", "chat", "user", "x" * MIN_NEW_CHARS, at=_time.time() - IDLE_S - 60)
    tidy = AsyncMock()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=schedules,
        history=firings, escalate=AsyncMock(),
        archive=archive, tidy=tidy,
    )
    await loop.beat()
    tidy.assert_awaited_once_with("main")

    Said(store).record("t", "memory", "user", "tidy")
    await loop.beat()
    tidy.assert_awaited_once()  # not due again right after a tidy-up
    store.close()


@pytest.mark.asyncio
async def test_run_reports_each_beat_to_health() -> None:
    from claude_assistant.health import Health

    class NoSkipRng(random.Random):
        def random(self):
            return 0.99  # never skips

        def lognormvariate(self, mu, sigma):
            return 60.0

        def uniform(self, a, b):
            return a

    health = Health()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=MagicMock(), history=MagicMock(),
        escalate=AsyncMock(), rng=NoSkipRng(), health=health,
    )
    seen = []

    async def beat():
        if not seen:
            seen.append("fail")
            raise RuntimeError("beat crashed")
        seen.append(health.snapshot()["heartbeat:main"]["ok"])

    loop.beat = beat
    with patch("claude_assistant.heartbeat.asyncio.sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()])):
        with pytest.raises(asyncio.CancelledError):
            await loop.run()
    assert seen == ["fail", False, True]
    assert health.snapshot()["heartbeat:main"]["ok"] is True
