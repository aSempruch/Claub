"""Continuations: the tool, the lane that fires them (at start, by deadline), and the core's turn in place."""
from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from claude_assistant.features import default_features
from claude_assistant.providers import authentication_message
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.config import AssistantConfig
from claude_assistant.connector import Notice
from claude_assistant.connector import Notice
from claude_assistant.continuations import (
    ContinuationLane, continuation_prompt, continuation_wake, restart_wake, restart_wake_prompt,
)
from claude_assistant.health import Health
from claude_assistant.mcp_server import create_mcp_server, create_restart_server
from claude_assistant.scheduler import Scheduler
from claude_assistant.store import Continuation, Store
from claude_assistant.turn_events import TurnResult
from tests.fakes import FakeConnector, harness_auth, harness_request, linked, make_topics, schedule_state

# A Thursday, 2026-11-26 14:00 local.
T0 = datetime(2026, 11, 26, 14, 0).timestamp()


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    make_topics(store, tmp_path, ("main", "journalist"))
    yield store
    store.close()


def _conv(store: Store, agent: str = "main") -> str:
    return store.conversations.create(store.topics.id_of(agent), "chat").id


# --- The wrapped text ---


def test_the_prompt_after_a_restart_names_both_times() -> None:
    c = Continuation(id=1, conversation_id="c_1", message="Check that the deploy worked.", created_at=T0,
                     due_at=T0 + 1800, state="done", fired_at=T0 + 300, fired_by="restart", after_restart=True)
    assert continuation_prompt(c, "restart", started_at=T0 + 240) == (
        "[Continuation you set at Thursday 02:00 PM; Claub restarted at Thursday 02:04 PM]\n"
        "Check that the deploy worked.")


def test_the_prompt_at_the_deadline_says_no_restart_happened() -> None:
    c = Continuation(id=1, conversation_id="c_1", message="Check that the deploy worked.", created_at=T0,
                     due_at=T0 + 14400, state="done", fired_at=T0 + 14400, fired_by="deadline", after_restart=True)
    assert continuation_prompt(c, "deadline", started_at=T0 - 3600) == (
        "[Continuation you set at Thursday 02:00 PM; Claub did not restart within 4 h]\n"
        "Check that the deploy worked.")


def test_the_prompt_of_a_timed_one_says_how_long_it_was() -> None:
    c = Continuation(id=1, conversation_id="c_1", message="Has the seller replied?", created_at=T0,
                     due_at=T0 + 5400, state="done", fired_at=T0 + 5400, fired_by="deadline", after_restart=False)
    assert continuation_prompt(c, "deadline", started_at=T0 + 60) == (
        "[Continuation you set at Thursday 02:00 PM; 1 h 30 min have passed]\nHas the seller replied?")


# 2026-12-09, Alan: the app showed nothing when a deploy woke a conversation. The divider says why.
def test_the_wake_divider_says_what_woke_the_conversation_and_when_it_was_set() -> None:
    c = Continuation(id=1, conversation_id="c_1", message="verify", created_at=T0, due_at=T0 + 14400,
                     state="done", fired_at=T0 + 300, fired_by="restart", after_restart=True)
    assert continuation_wake(c) == "Woke after Claub restarted · continuation set 2:00 PM"
    late = dataclasses.replace(c, fired_by="deadline")
    assert continuation_wake(late) == "Woke after 4 h without a restart · continuation set 2:00 PM"
    timed = dataclasses.replace(late, due_at=T0 + 600, after_restart=False)
    assert continuation_wake(timed) == "Woke after 10 min · continuation set 2:00 PM"
    assert restart_wake([{"id": "b1"}]) == "Woke after Claub restarted · 1 background task stopped"
    assert restart_wake([{"id": "b1"}, {"id": "b2"}]) == "Woke after Claub restarted · 2 background tasks stopped"


# --- The lane ---


def _lane(store: Store, clock: Clock, started_at: float, health: Health | None = None):
    seen: list[tuple[str, str, str]] = []

    async def run(c: Continuation, prompt: str) -> None:
        # Marked done before its turn runs; the row it gets says what fired it.
        assert c.fired_by in ("restart", "deadline")
        seen.append((c.conversation_id, store.continuations.get(c.id).state, prompt))

    lane = ContinuationLane(store, run, started_at=started_at, health=health or Health(), clock=clock)
    return lane, seen


