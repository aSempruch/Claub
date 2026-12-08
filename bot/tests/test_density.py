from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_assistant.firing_history import FiringHistory
from claude_assistant.mcp_server import (
    MAX_FIRINGS_PER_AGENT_PER_DAY,
    MAX_FIRINGS_PER_AGENT_PER_WEEK,
    MAX_FIRINGS_PER_DAY,
    MAX_FIRINGS_PER_WEEK,
    check_quiet_hours,
    check_schedule_density,
)
from claude_assistant.schedule_store import ScheduleStore


@pytest.fixture
def state(tmp_path: Path):
    from tests.fakes import schedule_state
    return schedule_state(tmp_path / "claub.sqlite3")


@pytest.fixture
def store(state) -> ScheduleStore:
    return state[0]


@pytest.fixture
def history(state) -> FiringHistory:
    return state[1]


def test_constants() -> None:
    assert MAX_FIRINGS_PER_AGENT_PER_DAY == 6
    assert MAX_FIRINGS_PER_AGENT_PER_WEEK == 30
    assert MAX_FIRINGS_PER_DAY == 20
    assert MAX_FIRINGS_PER_WEEK == 100


# check_schedule_density only counts a one-shot if croniter's next occurrence
# of its cron falls inside DENSITY_HORIZON_DAYS (120 days) of "now" — a fixed
# day/month (e.g. "28 12") silently drifts outside that horizon for roughly a
# third of the year (any date after ~120 days before it), at which point the
# schedule projects to an empty fire list and every check below would pass
# vacuously. Derive a day/month that is always ~30 days out instead.
_FUTURE = datetime.now() + timedelta(days=30)
_DAY, _MONTH = _FUTURE.day, _FUTURE.month


