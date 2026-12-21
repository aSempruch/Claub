"""The reach engine (``ReachEngine``): reach_user, reminder actions and the escalation loop.

The rules themselves (``due``, ``schedule_next``) are tested in test_reach.py;
these tests drive them through ClaubCore with a fake clock, an app connector
that is ready for outreach, and a Discord stand-in as the primary.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from claude_assistant.features import default_features
from claude_assistant.turn_events import TurnResult
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.app_connector import AppConnector
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.discord.connector import DiscordConnector
from claude_assistant.reach import QuietHours, ReachStore, Step
from claude_assistant.store import Store
from tests.fakes import FakeConnector, _ticks, harness_auth, harness_request, linked, make_topics

AGENTS = ("main", "bookworm")
NY = ZoneInfo("America/New_York")
T0 = datetime(2026, 11, 9, 12, 0, tzinfo=NY).timestamp()  # a Monday noon, outside any quiet hours


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock(T0)
    monkeypatch.setattr(time, "time", c)
    return c


@pytest.fixture
def config() -> AssistantConfig:
    return AssistantConfig()


@pytest.fixture
def discord_fake(config: AssistantConfig) -> FakeConnector:
    return FakeConnector(AGENTS, like=DiscordConnector)


@pytest.fixture
def app(config: AssistantConfig) -> FakeConnector:
    app = FakeConnector(AGENTS, like=AppConnector)
    app.ready = True
    app.post.return_value = True
    # A stand-in cannot ring (app calls are tested in test_app_voice.py), so its calls are shown as nags.
    app.prepare_voice_call.return_value = "Calls are not available in this test."
    return app


@pytest.fixture
def reach(store: Store) -> ReachStore:
    return ReachStore(store)


@pytest.fixture
def core(config, tmp_path, discord_fake, app, reach, clock) -> ClaubCore:
    layout = make_topics(reach.store, tmp_path, AGENTS, channels={"main": "100", "bookworm": "101"})
    runtime = AgentRuntime(config=config, layout=layout, store=reach.store, config_dir=None, mcp_config=None,
                           all_skills=[])
    core = ClaubCore(config=config, runtime=runtime, features=default_features(config), reach=reach)
    core.attach(discord_fake)
    core.attach(app)
    discord_fake.store = app.store = runtime.store
    return core


def app_id(core: ClaubCore, conversation_id: str) -> str | None:
    return core.runtime.store.conversations.external_id(conversation_id, "app")


def shown(app: FakeConnector) -> list[tuple[str, Step | None, str]]:
    """What deliver_reach was asked to do: (state, step shown, reminder id) per call, in order."""
    return [(c.args[1].state, c.args[1].last_delivered_step, c.args[1].id) for c in app.deliver_reach.await_args_list]


def events(core: ClaubCore, reminder_id: str) -> list[tuple[str, str]]:
    return [(o.event, o.step.label) for o in core.reach_engine.store.get(reminder_id).outcomes]


@pytest.mark.asyncio
async def test_reach_user_opens_a_reminder_conversation(core, app, discord_fake) -> None:
    r = await core.reach_engine.reach_user("main", "Unload the dishwasher?", step=Step.BUBBLE, reminder=True, top_step=None)

    app.post_new_conversation.assert_awaited_once()
    args, kwargs = app.post_new_conversation.await_args
    assert args[0] == "main" and args[2] == "Unload the dishwasher?"
    assert kwargs == {"kind": "reminder", "title_source": "Unload the dishwasher?", "reminder_id": r.id}
    app.post.assert_not_awaited()
    discord_fake.post_new_conversation.assert_not_awaited()

    assert app_id(core, r.conversation_id) == "app-1" and r.reminder and r.state == "open"
    assert args[1] == r.conversation_id
    assert (r.step, r.top_step) == (Step.BUBBLE, Step.NAG)  # a reminder climbs to nag by default
    assert r.next_escalation_at == T0 + 3600
    assert core.reach_engine.store.get(r.id).to_json() == r.to_json()
    assert shown(app) == [("open", Step.BUBBLE, r.id)]
    assert events(core, r.id) == [("delivered", "bubble")]


@pytest.mark.asyncio
async def test_reach_user_in_the_calling_app_conversation_posts_there(core, app, monkeypatch) -> None:
    current = linked(core.runtime.store, "main", "app", "app-9")
    r = await core.reach_engine.reach_user(
        "main", "Research is done.", step=Step.QUIET, reminder=False, top_step=None, conversation=current,
    )

    app.post.assert_awaited_once_with("main", current, "Research is done.", reminder_id=r.id)
    app.post_new_conversation.assert_not_awaited()
    assert r.conversation_id == current
    assert (r.reminder, r.step, r.top_step) == (False, Step.QUIET, Step.QUIET)  # a one-off never climbs
    assert r.next_escalation_at is None
    assert shown(app) == [("open", Step.QUIET, r.id)]


@pytest.mark.asyncio
async def test_reach_user_from_a_discord_turn_opens_an_app_conversation(core, app, discord_fake, monkeypatch) -> None:
    in_thread = linked(core.runtime.store, "main", "discord", "424242")
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None, conversation=in_thread)
    discord_fake.post.assert_not_awaited()
    app.post.assert_not_awaited()
    assert r.conversation_id != in_thread and app_id(core, r.conversation_id) == "app-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["", "   ", "\n\t "])
async def test_reach_user_with_an_empty_message_is_an_error_and_creates_nothing(
    core, app, discord_fake, message,
) -> None:

    from claude_assistant.reach_server import create_reach_server

    request = harness_request("main")
    tool = await create_reach_server(core, auth=harness_auth()).get_tool("reach_user")
    assert await tool.fn(message=message, step="nag", reminder=True, request=request) == "Error: message is empty"
    with pytest.raises(ValueError, match="message is empty"):
        await core.reach_engine.reach_user("main", message, step=Step.BUBBLE, reminder=False, top_step=None)
    for connector in (app, discord_fake):
        connector.post.assert_not_awaited()
        connector.post_new_conversation.assert_not_awaited()
    app.deliver_reach.assert_not_awaited()
    assert core.reach_engine.store.open() == [] and core.reach_engine.reminder_outcomes("main", days=7) == []


@pytest.mark.asyncio
async def test_reach_user_without_a_ready_app_posts_in_discord_and_never_escalates(
    core, app, discord_fake, clock,
) -> None:
    app.ready = False
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.NAG, reminder=True, top_step=Step.CALL)

    assert r is None
    args, kwargs = discord_fake.post_new_conversation.await_args
    assert args[0] == "main" and args[2] == "Unload?" and kwargs["kind"] == "reminder"
    app.post_new_conversation.assert_not_awaited()
    app.deliver_reach.assert_not_awaited()
    assert core.reach_engine.store.open() == []
    clock.advance(86400)
    await core.reach_engine._escalate_due()
    app.deliver_reach.assert_not_awaited()


@pytest.mark.asyncio
async def test_ceiling_caps_first_delivery(core, app) -> None:
    r = await core.reach_engine.reach_user("main", "Flight in an hour", step=Step.CALL, reminder=True, top_step=None)
    # main's ceiling is the default, nag: it starts there and keeps its top step for when the ceiling rises.
    assert (r.step, r.top_step, r.call_attempts) == (Step.NAG, Step.CALL, 0)
    assert shown(app) == [("open", Step.NAG, r.id)]
    assert events(core, r.id) == [("delivered", "nag")]


@pytest.mark.asyncio
async def test_loop_escalates_due_reminders(core, app, clock, monkeypatch) -> None:
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    other = await core.reach_engine.reach_user("bookworm", "New chapter", step=Step.BUBBLE, reminder=False, top_step=None)
    app.deliver_reach.reset_mock()

    clock.advance(3599)
    await core.reach_engine._escalate_due()
    app.deliver_reach.assert_not_awaited()

    clock.advance(1)
    monkeypatch.setattr(asyncio, "sleep", _ticks(1))
    await core.reach_engine.escalate_reminders()  # one 30 s tick, then cancelled at the next sleep
    after = core.reach_engine.store.get(r.id)
    assert after.step is Step.NAG
    assert after.next_escalation_at == clock.now + 1800  # nag is its top: it repeats
    assert shown(app) == [("open", Step.NAG, r.id)]
    assert events(core, r.id) == [("delivered", "bubble"), ("escalated", "nag")]
    assert core.reach_engine.store.get(other.id).step is Step.BUBBLE

    clock.advance(1800)
    await core.reach_engine._escalate_due()
    assert shown(app)[-1] == ("open", Step.NAG, r.id)
    assert events(core, r.id)[-1] == ("delivered", "nag")


@pytest.mark.asyncio
async def test_action_before_due_escalation_wins(core, app, clock) -> None:
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    app.deliver_reach.reset_mock()
    clock.advance(3600)  # the escalation to nag is due now

    # The phone's done and the loop's tick arrive together; the done gets the lock first.
    async with core.reach_engine._reach_lock:
        action = asyncio.create_task(core.reach_engine.reminder_action(r.id, "done"))
        await asyncio.sleep(0)
        tick = asyncio.create_task(core.reach_engine._escalate_due())
        await asyncio.sleep(0)
    done = await action
    await tick

    assert done.state == "done" and done.next_escalation_at is None
    assert shown(app) == [("done", Step.BUBBLE, r.id)]  # withdrawn, never escalated
    assert events(core, r.id) == [("delivered", "bubble"), ("done", "bubble")]
    clock.advance(86400)
    await core.reach_engine._escalate_due()
    assert len(app.deliver_reach.await_args_list) == 1


@pytest.mark.asyncio
async def test_escalation_waits_for_a_running_delivery(core, app, clock) -> None:
    """The loop holds the lock while it delivers, so an action lands after the delivery is recorded."""
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    clock.advance(3600)
    release = asyncio.Event()

    async def slow_push(agent, reminder):
        if reminder.state == "open":
            await release.wait()

    app.deliver_reach.side_effect = slow_push
    tick = asyncio.create_task(core.reach_engine._escalate_due())
    await asyncio.sleep(0)
    action = asyncio.create_task(core.reach_engine.reminder_action(r.id, "skip"))
    await asyncio.sleep(0)
    assert not action.done()
    release.set()
    await tick
    skipped = await action
    assert skipped.state == "skipped"
    assert events(core, r.id) == [("delivered", "bubble"), ("escalated", "nag"), ("skipped", "nag")]


@pytest.mark.asyncio
async def test_decline_is_a_snooze_with_outcome(core, app, clock) -> None:
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    app.deliver_reach.reset_mock()

    declined = await core.reach_engine.reminder_action(r.id, "decline", seconds=60)  # seconds is for snooze only
    assert declined.state == "snoozed" and declined.snoozed_until == T0 + 1800
    assert declined.next_escalation_at is None
    assert events(core, r.id)[-1] == ("declined", "bubble")
    assert shown(app) == [("snoozed", Step.BUBBLE, r.id)]  # withdrawn from the other devices

    clock.advance(1799)
    await core.reach_engine._escalate_due()
    assert len(app.deliver_reach.await_args_list) == 1
    clock.advance(1)
    await core.reach_engine._escalate_due()
    back = core.reach_engine.store.get(r.id)
    assert (back.state, back.step, back.snoozed_until) == ("open", Step.BUBBLE, None)
    assert shown(app)[-1] == ("open", Step.BUBBLE, r.id)
    assert back.next_escalation_at == clock.now + 3600

    snoozed = await core.reach_engine.reminder_action(r.id, "snooze", seconds=600)
    assert snoozed.snoozed_until == clock.now + 600
    assert events(core, r.id)[-1] == ("snoozed", "bubble")


@pytest.mark.asyncio
async def test_actions_close_record_and_reject_unknown(core, app, clock) -> None:
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    app.deliver_reach.reset_mock()

    seen = await core.reach_engine.reminder_action(r.id, "seen")
    assert seen.state == "open" and seen.next_escalation_at == T0 + 3600
    app.deliver_reach.assert_not_awaited()

    replied = await core.reach_engine.reminder_action(r.id, "replied")
    assert replied.state == "replied"
    assert shown(app) == [("replied", Step.BUBBLE, r.id)]
    assert events(core, r.id) == [("delivered", "bubble"), ("seen", "bubble"), ("replied", "bubble")]

    # A second device's late action changes nothing.
    again = await core.reach_engine.reminder_action(r.id, "done")
    assert again.state == "replied" and len(again.outcomes) == 3
    with pytest.raises(ValueError):
        await core.reach_engine.reminder_action(r.id, "shout")
    with pytest.raises(KeyError):
        await core.reach_engine.reminder_action("r_000000", "done")
    other = await core.reach_engine.reach_user("main", "Bins", step=Step.BUBBLE, reminder=True, top_step=None)
    with pytest.raises(ValueError):
        await core.reach_engine.reminder_action(other.id, "snooze", seconds=0)


@pytest.mark.asyncio
async def test_outcomes_listed_for_agent(core, app, clock) -> None:
    a = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    clock.advance(10)
    b = await core.reach_engine.reach_user("main", "Bins out", step=Step.BUBBLE, reminder=True, top_step=None)
    await core.reach_engine.reach_user("bookworm", "New chapter", step=Step.QUIET, reminder=False, top_step=None)
    await core.reach_engine.reminder_action(a.id, "done")

    listed = core.reach_engine.reminder_outcomes("main")
    assert [r["id"] for r in listed] == [b.id, a.id]  # newest first, only main's
    assert listed[1]["state"] == "done"
    assert [o["event"] for o in listed[1]["outcomes"]] == ["delivered", "done"]
    assert listed[1]["outcomes"][1] == {"at": clock.now, "event": "done", "step": "bubble"}
    assert set(listed[0]) == set(a.to_json())


async def _drive(core: ClaubCore, app: FakeConnector, clock: Clock, hours: float, on_ring) -> None:
    """Run the loop minute by minute; *on_ring* reacts to each call delivery."""
    rang = 0
    for _ in range(int(hours * 60)):
        clock.advance(60)
        await core.reach_engine._escalate_due()
        for reminder in core.reach_engine.store.open():
            rings = sum(o.event in ("escalated", "delivered") and o.step is Step.CALL for o in reminder.outcomes)
            if rings > rang:
                rang = rings
                await on_ring(reminder)


@pytest.mark.asyncio
async def test_at_most_two_rings_across_declines_and_snoozes(core, app, clock) -> None:
    core.runtime.store.topics.set_setting(core.runtime.store.topics.id_of("main"), "ceiling", "call", actor="test")
    r = await core.reach_engine.reach_user("main", "Flight in an hour", step=Step.NAG, reminder=True, top_step=Step.CALL)

    async def decline(reminder):
        await core.reach_engine.reminder_action(reminder.id, "decline")

    await _drive(core, app, clock, 6, decline)
    # And Alan keeps swiping the nag away for the rest of the day.
    for _ in range(12):
        await core.reach_engine.reminder_action(r.id, "snooze")
        clock.advance(1800)
        await core.reach_engine._escalate_due()
        clock.advance(3600)
        await core.reach_engine._escalate_due()

    final = core.reach_engine.store.get(r.id)
    rings = [o for o in final.outcomes if o.step is Step.CALL and o.event in ("escalated", "delivered")]
    assert len(rings) == 2 and final.call_attempts == 2
    assert final.step is Step.CALL  # never lowered, so the nag → call rung cannot ring a third time
    assert final.last_delivered_step is Step.NAG
    assert [o.event for o in final.outcomes].count("declined") == 2
    # A call that cannot ring is shown as a nag.
    assert all(step is not Step.CALL for _, step, _ in shown(app))


@pytest.mark.asyncio
async def test_unanswered_calls_stop_after_two(core, app, clock) -> None:
    core.runtime.store.topics.set_setting(core.runtime.store.topics.id_of("main"), "ceiling", "call", actor="test")
    r = await core.reach_engine.reach_user("main", "Flight", step=Step.CALL, reminder=True, top_step=None)
    for _ in range(48):
        clock.advance(1800)
        await core.reach_engine._escalate_due()
    final = core.reach_engine.store.get(r.id)
    assert final.call_attempts == 2 and final.state == "open" and final.next_escalation_at is None
    assert len(app.deliver_reach.await_args_list) == 2


@pytest.mark.asyncio
async def test_snooze_ending_in_quiet_hours_keeps_the_call_step(core, app, clock) -> None:
    core.runtime.store.topics.set_setting(core.runtime.store.topics.id_of("main"), "ceiling", "call", actor="test")
    s = core.reach_engine.store.settings()
    s.quiet_hours = QuietHours(start="23:00", end="07:00", ceiling=Step.BUBBLE, timezone="America/New_York")
    core.reach_engine.store.save_settings(s)
    clock.now = datetime(2026, 11, 9, 22, 0, tzinfo=NY).timestamp()
    r = await core.reach_engine.reach_user("main", "Flight", step=Step.CALL, reminder=True, top_step=None)
    assert r.call_attempts == 1
    await core.reach_engine.reminder_action(r.id, "decline")  # snoozed until 22:30
    clock.now = datetime(2026, 11, 9, 23, 30, tzinfo=NY).timestamp()
    await core.reach_engine._escalate_due()
    back = core.reach_engine.store.get(r.id)
    assert (back.state, back.step, back.last_delivered_step) == ("open", Step.CALL, Step.BUBBLE)
    assert back.call_attempts == 1
    assert events(core, r.id)[-1] == ("delivered", "bubble")
    # No ring through the night; the retry rings once the hours end.
    for hour in range(0, 7):
        clock.now = datetime(2026, 11, 10, hour, 30, tzinfo=NY).timestamp()
        await core.reach_engine._escalate_due()
    assert core.reach_engine.store.get(r.id).call_attempts == 1
    clock.now = datetime(2026, 11, 10, 7, 0, tzinfo=NY).timestamp()
    await core.reach_engine._escalate_due()
    assert core.reach_engine.store.get(r.id).call_attempts == 2


@pytest.mark.asyncio
async def test_hung_push_times_out_and_releases_the_lock(core, app, clock, monkeypatch, caplog) -> None:
    from claude_assistant import reach_engine

    monkeypatch.setattr(reach_engine, "REACH_PUSH_TIMEOUT_S", 0.01)
    hung = asyncio.Event()

    async def never_returns(agent, reminder):
        await hung.wait()

    app.deliver_reach.side_effect = never_returns
    r = await asyncio.wait_for(
        core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None), 1,
    )
    assert core.reach_engine.store.get(r.id).next_escalation_at == T0 + 3600  # stored and scheduled all the same
    assert "timed out" in caplog.text

    clock.advance(3600)
    await asyncio.wait_for(core.reach_engine._escalate_due(), 1)
    done = await asyncio.wait_for(core.reach_engine.reminder_action(r.id, "done"), 1)  # the withdrawal hangs too
    assert done.state == "done" and not core.reach_engine._reach_lock.locked()
    assert events(core, r.id) == [("delivered", "bubble"), ("escalated", "nag"), ("done", "nag")]


@pytest.mark.asyncio
async def test_one_bad_reminder_does_not_abort_the_tick(core, app, clock, monkeypatch, caplog) -> None:
    from claude_assistant import reach_engine

    bad = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    good = await core.reach_engine.reach_user("bookworm", "Bins out", step=Step.BUBBLE, reminder=True, top_step=None)
    real_due = reach_engine.due

    def due(r, settings, now):
        if r.id == bad.id:
            raise RuntimeError("corrupt reminder")
        return real_due(r, settings, now)

    monkeypatch.setattr(reach_engine, "due", due)
    clock.advance(3600)
    await core.reach_engine._escalate_due()

    assert core.reach_engine.store.get(good.id).step is Step.NAG
    assert core.reach_engine.store.get(bad.id).step is Step.BUBBLE
    assert f"Could not escalate reminder {bad.id}" in caplog.text


@pytest.mark.asyncio
async def test_snoozing_a_one_off_message_closes_it(core, app, clock) -> None:
    for action, event in (("snooze", "snoozed"), ("decline", "declined")):
        m = await core.reach_engine.reach_user("main", "Your build passed", step=Step.BUBBLE, reminder=False, top_step=None)
        after = await core.reach_engine.reminder_action(m.id, action, seconds=600)
        assert (after.state, after.snoozed_until, after.next_escalation_at) == ("done", None, None)
        assert events(core, m.id) == [("delivered", "bubble"), (event, "bubble")]
        assert shown(app)[-1] == ("done", Step.BUBBLE, m.id)  # dropped from every device
    assert all(r.reminder for r in core.reach_engine.store.open())


@pytest.mark.asyncio
async def test_seeing_a_one_off_message_closes_it(core, app, clock) -> None:
    m = await core.reach_engine.reach_user("main", "Your build passed", step=Step.BUBBLE, reminder=False, top_step=None)
    app.deliver_reach.reset_mock()
    seen = await core.reach_engine.reminder_action(m.id, "seen")
    assert (seen.state, seen.next_escalation_at) == ("done", None)
    assert events(core, m.id) == [("delivered", "bubble"), ("seen", "bubble")]
    # Not withdrawn: the device that saw it keeps showing it.
    app.deliver_reach.assert_not_awaited()
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=None)
    assert (await core.reach_engine.reminder_action(r.id, "seen")).state == "open"  # a reminder stays open


@pytest.mark.asyncio
async def test_one_off_messages_close_after_a_day(core, app, clock) -> None:
    m = await core.reach_engine.reach_user("main", "Your build passed", step=Step.QUIET, reminder=False, top_step=None)
    r = await core.reach_engine.reach_user("main", "Unload?", step=Step.BUBBLE, reminder=True, top_step=Step.BUBBLE)
    app.deliver_reach.reset_mock()
    clock.advance(86399)
    await core.reach_engine._escalate_due()
    assert core.reach_engine.store.get(m.id).state == "open"
    clock.advance(1)
    await core.reach_engine._escalate_due()
    closed = core.reach_engine.store.get(m.id)
    assert (closed.state, closed.next_escalation_at) == ("done", None)
    assert events(core, m.id) == [("delivered", "quiet"), ("ignored", "quiet")]
    assert shown(app) == [("done", Step.QUIET, m.id)]  # withdrawn from every device
    assert core.reach_engine.store.get(r.id).state == "open"  # reminders are never closed by age


@pytest.mark.asyncio
async def test_update_settings_merges_under_the_reach_lock(core, clock) -> None:
    async with core.reach_engine._reach_lock:
        update = asyncio.create_task(core.reach_engine.update_settings({"default_ceiling": "call"}))
        await asyncio.sleep(0)
        assert not update.done()
    settings = await update
    assert settings.default_ceiling is Step.CALL
    assert core.reach_engine.store.settings().default_ceiling is Step.CALL
    settings = await core.reach_engine.update_settings({"escalation": {"ring_s": 30}})
    assert settings.default_ceiling is Step.CALL and settings.escalation.ring_s == 30
    with pytest.raises(ValueError):
        await core.reach_engine.update_settings({"escalation": None})
    assert core.reach_engine.store.settings().escalation.ring_s == 30


@pytest.mark.asyncio
async def test_steer_decision_is_reported(core, monkeypatch) -> None:
    decided: list[bool] = []

    async def steer(agent, conv, content, kind="chat", said=None, record=True):
        return True

    monkeypatch.setattr(core.runtime, "steer", steer)
    conv = linked(core.runtime.store, "main", "app", "app-1")
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=True,
                                               on_steer=decided.append)
    assert outcome.status == "steered" and decided == [True]

    async def no_steer(agent, conv, content, kind="chat", said=None, record=True):
        return False

    async def run_turn(agent, content, **kwargs):
        assert decided == [True, False]  # decided before the turn waits or runs
        return TurnResult("done")

    monkeypatch.setattr(core.runtime, "steer", no_steer)
    monkeypatch.setattr(core.runtime, "run_turn", run_turn)
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=True,
                                               on_steer=decided.append)
    assert outcome.status == "replied" and decided == [True, False]


@pytest.mark.asyncio
async def test_on_start_reaches_the_runtime(core, monkeypatch) -> None:
    started: list[bool] = []

    async def run_turn(agent, content, **kwargs):
        kwargs["on_start"]()
        return TurnResult("done")

    monkeypatch.setattr(core.runtime, "run_turn", run_turn)
    conv = linked(core.runtime.store, "main", "app", "app-1")
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=False,
                                               on_start=lambda: started.append(True))
    assert outcome.status == "replied" and started == [True]