@pytest.mark.asyncio
async def test_at_start_it_fires_what_waited_for_this_restart(store: Store) -> None:
    before, after, timed = _conv(store), _conv(store), _conv(store)
    store.continuations.set(before, "verify", due_at=T0 + 1800, after_restart=True, now=T0)
    store.continuations.set(after, "set by this process", due_at=T0 + 1800, after_restart=True, now=T0 + 120)
    store.continuations.set(timed, "a timer does not care that Claub restarted", due_at=T0 + 1800, now=T0)
    clock = Clock(T0 + 130)
    lane, seen = _lane(store, clock, started_at=T0 + 100)
    await asyncio.gather(*lane.fire_at_start())
    assert [(conv, state) for conv, state, _ in seen] == [(before, "done")]
    assert "Claub restarted at" in seen[0][2]
    fired = store.continuations.pending(before), store.continuations.pending(after)
    assert fired[0] is None and fired[1] is not None
    assert store.continuations.pending(timed) is not None
    row = store.continuations.awaiting_restart(T0 + 200)
    assert [r.conversation_id for r in row] == [after]


@pytest.mark.asyncio
async def test_a_continuation_fires_at_its_time(store: Store) -> None:
    conv = _conv(store)
    clock = Clock(T0)
    lane, seen = _lane(store, clock, started_at=T0 - 3600)
    store.continuations.set(conv, "verify", due_at=T0 + 600, now=T0)
    assert await lane.tick() == []
    clock.now = T0 + 600
    await asyncio.gather(*await lane.tick())
    assert [(c, state) for c, state, _ in seen] == [(conv, "done")]
    assert "10 min have passed" in seen[0][2]
    assert store.continuations.get(1).fired_by == "deadline"


@pytest.mark.asyncio
async def test_it_never_fires_twice(store: Store) -> None:
    conv = _conv(store)
    store.continuations.set(conv, "verify", due_at=T0 + 60, after_restart=True, now=T0)
    clock = Clock(T0 + 120)  # created before start, and already past its deadline
    lane, seen = _lane(store, clock, started_at=T0 + 100)
    await asyncio.gather(*lane.fire_at_start())
    await asyncio.gather(*await lane.tick())
    await asyncio.gather(*await lane.tick())
    assert len(seen) == 1 and "Claub restarted" in seen[0][2]
    assert store.continuations.get(1).fired_by == "restart"


@pytest.mark.asyncio
async def test_a_crash_mid_turn_does_not_fire_it_again(store: Store, tmp_path: Path) -> None:
    conv = _conv(store)
    store.continuations.set(conv, "verify", due_at=T0 + 1800, after_restart=True, now=T0)
    clock = Clock(T0 + 200)
    started = asyncio.Event()

    async def hang(c: Continuation, prompt: str) -> None:
        started.set()
        await asyncio.Event().wait()

    lane = ContinuationLane(store, hang, started_at=T0 + 100, health=Health(), clock=clock)
    tasks = lane.fire_at_start()
    await started.wait()
    lane.stop()  # the process ends mid-turn
    await asyncio.gather(*tasks, return_exceptions=True)
    # The next start sees nothing pending.
    lane2, seen = _lane(store, Clock(T0 + 4000), started_at=T0 + 3900)
    assert lane2.fire_at_start() == [] and await lane2.tick() == []
    assert seen == []


@pytest.mark.asyncio
async def test_a_failed_turn_is_reported_to_health(store: Store) -> None:
    conv = _conv(store)
    store.continuations.set(conv, "verify", due_at=T0 + 1800, after_restart=True, now=T0)
    health = Health()

    async def boom(c: Continuation, prompt: str) -> None:
        raise RuntimeError("no slot")

    lane = ContinuationLane(store, boom, started_at=T0 + 100, health=health, clock=Clock(T0 + 200))
    await asyncio.gather(*lane.fire_at_start())
    assert "no slot" in health.snapshot()["continuations"]["error"]


