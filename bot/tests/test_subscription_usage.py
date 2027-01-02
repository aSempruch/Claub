"""The subscription's usage: read from the CLI's ``rate_limit_event``, kept, and sent to the app (2.10)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claude_assistant.claude_process import AgentProcess
from claude_assistant.providers import Window
from claude_assistant.providers.claude import from_event
from claude_assistant.subscription_usage import SubscriptionUsage, UsageTracker
from tests.fakes import V2Harness, v2_valid

# As CLI 2.1.332 wrote it on a setup-token credential.
EVENT = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "resetsAt": 1795870200, "rateLimitType": "five_hour", "overageStatus": "rejected",
    "isUsingOverage": False, "unifiedWindows": {"five_hour": {"utilization": 0.16, "resetsAt": 1795870200},
                                                "seven_day": {"utilization": 0.58, "resetsAt": 1796025600}}},
    "uuid": "fdb39487", "session_id": "6534cc1c"}


def _event(five: float, week: float) -> dict:
    return {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": five, "resetsAt": 1795870200},
        "seven_day": {"utilization": week, "resetsAt": 1796025600}}}}


def test_a_rate_limit_event_gives_both_windows() -> None:
    usage = from_event(EVENT, 100.0)
    assert usage is not None and usage.observed_at == 100.0
    assert usage.windows == {"five_hour": Window(0.16, 1795870200.0), "seven_day": Window(0.58, 1796025600.0)}
    frame = SubscriptionUsage(usage.windows, usage.observed_at).to_json()
    v2_valid("ServerFrame", frame)
    assert frame == {"type": "usage", "observed_at": 100.0,
                     "five_hour": {"utilization": 0.16, "resets_at": 1795870200.0},
                     "seven_day": {"utilization": 0.58, "resets_at": 1796025600.0}}


@pytest.mark.parametrize("event", [
    {"type": "assistant"},
    {"type": "rate_limit_event"},
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": "x"}}}},
    {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": True,
                                                                                     "resetsAt": 1}}}},
])
def test_other_events_and_bad_windows_give_none(event) -> None:
    assert from_event(event, 1.0) is None


def test_one_window_alone_leaves_the_other_null() -> None:
    event = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "seven_day": {"utilization": 0.5, "resetsAt": 10}}}}
    usage = from_event(event, 1.0)
    frame = SubscriptionUsage(usage.windows, usage.observed_at).to_json()
    v2_valid("ServerFrame", frame)
    assert frame["five_hour"] is None and frame["seven_day"] == {"utilization": 0.5, "resets_at": 10.0}


def test_the_tracker_keeps_the_newest_across_a_restart_and_tells_listeners_of_changes(tmp_path: Path) -> None:
    path = tmp_path / "data" / "usage.json"
    tracker = UsageTracker(path, clock=lambda: 50.0)
    assert tracker.latest is None
    heard = []
    tracker.listen(heard.append)
    tracker.observe({"type": "assistant"})
    tracker.observe(_event(0.1, 0.2))
    tracker.observe(_event(0.1, 0.2))  # the same numbers: kept, not told again
    tracker.observe(_event(0.3, 0.2))
    assert [u.windows["five_hour"].utilization for u in heard] == [0.1, 0.3]
    again = UsageTracker(path)
    assert again.latest == tracker.latest and again.latest.observed_at == 50.0


def test_an_unreadable_file_is_no_usage(tmp_path: Path) -> None:
    path = tmp_path / "usage.json"
    path.write_text("{nope")
    assert UsageTracker(path).latest is None


@pytest.mark.asyncio
async def test_the_process_tells_each_rate_limit_event(tmp_path: Path) -> None:
    heard = []
    proc = AgentProcess(workspace=tmp_path, on_rate_limit=heard.append)
    proc._process = MagicMock()
    proc._process.stdout = asyncio.StreamReader()
    proc._process.stdout.feed_data(b"\n".join(json.dumps(e).encode() for e in (
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Hi"}]}},
        EVENT, {"type": "result", "result": "Hi"})) + b"\n")
    proc._process.stdout.feed_eof()
    assert (await proc._read_until_result()).text == "Hi"
    assert heard == [EVENT]


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _frames_until(ws, kind: str) -> dict:
    for _ in range(500):
        frame = ws.receive_json()
        v2_valid("ServerFrame", frame)
        if frame["type"] == kind:
            return frame
    raise AssertionError(f"no {kind} frame")


def test_a_socket_gets_the_usage_after_caught_up_and_each_change(h) -> None:
    usage = h.core.runtime.usage
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as ws:
        ws.receive_json()
        _frames_until(ws, "caught_up")
        usage.observe(_event(0.2, 0.4))
        live = _frames_until(ws, "usage")
        assert live["five_hour"]["utilization"] == 0.2 and live["seven_day"]["utilization"] == 0.4
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as ws:
        ws.receive_json()
        _frames_until(ws, "caught_up")
        assert ws.receive_json() == usage.latest.to_json()


AGY_USAGE_PAYLOAD = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.93,
                         "reset_time": "2026-12-16T20:35:27Z"},
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.80,
                         "reset_time": "2026-12-10T01:35:27Z"},
                    ],
                },
            ]
        },
    },
}


def test_agy_usage_parsing_and_multi_provider_tracker(tmp_path: Path) -> None:
    from claude_assistant.providers.agy import agy_quota_reset, from_agy_usage

    prov = from_agy_usage(AGY_USAGE_PAYLOAD, 200.0)
    assert prov is not None and prov.label == "Gemini"
    assert prov.windows["five_hour"].utilization == pytest.approx(0.20)
    assert prov.windows["seven_day"].utilization == pytest.approx(0.07)
    assert agy_quota_reset(AGY_USAGE_PAYLOAD) is None

    depleted = {
        "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0.0, "reset_time": "2026-12-10T01:35:27Z"},
        ]}]}}
    }
    assert agy_quota_reset(depleted) is not None

    path = tmp_path / "data" / "usage.json"
    tracker = UsageTracker(path, clock=lambda: 100.0)
    tracker.observe(_event(0.16, 0.58))
    tracker.observe({"type": "agy_usage", "payload": AGY_USAGE_PAYLOAD})
    assert tracker.latest is not None
    frame = tracker.latest.to_json()
    v2_valid("ServerFrame", frame)
    assert set(frame["providers"]) == {"claude", "gemini"}
    assert frame["providers"]["gemini"]["five_hour"]["utilization"] == pytest.approx(0.20)

    # Survives restart with both providers intact.
    reloaded = UsageTracker(path)
    assert reloaded.latest == tracker.latest


def test_the_provider_the_user_messaged_last_is_marked_and_told_only_when_it_changes(tmp_path: Path) -> None:
    from claude_assistant.providers import provider_for

    now = [100.0]
    path = tmp_path / "usage.json"
    tracker = UsageTracker(path, clock=lambda: now[0])
    claude, gemini = provider_for("opus"), provider_for("gemini-3-pro")
    tracker.used(claude)  # before any report: kept for when there is one
    tracker.observe(_event(0.16, 0.58))
    tracker.observe({"type": "agy_usage", "payload": AGY_USAGE_PAYLOAD})
    heard = []
    tracker.listen(heard.append)

    def used() -> dict:
        frame = tracker.latest.to_json()
        v2_valid("ServerFrame", frame)
        return {key: p.get("used_at") for key, p in frame["providers"].items()}

    assert used() == {"claude": 100.0, "gemini": None}
    now[0] = 200.0
    tracker.used(gemini)
    assert used() == {"claude": 100.0, "gemini": 200.0} and len(heard) == 1
    now[0] = 300.0
    tracker.used(gemini)  # still the last one: the order is the same
    assert used()["gemini"] == 300.0 and len(heard) == 1
    now[0] = 400.0
    tracker.observe(_event(0.2, 0.58))  # a report (a scheduled turn's, say) is no use by the user
    assert used() == {"claude": 100.0, "gemini": 300.0}
    assert UsageTracker(path).latest == tracker.latest


@pytest.mark.asyncio
async def test_only_the_users_own_messages_count_as_use(h) -> None:
    runtime = h.core.runtime
    noted = []
    runtime.usage.used = lambda provider: noted.append(provider.usage_key)
    runtime.models.effective_model = lambda agent, conv: "opus"
    process = MagicMock(busy=True)

    async def steer(content) -> bool:
        return True

    process.steer = steer
    runtime.process_of = lambda conv: process
    assert await runtime.steer("a", "c", "result", kind="subagent", record=False)
    assert noted == []
    assert await runtime.steer("a", "c", "hi", kind="chat", record=False)
    assert noted == ["claude"]