def test_per_agent_daily_limit_rejects_seventh(store, history) -> None:
    # 6 one-shots for main today at distinct hours fills main's daily budget.
    for hour in (8, 9, 10, 11, 12, 13):
        store.create("main", cron=f"0 {hour} {_DAY} {_MONTH} *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "main", f"0 14 {_DAY} {_MONTH} *", one_shot=True)
    assert err is not None and "your schedules" in err


def test_other_agent_unaffected_by_full_agent(store, history) -> None:
    # main is at its per-agent cap, but journalist's creation must succeed
    # (global total is 7 < 20).
    for hour in (8, 9, 10, 11, 12, 13):
        store.create("main", cron=f"0 {hour} {_DAY} {_MONTH} *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "journalist", f"0 14 {_DAY} {_MONTH} *", one_shot=True)
    assert err is None


def test_global_backstop_rejects(store, history) -> None:
    # 20 fires already exist across 4 agents on one day (5 each, under the
    # per-agent cap of 6); the 21st anywhere trips the global layer.
    hours = [6, 7, 8, 9, 10]
    for i, agent in enumerate(("a", "b", "c", "d")):
        for j, hour in enumerate(hours):
            store.create(agent, cron=f"{i * 10} {hour} {_DAY} {_MONTH} *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "e", f"0 14 {_DAY} {_MONTH} *", one_shot=True)
    assert err is not None and "global" in err


def test_heartbeat_history_excluded(store, history) -> None:
    # A day of heartbeat escalations must not consume schedule budget. The
    # new one-shot must land near "now" (like the heartbeat entries, whose
    # fired_at is real datetime.now()) — otherwise the test would pass
    # vacuously just because the windows never overlap, without actually
    # exercising the heartbeat-kind exclusion.
    for _ in range(10):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    err = check_schedule_density(store, history, "main", "0 9 * * *", one_shot=True)
    assert err is None


def test_own_history_counts_against_agent(store, history) -> None:
    # 6 schedule firings today in history fill main's rolling daily window.
    # The new one-shot must land near "now" (like the history entries, whose
    # fired_at is real datetime.now()) for the two to share a sliding window.
    for _ in range(6):
        history.record("main", "s", "0 9 * * *", "p", one_shot=True)
    err = check_schedule_density(store, history, "main", "0 23 * * *", one_shot=True)
    assert err is not None and "your schedules" in err


# --- Pre-existing scenarios, adapted to the two-layer thresholds (6/30 per
# agent, 20/100 global). The old signature took explicit max_per_day /
# max_per_week overrides to isolate behavior from the production constants —
# that override is gone, so each test below is restructured to trip (or stay
# under) the real thresholds directly. ---


def test_empty_store_passes(store: ScheduleStore, history: FiringHistory) -> None:
    result = check_schedule_density(store, history, "main", "0 9 * * *", one_shot=False)
    assert result is None


def test_under_daily_limit_passes(store: ScheduleStore, history: FiringHistory) -> None:
    # 4 existing recurring schedules on Mondays only (4/week total, 4/day max on Monday)
    store.create("main", cron="0 9 * * 1", prompt="a", one_shot=False)
    store.create("main", cron="0 11 * * 1", prompt="b", one_shot=False)
    store.create("main", cron="0 14 * * 1", prompt="c", one_shot=False)
    store.create("main", cron="0 16 * * 1", prompt="d", one_shot=False)
    # Adding a 5th on Monday: 5/day on Monday, 5/week total — both well under
    # the per-agent caps of 6/day and 30/week.
    result = check_schedule_density(store, history, "main", "0 18 * * 1", one_shot=False)
    assert result is None


def test_daily_limit_exceeded(store: ScheduleStore, history: FiringHistory) -> None:
    # 6 existing recurring daily schedules for main — exactly at the
    # per-agent daily cap.
    store.create("main", cron="0 6 * * *", prompt="a", one_shot=False)
    store.create("main", cron="0 8 * * *", prompt="b", one_shot=False)
    store.create("main", cron="0 10 * * *", prompt="c", one_shot=False)
    store.create("main", cron="0 12 * * *", prompt="d", one_shot=False)
    store.create("main", cron="0 14 * * *", prompt="e", one_shot=False)
    store.create("main", cron="0 16 * * *", prompt="f", one_shot=False)
    # Adding a 7th exceeds the per-agent daily limit of 6.
    result = check_schedule_density(store, history, "main", "0 18 * * *", one_shot=False)
    assert result is not None
    assert "Error" in result
    assert "24h" in result
    assert "6" in result


def test_weekly_limit_exceeded(store: ScheduleStore, history: FiringHistory) -> None:
    # 5 recurring daily schedules for main = 5/day, 35/week.
    store.create("main", cron="0 6 * * *", prompt="a", one_shot=False)
    store.create("main", cron="0 8 * * *", prompt="b", one_shot=False)
    store.create("main", cron="0 10 * * *", prompt="c", one_shot=False)
    store.create("main", cron="0 12 * * *", prompt="d", one_shot=False)
    store.create("main", cron="0 14 * * *", prompt="e", one_shot=False)
    # A 6th daily schedule keeps the daily count at 6 (at, not over, the
    # per-agent cap) but pushes the weekly count to 42 — over the 30 cap.
    result = check_schedule_density(store, history, "main", "0 16 * * *", one_shot=False)
    assert result is not None
    assert "Error" in result
    assert "7 days" in result
    assert "your schedules" in result


def test_weekly_limit_without_daily_violation(store: ScheduleStore, history: FiringHistory) -> None:
    # 4 agents each with 4 daily schedules — safe individually (4/day < 6,
    # 28/week < 30) and safe globally per day (16/day < 20), but the global
    # weekly total (17*7=119, once a5's daily schedule joins) exceeds the
    # 100 backstop even though no single agent or day is over its own cap.
    hours = [6, 8, 10, 12]
    for agent in ("a1", "a2", "a3", "a4"):
        for hour in hours:
            store.create(agent, cron=f"0 {hour} * * *", prompt="x", one_shot=False)
    result = check_schedule_density(store, history, "a5", "0 14 * * *", one_shot=False)
    assert result is not None
    assert "global" in result.lower()
    assert "7 days" in result


def test_one_shots_far_in_future_caught(store: ScheduleStore, history: FiringHistory) -> None:
    # Use a fixed "now" so we can create one-shots at a known future date
    # June 15 is ~79 days from March 28, well within 120-day horizon
    fake_now = datetime(2026, 3, 28, 12, 0)
    with patch("claude_assistant.mcp_server._now", return_value=fake_now):
        # 6 one-shots all firing on the same day (June 15) — fills main's
        # per-agent daily cap.
        for hour in (9, 10, 11, 12, 13, 14):
            store.create("main", cron=f"0 {hour} 15 6 *", prompt="x", one_shot=True)
        # 7th one-shot on the same day should be rejected.
        result = check_schedule_density(store, history, "main", "0 15 15 6 *", one_shot=True)
        assert result is not None
        assert "Error" in result
        assert "your schedules" in result


def test_firing_history_tips_over_daily(store: ScheduleStore, history: FiringHistory) -> None:
    # 5 recent firings in history today, plus 1 existing recurring schedule —
    # not enough alone (2 < 6) to trip the per-agent daily cap, but history
    # pushes the total to 7 once the new schedule is added.
    for i in range(5):
        history.record("main", f"id{i}", f"0 {8+i} * * *", f"task {i}", True)
    store.create("main", cron="0 14 * * *", prompt="existing", one_shot=False)
    result = check_schedule_density(store, history, "main", "0 16 * * *", one_shot=False)
    assert result is not None
    assert "Error" in result


def test_empty_store_and_history_passes(store: ScheduleStore, history: FiringHistory) -> None:
    result = check_schedule_density(store, history, "main", "0 9 * * *", one_shot=True)
    assert result is None


def test_error_message_mentions_other_agents(store: ScheduleStore, history: FiringHistory) -> None:
    # Only the global-backstop layer counts other agents' schedules against
    # you (the per-agent message explicitly says it counts only your own) —
    # so trip the global layer and check the message says as much.
    hours = [5, 7, 9, 11, 13]
    for i, agent in enumerate(("p", "q", "r", "s")):
        for hour in hours:
            store.create(agent, cron=f"{i * 5} {hour} * * *", prompt="x", one_shot=False)
    result = check_schedule_density(store, history, "t", "0 15 * * *", one_shot=False)
    assert result is not None
    assert "all agents" in result.lower()


def test_multi_agent_daily_limit(store: ScheduleStore, history: FiringHistory) -> None:
    # Three other agents are each at their own per-agent daily cap (6, safe
    # individually); journalist has 2 (safe on its own too). None of these
    # trips a per-agent violation, but the global total (18+2+1=21) exceeds
    # the 20/day backstop once journalist adds a 3rd.
    for agent in ("a", "b", "c"):
        for hour in (6, 8, 10, 12, 14, 16):
            store.create(agent, cron=f"0 {hour} * * *", prompt="x", one_shot=False)
    store.create("journalist", cron="0 18 * * *", prompt="d", one_shot=False)
    store.create("journalist", cron="0 20 * * *", prompt="e", one_shot=False)
    result = check_schedule_density(store, history, "journalist", "0 22 * * *", one_shot=False)
    assert result is not None
    assert "Error" in result


def test_every_30_min_cron_rejected(store: ScheduleStore, history: FiringHistory) -> None:
    # An agent tries to schedule something every 30 minutes — 48/day, way
    # over its own per-agent cap of 6.
    result = check_schedule_density(store, history, "main", "*/30 * * * *", one_shot=False)
    assert result is not None
    assert "Error" in result


def test_one_shot_chaining_detected(store: ScheduleStore, history: FiringHistory) -> None:
    # Simulates an agent that fires a one-shot, then schedules another.
    # 6 recent history firings fill the per-agent daily cap; the 7th
    # attempt should be rejected.
    for i in range(6):
        history.record("main", f"id{i}", "0 9 * * *", f"chain {i}", True)
    result = check_schedule_density(store, history, "main", "0 9 * * *", one_shot=True)
    assert result is not None
    assert "Error" in result


def test_history_overload_does_not_block_unrelated_schedule(
    store: ScheduleStore, history: FiringHistory
) -> None:
    """Past-anchored windows exceeding limits should not reject new schedules
    that don't fire in those windows."""
    # Use real now for history timestamps (since FiringHistory.recent() uses
    # datetime.now(), not the patched _now) but patch _now to the same value
    # so projections align.
    now = datetime.now()
    with patch("claude_assistant.mcp_server._now", return_value=now):
        # 7 firings 2 days ago (exceeds the per-agent daily cap of 6 in that
        # past window)
        past = now - timedelta(days=2)
        for i in range(7):
            ts = past.replace(hour=8 + i, minute=0, second=0, microsecond=0)
            history.record("main", f"id{i}", f"0 {8 + i} * * *", f"task {i}", True, fired_at=ts)
        # New one-shot 90 days out — no overlap with the past window
        result = check_schedule_density(store, history, "main", "0 9 1 7 *", one_shot=True)
        assert result is None


def test_existing_weekly_overload_allows_unrelated_one_shot(
    store: ScheduleStore, history: FiringHistory
) -> None:
    """Existing recurring schedules + history exceeding weekly limit in a
    past-anchored window should not block a one-shot in a different week."""
    now = datetime.now()
    with patch("claude_assistant.mcp_server._now", return_value=now):
        # Simulate a busy past week: 5 firings/day for 7 days = 35 (exceeds
        # the per-agent weekly cap of 30)
        for day in range(1, 8):
            for hour in [6, 9, 12, 15, 18]:
                ts = (now - timedelta(days=day)).replace(
                    hour=hour, minute=0, second=0, microsecond=0
                )
                history.record("journalist", f"id_{day}_{hour}", f"0 {hour} * * *", "news", True, fired_at=ts)
        # New one-shot 60 days out — well outside the overloaded historical window
        result = check_schedule_density(store, history, "journalist", "0 9 1 6 *", one_shot=True)
        assert result is None


# --- Nighttime hour validation ---


def test_nighttime_rejects_2am() -> None:
    assert check_quiet_hours("0 2 * * *") is not None


def test_nighttime_rejects_3am() -> None:
    assert check_quiet_hours("30 3 * * *") is not None


def test_nighttime_rejects_5am() -> None:
    assert check_quiet_hours("0 5 * * *") is not None


def test_nighttime_allows_1am() -> None:
    assert check_quiet_hours("0 1 * * *") is None


def test_nighttime_allows_6am() -> None:
    assert check_quiet_hours("0 6 * * *") is None


def test_nighttime_allows_daytime() -> None:
    assert check_quiet_hours("0 9 * * *") is None
    assert check_quiet_hours("0 12 * * *") is None
    assert check_quiet_hours("0 23 * * *") is None


def test_nighttime_rejects_star_hour() -> None:
    """A wildcard hour hits 2-5 AM, should be rejected."""
    assert check_quiet_hours("0 * * * *") is not None


def test_nighttime_rejects_range_spanning_night() -> None:
    assert check_quiet_hours("0 0-6 * * *") is not None


def test_nighttime_allows_range_outside_night() -> None:
    assert check_quiet_hours("0 7-23 * * *") is None


def test_nighttime_check_uses_standard_dow_semantics() -> None:
    # A schedule at 9 AM on numeric DOW days must not be rejected, and one at
    # 3 AM must be, regardless of DOW translation.
    assert check_quiet_hours("0 9 * * 1") is None
    assert check_quiet_hours("0 3 * * 1") is not None


# --- One-shot nighttime validation (Finding 3) ---
#
# The recurring-path fixed-week projection (starting 2026-01-05) is vacuous
# for a date-pinned one-shot: a cron like "30 2 20 8 *" only ever fires in
# August, which the fixed January week never reaches, so it silently passed
# validation. One-shots are checked against their actual next fire instead.


def test_nighttime_one_shot_rejects_date_pinned_2am() -> None:
    fake_now = datetime(2026, 3, 1, 12, 0)
    with patch("claude_assistant.mcp_server._now", return_value=fake_now):
        # The exact example from the finding: 2:30 AM on a pinned Aug 20.
        assert check_quiet_hours("30 2 20 8 *", one_shot=True) is not None


def test_nighttime_one_shot_allows_date_pinned_9am() -> None:
    fake_now = datetime(2026, 3, 1, 12, 0)
    with patch("claude_assistant.mcp_server._now", return_value=fake_now):
        assert check_quiet_hours("0 9 20 8 *", one_shot=True) is None


def test_nighttime_one_shot_defaults_to_recurring_projection() -> None:
    # one_shot defaults to False — recurring (week-projection) behavior is
    # unchanged for existing callers that don't pass the flag.
    assert check_quiet_hours("0 2 * * *") is not None
    assert check_quiet_hours("0 9 * * *") is None


@pytest.mark.asyncio
async def test_create_schedule_one_shot_nighttime_rejected_even_though_recurring_check_would_pass(
    store: ScheduleStore,
) -> None:
    """Regression: _create_schedule must pass its one_shot flag through to
    check_quiet_hours, not rely on the (vacuous, for date-pinned
    one-shots) recurring default."""
    from unittest.mock import MagicMock
    from claude_assistant.mcp_server import _create_schedule

    fake_now = datetime(2026, 3, 1, 12, 0)
    with patch("claude_assistant.mcp_server._now", return_value=fake_now):
        result = await _create_schedule(
            agent="main",
            cron="30 2 20 8 *",
            prompt="pinned nighttime one-shot",
            one_shot=True,
            store=store,
            scheduler=MagicMock(),
        )
    assert "Error" in result
    assert store.list("main") == []


@pytest.mark.asyncio
async def test_create_schedule_rejects_invalid_dow() -> None:
    from unittest.mock import MagicMock
    from claude_assistant.mcp_server import _create_schedule

    result = await _create_schedule("main", "0 9 * * 8", "p", True, MagicMock(), MagicMock())
    assert result.startswith("Error: invalid cron expression")