@pytest.mark.asyncio
async def test_the_loop_waits_until_the_connectors_are_ready(store: Store) -> None:
    conv = _conv(store)
    store.continuations.set(conv, "verify", due_at=T0 + 1800, after_restart=True, now=T0)
    ready = asyncio.Event()
    lane, seen = _lane(store, Clock(T0 + 200), started_at=T0 + 100)
    lane._ready = ready.wait
    lane.start()
    await asyncio.sleep(0.01)
    assert seen == []
    ready.set()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if seen:
            break
    lane.stop()
    assert [c for c, _, _ in seen] == [conv]


# --- The tool ---


@pytest.fixture
def tools(tmp_path: Path):
    schedules, history = schedule_state(tmp_path / "data" / "claub.sqlite3")
    server = create_mcp_server(schedules, AsyncMock(spec=Scheduler), auth=harness_auth())
    return schedules.store, server


@pytest.mark.asyncio
async def test_continue_here_sets_one_for_the_calling_conversation(tools) -> None:
    store, server = tools
    conv = _conv(store)
    tool = await server.get_tool("continue_here")
    result = await tool.fn(message="Verify the deploy.", in_minutes=20, request=harness_request("main", conv))
    pending = store.continuations.pending(conv)
    assert pending is not None and pending.message == "Verify the deploy."
    assert abs(pending.due_at - pending.created_at - 1200) < 1
    assert not pending.after_restart
    assert "in 20 min" in result and "End your turn" in result and "restart" not in result
    assert "restart" not in tool.description  # an agent that cannot deploy Claub is told nothing of it


@pytest.mark.asyncio
async def test_continue_after_restart_waits_for_the_next_start(tools) -> None:
    store, server = tools
    conv = _conv(store)
    tool = await create_restart_server(store, auth=harness_auth()).get_tool("continue_after_restart")
    result = await tool.fn(message="Verify the deploy.", request=harness_request("main", conv))
    pending = store.continuations.pending(conv)
    assert pending.after_restart and pending.due_at - pending.created_at == pytest.approx(4 * 3600)
    assert "once it has restarted" in result and "End your turn" in result
    # One pending per conversation, whichever tool set it.
    timer = await server.get_tool("continue_here")
    assert "Replaced" in await timer.fn(message="later", in_minutes=5, request=harness_request("main", conv))
    assert not store.continuations.pending(conv).after_restart
    theirs = _conv(store, "journalist")
    assert (await tool.fn(message="x", request=harness_request("main", theirs))).startswith("Error")


@pytest.mark.asyncio
async def test_continue_here_replaces_the_pending_one_and_says_so(tools) -> None:
    store, server = tools
    conv = _conv(store)
    tool = await server.get_tool("continue_here")
    await tool.fn(message="first", in_minutes=30, request=harness_request("main", conv))
    result = await tool.fn(message="second", in_minutes=30, request=harness_request("main", conv))
    assert "Replaced" in result and "first" in result
    assert store.continuations.pending(conv).message == "second"
    assert store.continuations.count_pending() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "minutes", "error"), [
    ("", 30, "empty"),
    ("   ", 30, "empty"),
    ("x" * 4001, 30, "4000"),
    ("ok", 0, "1 and 1440"),
    ("ok", 1441, "1 and 1440"),
])
async def test_continue_here_bounds(tools, message, minutes, error) -> None:
    store, server = tools
    conv = _conv(store)
    tool = await server.get_tool("continue_here")
    result = await tool.fn(message=message, in_minutes=minutes, request=harness_request("main", conv))
    assert result.startswith("Error") and error in result
    assert store.continuations.pending(conv) is None


@pytest.mark.asyncio
async def test_continue_here_needs_the_callers_own_conversation(tools) -> None:
    store, server = tools
    tool = await server.get_tool("continue_here")
    theirs = _conv(store, "journalist")
    assert (await tool.fn(message="x", in_minutes=30, request=harness_request("main", theirs))).startswith("Error")
    assert (await tool.fn(message="x", in_minutes=30, request=harness_request("main", "debug"))).startswith("Error")
    request = harness_request("main", _conv(store))
    request.headers = {"x-agent-name": "main"}
    assert "X-Claub-Conversation" in await tool.fn(message="x", in_minutes=30, request=request)
    assert store.continuations.count_pending() == 0


