import asyncio
import logging

import pytest

from claude_assistant.health import MAX_ERROR_CHARS, Health


class Clock:
    """A fake clock; ``sleep`` waits until the test has moved it far enough."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        target = self.now + seconds
        while self.now < target:
            await asyncio.sleep(0)


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.fixture
def sent() -> list[str]:
    return []


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def health(sent: list[str], clock: Clock):
    async def notify(text: str) -> None:
        sent.append(text)

    h = Health(notify, instance="alan", clock=clock, sleep=clock.sleep)
    yield h
    h.close()


async def _step(clock: Clock, seconds: float = 30) -> None:
    await _settle()  # sleepers started since the last step take their start time first
    clock.now += seconds
    await _settle()


@pytest.mark.asyncio
async def test_failing_every_30s_notifies_once_then_hourly_and_recovery_rearms(health, sent, clock) -> None:
    """Review focus 4."""
    for _ in range(119):  # just under an hour of failures, every 30 s
        health.fail("scheduler", "boom")
        await _step(clock)
    assert sent == ["Claub alan: scheduler is failing: boom"]

    for _ in range(121):  # one more hour
        health.fail("scheduler", "boom")
        await _step(clock)
    assert len(sent) == 2  # at most one per hour

    for _ in range(21):  # ok for ten minutes without a break
        health.ok("scheduler")
        await _step(clock)
    assert sent[-1] == "Claub alan: scheduler recovered"
    assert health.snapshot()["scheduler"]["ok"] is True

    await _step(clock, 3600)  # an hour after the last failing notice
    health.fail("scheduler", "again")
    await _step(clock, 300)
    assert sent[-1] == "Claub alan: scheduler is failing: again"
    assert len(sent) == 4


@pytest.mark.asyncio
async def test_flapping_for_two_hours_is_at_most_two_notices_and_no_recovered(health, sent, clock) -> None:
    for _ in range(120):  # fail, then ok, every 30 s, for two hours
        health.fail("reminders", "db locked")
        await _step(clock)
        health.ok("reminders")
        await _step(clock)
    await _step(clock, 300)
    assert 1 <= len(sent) <= 2
    assert all("is failing" in text for text in sent)


@pytest.mark.asyncio
async def test_thirteen_agents_failing_one_family_at_once_is_one_notice(health, sent, clock) -> None:
    agents = [f"agent{n:02d}" for n in range(13)]
    for agent in agents:
        health.fail(f"heartbeat:{agent}", f"{agent} stalled")
    for _ in range(10):
        await _step(clock, 60)
    assert sent == [f"Claub alan: heartbeat is failing for {', '.join(agents)}: agent00 stalled"]
    assert len([k for k in health.snapshot() if k.startswith("heartbeat:")]) == 13


@pytest.mark.asyncio
async def test_five_families_failing_in_a_minute_are_one_notice_and_one_digest(health, sent, clock) -> None:
    for name in ("scheduler", "backup", "reminders", "integrity", "mcp_server"):
        health.fail(name, f"{name} broke")
        await _step(clock, 12)
    assert sent == ["Claub alan: scheduler is failing: scheduler broke"]
    for _ in range(5):
        await _step(clock, 60)
    assert sent[1] == "Claub alan: 4 more problems: backup; reminders; integrity; mcp_server — see /status"
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_recovered_needs_every_member_ok_for_ten_minutes(health, sent, clock) -> None:
    health.fail("heartbeat:a", "x")
    health.fail("heartbeat:b", "y")
    await _step(clock, 5)
    assert len(sent) == 1
    health.ok("heartbeat:a")
    await _step(clock, 900)
    assert len(sent) == 1, "b is still failing"
    health.ok("heartbeat:b")  # then neither reports again: the timer finishes the wait
    await _step(clock, 300)
    assert len(sent) == 1
    await _step(clock, 301)
    await _step(clock, 5)  # the notice's own short wait
    assert sent[-1] == "Claub alan: heartbeat recovered"
    health.ok("heartbeat:a")
    await _step(clock, 1200)
    assert len(sent) == 2, "at most one recovered per failing notice"


@pytest.mark.asyncio
async def test_ok_without_a_failure_sends_nothing(health, sent, clock) -> None:
    health.ok("scheduler")
    await _step(clock, 900)
    health.ok("scheduler")
    await _step(clock, 900)
    assert sent == []


@pytest.mark.asyncio
async def test_without_a_notifier_everything_is_recorded_and_nothing_sent(clock) -> None:
    health = Health(None, clock=clock, sleep=clock.sleep)
    health.fail("backup", "disk full")
    await _step(clock, 300)
    assert health.snapshot()["backup"]["ok"] is False
    assert health._outbox == [] and health._pump is None


@pytest.mark.asyncio
async def test_error_is_one_line_and_truncated(health, sent, clock) -> None:
    health.fail("backup", "line one\nline two " + "x" * 1000)
    await _step(clock, 5)
    assert "\n" not in sent[0]
    error = health.snapshot()["backup"]["error"]
    assert error.startswith("line one line two") and len(error) == MAX_ERROR_CHARS


@pytest.mark.asyncio
async def test_snapshot_shape(health, clock) -> None:
    health.ok("scheduler")
    clock.now += 10
    health.fail("backup", "disk full")
    health.fail("backup", "disk full")
    snap = health.snapshot()
    assert snap["scheduler"] == {
        "ok": True, "last_ok": "1970-01-12T13:46:40+00:00", "last_fail": None, "error": None, "failures": 0,
    }
    assert snap["backup"]["ok"] is False
    assert snap["backup"]["failures"] == 2
    assert snap["backup"]["error"] == "disk full"
    assert snap["backup"]["last_fail"] == "1970-01-12T13:46:50+00:00"


@pytest.mark.asyncio
async def test_a_failing_notifier_is_only_logged(clock, caplog) -> None:
    async def notify(text: str) -> None:
        raise RuntimeError("discord is down")

    health = Health(notify, clock=clock, sleep=clock.sleep)
    health.fail("scheduler", "x")  # must not raise
    with caplog.at_level(logging.ERROR):
        await _step(clock, 5)
    assert "Could not send the health notice" in caplog.text


@pytest.mark.asyncio
async def test_fail_does_not_wait_for_a_hung_notifier(clock) -> None:
    started = asyncio.Event()

    async def notify(text: str) -> None:
        started.set()
        await asyncio.Event().wait()  # never returns

    health = Health(notify, clock=clock, sleep=clock.sleep)
    health.fail("scheduler", "x")  # returns at once
    await _step(clock, 5)
    await asyncio.wait_for(started.wait(), 1)
    health.close()


def test_fail_without_a_running_loop_does_not_raise(clock) -> None:
    async def notify(text: str) -> None:
        raise AssertionError("never sent")

    health = Health(notify, clock=clock)
    health.fail("firing_history", "corrupt")
    assert health.snapshot()["firing_history"]["failures"] == 1