@pytest.mark.asyncio
async def test_cancel_continuation(tools) -> None:
    store, server = tools
    conv = _conv(store)
    set_tool, cancel = await server.get_tool("continue_here"), await server.get_tool("cancel_continuation")
    assert "No pending" in await cancel.fn(request=harness_request("main", conv))
    await set_tool.fn(message="x", in_minutes=30, request=harness_request("main", conv))
    assert "Cancelled" in await cancel.fn(request=harness_request("main", conv))
    assert store.continuations.pending(conv) is None


# --- The core's turn ---


@pytest.fixture
def core(tmp_path: Path):
    config = AssistantConfig()
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    core = ClaubCore(config=config, runtime=runtime, features=default_features(config))
    fake = FakeConnector(("main",))
    fake.store = store
    core.attach(fake)
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("Deploy verified."))
    return core, fake


def _pending(core: ClaubCore, conv: str) -> Continuation:
    c, _ = core.runtime.store.continuations.set(conv, "verify", due_at=T0 + 1800, after_restart=True, now=T0)
    return c


@pytest.mark.asyncio
async def test_the_turn_runs_in_its_own_conversation_and_posts_there(core) -> None:
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    await core.scheduled_turns.handle_continuation(dataclasses.replace(_pending(core, conv), fired_by="restart"), "[Continuation …]\nverify")
    args, kwargs = core.runtime.run_turn.await_args
    assert args == ("main", "[Continuation …]\nverify")
    assert (kwargs["conv"], kwargs["priority"], kwargs["kind"]) == (conv, "scheduled", "schedule")
    fake.post.assert_awaited_once_with("main", conv, "Deploy verified.", message_id=None)
    fake.post_new_conversation.assert_not_awaited()
    # The divider comes first, so the user sees why the agent is back.
    fake.note.assert_awaited_once_with(
        "main", conv, Notice("wake", "Woke after Claub restarted · continuation set 2:00 PM", passing=True))


@pytest.mark.asyncio
async def test_a_conversation_no_connector_shows_gets_a_place(core) -> None:
    core, fake = core
    conv = core.runtime.new_conversation("main", "schedule")
    await core.scheduled_turns.handle_continuation(_pending(core, conv), "go")
    assert fake.post_new_conversation.await_args.args[:3] == ("main", conv, "Deploy verified.")
    assert core.runtime.store.conversations.get(conv) is not None


@pytest.mark.asyncio
async def test_no_post_posts_nothing(core) -> None:
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("[NO_POST]"))
    await core.scheduled_turns.handle_continuation(_pending(core, conv), "go")
    fake.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_missing_conversation_runs_nothing_and_creates_nothing(core) -> None:
    core, fake = core
    before = core.runtime.store.conversations.count()
    gone = Continuation(id=9, conversation_id="c_gone", message="x", created_at=T0, due_at=T0, after_restart=False, state="done",
                        fired_at=T0, fired_by="restart")
    await core.scheduled_turns.handle_continuation(gone, "go")
    core.runtime.run_turn.assert_not_awaited()
    assert core.runtime.store.conversations.count() == before
    fake.post_new_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_closed_topic_runs_nothing(core) -> None:
    core, fake = core
    store = core.runtime.store
    child = store.topics.create_child(store.topics.id_of("main"), "Deploys", actor="admin")
    conv = store.conversations.create(child.id, "chat", link=("fake", "301")).id
    c = _pending(core, conv)
    store.topics.close(child.id, actor="admin")
    await core.scheduled_turns.handle_continuation(c, "go")
    core.runtime.run_turn.assert_not_awaited()
    fake.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_trashed_conversation_runs_nothing(core) -> None:
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    c = _pending(core, conv)
    core.runtime.store.conversations.trash(conv)
    await core.scheduled_turns.handle_continuation(c, "go")
    core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_turn_is_noted_in_the_conversation(core) -> None:
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("agent crashed"))
    with pytest.raises(RuntimeError):
        await core.scheduled_turns.handle_continuation(_pending(core, conv), "go")
    fake.note.assert_awaited_with("main", conv, Notice("failure", "Continuation failed: agent crashed"))
    assert [c.args[2].kind for c in fake.note.await_args_list] == ["wake", "failure"]


@pytest.mark.asyncio
async def test_an_authentication_failure_is_noted_in_the_conversation(core) -> None:
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    core.runtime.run_turn = AsyncMock(side_effect=AuthenticationError("logged out"))
    with pytest.raises(AuthenticationError):
        await core.scheduled_turns.handle_continuation(_pending(core, conv), "go")
    fake.note.assert_awaited_with("main", conv, Notice("failure", authentication_message()))


@pytest.mark.asyncio
async def test_start_fires_pending_continuations_once_the_connectors_are_ready(core, monkeypatch) -> None:
    """End to end through ``ClaubCore.start``: a row from before the start runs its turn in place."""
    core, fake = core
    conv = linked(core.runtime.store, "main", "fake", "300")
    set_at = time.time() - 60  # by the process before this one
    core.runtime.store.continuations.set(conv, "verify the deploy", due_at=set_at + 1800, after_restart=True, now=set_at)
    monkeypatch.setattr(core, "_start_mcp_server", AsyncMock())
    monkeypatch.setattr(core.runtime, "supervise", AsyncMock())
    monkeypatch.setattr(core.runtime, "reap_idle", AsyncMock())
    await core.start()
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fake.post.await_count:
                break
        fake.wait_until_connected.assert_awaited()
        prompt = core.runtime.run_turn.await_args.args[1]
        assert prompt.startswith("[Continuation you set at ") and "Claub restarted at" in prompt
        assert prompt.endswith("\nverify the deploy")
        fake.post.assert_awaited_once()
        assert core.runtime.store.continuations.pending(conv) is None
        assert core.status()["schedules"]["continuations_pending"] == 0
    finally:
        await core.shutdown()


# --- A restart that ended background tasks wakes their conversations ---


def test_the_wake_prompt_names_the_restart_and_each_task() -> None:
    tasks = ({"id": "b1", "description": "watch the GPU run", "kind": "monitor_mcp", "started_at": 1.0},
             {"id": "b2", "description": "uv run embed.py", "kind": "local_bash", "started_at": 2.0})
    prompt = restart_wake_prompt(tasks, started_at=T0)
    assert prompt.startswith("[Claub restarted at ")
    assert "watch the GPU run" in prompt and "uv run embed.py" in prompt
    assert "carry on" in prompt


@pytest.mark.asyncio
async def test_start_wakes_the_conversations_whose_background_tasks_the_restart_ended(core, monkeypatch) -> None:
    core, fake = core
    store = core.runtime.store
    cut = linked(store, "main", "fake", "300")
    other = linked(store, "main", "fake", "301")
    continued = linked(store, "main", "fake", "302")
    task = {"id": "b1", "description": "watch the GPU run", "kind": "monitor_mcp", "started_at": 1.0}
    for conv in (cut, continued):
        store.conversations.set_background(conv, [task])
    set_at = time.time() - 60
    store.continuations.set(continued, "verify the deploy", due_at=set_at + 1800, after_restart=True, now=set_at)
    monkeypatch.setattr(core, "_start_mcp_server", AsyncMock())
    monkeypatch.setattr(core.runtime, "supervise", AsyncMock())
    monkeypatch.setattr(core.runtime, "reap_idle", AsyncMock())
    await core.start()
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fake.post.await_count >= 2:
                break
        await asyncio.sleep(0.05)
        by_conv = {c.kwargs["conv"]: c.args[1] for c in core.runtime.run_turn.await_args_list}
        assert set(by_conv) == {cut, continued}  # the continuation is its wake; nothing runs in *other*
        assert by_conv[cut].startswith("[Claub restarted at ") and "watch the GPU run" in by_conv[cut]
        assert by_conv[continued].startswith("[Continuation you set at ")
        wakes = {c.args[1]: c.args[2] for c in fake.note.await_args_list if c.args[2].kind == "wake"}
        assert wakes[cut] == Notice("wake", "Woke after Claub restarted · 1 background task stopped", passing=True)
        assert wakes[continued].text.startswith("Woke after Claub restarted · continuation set ")
        assert store.conversations.get(cut).background == ()
        assert other not in by_conv
    finally:
        await core.shutdown()
