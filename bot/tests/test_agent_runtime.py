import asyncio
import functools
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_assistant.features import default_features, harness_of
from claude_assistant.providers import authentication_message
from claude_assistant.idle_compaction import Compacted
from claude_assistant.turn_events import Narration, TurnResult
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.store import Store
from tests.fakes import (
    _CompactingProcess, _FakeProcess, _compacting_build, _fake_build, _live_process, _ticks, linked, make_topics, place,
)


def test_build_agent_process_model_precedence(tmp_path: Path, store) -> None:
    """Override, then the topic's model, then the instance's."""
    from claude_assistant.process_builder import build_agent_process

    make_topics(store, tmp_path)
    store.topics.set_setting(store.topics.id_of("main"), "model", "sonnet", actor="test")
    common: dict[str, Any] = dict(
        name="main", workspace=tmp_path, config=AssistantConfig(model="haiku"), mcp_configs=[],
        disallowed_skills=[], settings=store.topics.resolve(store.topics.id_of("main")),
    )
    assert build_agent_process(**common, model_override="opus").model == "opus"
    assert build_agent_process(**common).model == "sonnet"
    common["settings"] = None
    assert build_agent_process(**common).model == "haiku"
    assert build_agent_process(**common, model_override="opus").model == "opus"


def test_core_modules_do_not_import_discord() -> None:
    import claude_assistant.agent_runtime as runtime
    import claude_assistant.model_choice as model_choice
    import claude_assistant.process_builder as process_builder
    for module in (runtime, process_builder, model_choice):
        source = Path(module.__file__).read_text()
        assert "import discord" not in source and "voice_recv" not in source


# --- AgentRuntime: processes, conversations and turns ---


@pytest.fixture
def config() -> AssistantConfig:
    return AssistantConfig()


def _runtime(config: AssistantConfig, tmp_path: Path, store: Store) -> AgentRuntime:
    """A runtime on the instance at *tmp_path*: top-level topics main (channel 100) and journalist (200)."""
    layout = make_topics(store, tmp_path, ("main", "journalist"), channels={"main": "100", "journalist": "200"})
    return AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[])


@pytest.fixture
def runtime(config: AssistantConfig, tmp_path: Path, store: Store) -> Iterator[AgentRuntime]:
    _FakeProcess.made = []
    runtime = _runtime(config, tmp_path, store)
    yield runtime
    runtime.archives.close()


def thread(runtime: AgentRuntime, thread_id: int, agent: str = "main") -> str:
    """The conversation of *agent*'s Discord thread *thread_id* (made the first time)."""
    return runtime.conversation_for(agent, "discord", thread_id)


@pytest.mark.asyncio
async def test_process_for_reuses_the_process_when_the_model_matches(runtime: AgentRuntime) -> None:
    runtime.models.set_agent_model("main", "opus")
    process = _live_process(model="opus")
    slot = place(runtime, thread(runtime, 1), process)

    with patch.object(runtime, "_start_agent", new=AsyncMock()) as start:
        assert await runtime._process_for(slot) is process
    start.assert_not_awaited()
    process.wait_until_idle.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_for_drains_the_turn_before_applying_a_model_change(runtime: AgentRuntime) -> None:
    runtime.models.set_agent_model("main", "opus")
    old = _live_process(model="sonnet", busy=True)  # predates the /model change
    slot = place(runtime, thread(runtime, 1), old)
    replacement = _live_process(model="opus")

    order: list[str] = []
    old.wait_until_idle = AsyncMock(side_effect=lambda: order.append("drained"))
    old.stop = AsyncMock(side_effect=lambda: order.append("stopped"))

    async def _start(name: str, conv: str, **_: Any) -> MagicMock:
        order.append("started")
        return replacement

    with patch.object(runtime, "_start_agent", new=AsyncMock(side_effect=_start)):
        assert await runtime._process_for(slot) is replacement

    # Order is the whole point: restarting before the turn drains is what kills it.
    assert order == ["drained", "stopped", "started"]
    assert slot.process is replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("key, value", [
    ("grants", {"sandbox": ["*"]}), ("browser_profile", "elsewhere"), ("effort", "max"),
])
async def test_process_for_restarts_when_its_topics_settings_change(runtime: AgentRuntime, key, value) -> None:
    """A grant, profile or effort change (not only the model) restarts the process at its next turn."""
    conv = thread(runtime, 1)
    old = _live_process(model=runtime.models.effective_model("main", conv))
    slot = place(runtime, conv, old)
    slot.fingerprint = runtime.builder.fingerprint("main", conv)
    replacement = _live_process(model=old.model)
    with patch.object(runtime, "_start_agent", new=AsyncMock(return_value=replacement)) as start:
        assert await runtime._process_for(slot) is old
        start.assert_not_awaited()
        runtime.store.topics.set_setting(runtime.topic_id("main"), key, value, actor="admin")
        assert await runtime._process_for(slot) is replacement
    old.stop.assert_awaited_once()
    assert slot.fingerprint == runtime.builder.fingerprint("main", conv)


@pytest.mark.asyncio
async def test_an_instruction_edit_waits_for_the_next_natural_start(runtime: AgentRuntime) -> None:
    conv = thread(runtime, 1)
    old = _live_process(model=runtime.models.effective_model("main", conv))
    slot = place(runtime, conv, old)
    slot.fingerprint = runtime.builder.fingerprint("main", conv)
    (runtime.layout.agent_dir("main") / "TOPIC.md").write_text("new instructions")
    with patch.object(runtime, "_start_agent", new=AsyncMock()) as start:
        assert await runtime._process_for(slot) is old
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_conversation_runs_on_its_own_process(runtime: AgentRuntime) -> None:
    """A process per conversation: each resumes its own session, and a further
    turn in a conversation reuses its process; nothing is switched or stopped."""
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        assert await runtime.run_turn("main", "a1", conv=thread(runtime, 1)) == TurnResult("reply to a1")
        await runtime.run_turn("main", "b1", conv=thread(runtime, 2))
        await runtime.run_turn("main", "a2", conv=thread(runtime, 1))
        await runtime.run_turn("main", "a3", conv=thread(runtime, 1))

    first, second = _FakeProcess.made
    assert first.starts == [(None, True)] and second.starts == [(None, True)]
    assert first.stops == [] and second.stops == []
    assert runtime.store.sessions.current_id(thread(runtime, 1)) == first.session_id
    assert runtime.store.sessions.current_id(thread(runtime, 2)) == second.session_id
    assert runtime.process_of(thread(runtime, 1)) is first
    assert {live.conversation for live in runtime.live()} == {thread(runtime, 1), thread(runtime, 2)}


@pytest.mark.asyncio
async def test_two_conversations_of_one_agent_run_at_once(runtime: AgentRuntime) -> None:
    """Review focus 1, in the runtime: a turn in another thread does not wait for the running one."""
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "warm up", conv=thread(runtime, 1))
        process = _FakeProcess.made[0]
        process.release = asyncio.Event()
        long_turn = asyncio.create_task(runtime.run_turn("main", "long", conv=thread(runtime, 1)))
        await asyncio.sleep(0)
        assert await runtime.run_turn("main", "other", conv=thread(runtime, 2)) == TurnResult("reply to other")
        assert not long_turn.done()
        assert runtime.is_running(thread(runtime, 1)) and not runtime.is_running(thread(runtime, 2))
        process.release.set()
        assert await long_turn == TurnResult("reply to long")
    assert process.stops == []


@pytest.mark.asyncio
async def test_turns_of_one_conversation_run_one_at_a_time(runtime: AgentRuntime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "warm up", conv=thread(runtime, 1))
        process = _FakeProcess.made[0]
        process.release = asyncio.Event()
        first = asyncio.create_task(runtime.run_turn("main", "first", conv=thread(runtime, 1)))
        await asyncio.sleep(0)
        second = asyncio.create_task(runtime.run_turn("main", "second", conv=thread(runtime, 1)))
        await asyncio.sleep(0.01)
        assert not first.done() and not second.done()
        process.release.set()
        assert await first == TurnResult("reply to first") and await second == TurnResult("reply to second")
    assert len(_FakeProcess.made) == 1


def test_model_override_of_a_thread_beats_the_agents(runtime: AgentRuntime) -> None:
    runtime.models.set_agent_model("main", "sonnet")
    runtime.models.set_conversation_model(thread(runtime, 7), "opus")
    assert runtime.models.effective_model("main", thread(runtime, 7)) == "opus"
    assert runtime.models.effective_model("main", thread(runtime, 8)) == "sonnet"
    assert runtime.models.effective_model("main") == "sonnet"


@pytest.mark.asyncio
async def test_a_failed_start_keeps_the_model_override_and_the_session(runtime: AgentRuntime) -> None:
    """start() fails only at spawn (an OSError): neither the /model choice nor the session is to blame."""
    conv = thread(runtime, 1)
    runtime.models.set_agent_model("main", "sonnet")
    runtime.models.set_conversation_model(conv, "opus")
    runtime.store.sessions.set(conv, "sess-1", "/tmp")
    with patch("claude_assistant.process_builder.build_agent_process") as mock_build:
        mock_build.return_value.start = AsyncMock(side_effect=OSError(11, "Resource temporarily unavailable"))
        with pytest.raises(OSError):
            await runtime._start_agent("main", conv)
    assert [c.args for c in mock_build.return_value.start.await_args_list] == [("sess-1",), ("sess-1",)]
    assert runtime.models.conversation_model(conv) == "opus" and runtime.models.agent_model("main") == "sonnet"
    assert runtime.store.sessions.current_id(conv) == "sess-1"


@pytest.mark.asyncio
async def test_a_transient_start_failure_is_retried_on_the_same_session(runtime: AgentRuntime) -> None:
    conv = thread(runtime, 1)
    runtime.store.sessions.set(conv, "sess-1", "/tmp")
    process = MagicMock()
    process.start = AsyncMock(side_effect=[OSError("fork failed"), None])
    await runtime._start_or_retry(process, "main", conv, "sess-1")
    assert [call.args for call in process.start.await_args_list] == [("sess-1",), ("sess-1",)]
    assert runtime.store.sessions.current_id(conv) == "sess-1"


@pytest.mark.asyncio
async def test_start_leaves_the_workspaces_claude_dir_alone(runtime: AgentRuntime) -> None:
    """No .claude/skills or .claude/agents symlinks are made; old ones stay as they are."""
    workspace = runtime.layout.workspace_dir
    with patch("claude_assistant.process_builder.build_agent_process", return_value=_FakeProcess()):
        await runtime._start_agent("main", thread(runtime, 1))
    assert workspace.is_dir() and not (workspace / ".claude").exists()

    (workspace / "skills").mkdir()
    (workspace / ".claude").mkdir()
    (workspace / ".claude" / "skills").symlink_to("../skills")
    with patch("claude_assistant.process_builder.build_agent_process", return_value=_FakeProcess()):
        await runtime._start_agent("journalist", thread(runtime, 2, "journalist"))
    assert (workspace / ".claude" / "skills").is_symlink()
    assert sorted(p.name for p in (workspace / ".claude").iterdir()) == ["skills"]


class _NarratingProcess(_FakeProcess):
    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        if kwargs.get("on_event"):
            kwargs["on_event"](Narration("Looking it up."))
        return TurnResult(f"Looking it up.\n\nreply to {content}", reply=f"reply to {content}",
                          narration=("Looking it up.",))


@pytest.mark.asyncio
async def test_turns_are_archived_with_what_the_agent_wrote(runtime: AgentRuntime) -> None:
    shown: list = []
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=lambda **k: _NarratingProcess()):
        result = await runtime.run_turn(
            "main", "prompt with instructions", conv=thread(runtime, 777), kind="api",
            said="Message from HA:\nturn on the lights", on_event=shown.append,
        )
        await runtime.run_turn("main", "/compact", raw=True, conv=thread(runtime, 777))

    messages = runtime.archives.get("main").messages(thread(runtime, 777))
    assert [(m.role, m.text) for m in messages] == [
        ("user", "Message from HA:\nturn on the lights"),
        ("assistant", "Looking it up.\n\nreply to prompt with instructions"),
    ]
    assert shown == [Narration("Looking it up.")]  # narration still reaches whoever shows the turn
    assert result.reply == "reply to prompt with instructions"  # and is not in the reply left to show
    rows = runtime.store.messages.said_in(thread(runtime, 777))
    assert [(m.role, m.kind, m.shown) for m in rows] == [("user", "api", None), ("agent", "api", None)]
    # Both belong to the turn, which is logged; the raw /compact turn is too, without messages.
    turns = runtime.store.turns.for_conversation(thread(runtime, 777))
    assert [(t["kind"], t["state"]) for t in turns] == [("api", "replied"), ("compact", "replied")]
    assert {m.turn_id for m in rows} == {turns[0]["id"]}


@pytest.mark.asyncio
async def test_run_turn_passes_the_event_consumer_to_the_process(runtime: AgentRuntime) -> None:
    process = _FakeProcess()
    process.send_message = AsyncMock(return_value=TurnResult("ok"))
    on_event = lambda event: None  # noqa: E731
    with patch("claude_assistant.process_builder.build_agent_process", return_value=process):
        await runtime.run_turn("main", "hi", conv=thread(runtime, 1), on_event=on_event)
    assert process.send_message.await_args.kwargs["on_event"] is on_event


@pytest.mark.asyncio
async def test_a_turn_nobody_showed_is_archived_with_its_narration_too(runtime: AgentRuntime) -> None:
    """What is recorded does not depend on whether anyone consumed the turn's events."""
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=lambda **k: _NarratingProcess()):
        conversation = runtime.new_conversation("main", "schedule")
        await runtime.run_turn("main", "scan", conv=conversation, kind="schedule")
    assert [m.said for m in runtime.store.messages.said_in(conversation)] == ["scan", "Looking it up.\n\nreply to scan"]


@pytest.mark.asyncio
async def test_archive_drops_posting_markers(runtime: AgentRuntime) -> None:
    process = _FakeProcess()
    process.send_message = AsyncMock(return_value=TurnResult("[NO_POST]"))
    with patch("claude_assistant.process_builder.build_agent_process", return_value=process):
        conversation = runtime.new_conversation("main", "schedule")
        await runtime.run_turn("main", "[scheduled] scan", conv=conversation, kind="schedule")
    # Archived under the core id until the conversation gets a connector id.
    assert [m.role for m in runtime.archives.get("main").messages(conversation)] == ["user"]


@pytest.mark.asyncio
async def test_steered_messages_are_archived(runtime: AgentRuntime) -> None:
    process = MagicMock()
    process.busy = True
    process.steer = AsyncMock(return_value=True)
    place(runtime, thread(runtime, 777), process, running="chat")
    assert not await runtime.steer("main", thread(runtime, 778), "another thread's")
    assert await runtime.steer("main", thread(runtime, 777), "also this")
    assert [m.text for m in runtime.archives.get("main").messages(thread(runtime, 777))] == ["also this"]
    assert await runtime.steer("main", thread(runtime, 777), "stored by its connector", record=False)
    assert len(runtime.store.messages.said_in(thread(runtime, 777))) == 1


@pytest.mark.asyncio
async def test_last_active_is_the_most_recent_conversation_on_a_connector(runtime) -> None:
    app = linked(runtime.store, "main", "app", "app-1")
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "in the app", conv=app)
        await runtime.run_turn("main", "in a thread", conv=thread(runtime, 77))
    assert runtime.last_active("main") == thread(runtime, 77)
    assert runtime.last_active("main", "app") == app
    assert runtime.last_active("main", "discord") == thread(runtime, 77)
    assert runtime.last_active("journalist") is None


@pytest.mark.asyncio
async def test_a_turn_records_its_session_and_end(runtime: AgentRuntime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_compacting_build):
        await runtime.run_turn("main", "hi", conv=thread(runtime, 5))
    conversation = runtime.store.conversations.get(thread(runtime, 5))
    session = runtime.store.sessions.current(conversation.id)
    assert session.session_id == _FakeProcess.made[0].session_id
    assert session.cwd == str(runtime.layout.workspace_dir)
    assert conversation.context_pct == 50.0 and conversation.last_turn_at is not None
    assert conversation.model == "claude-opus-5-5"


@pytest.mark.asyncio
async def test_a_conversation_whose_first_turn_never_ended_starts_fresh(tmp_path: Path, config) -> None:
    """Review focus 1: created, then the bot died before the session id was known (no placeholder state)."""
    path = tmp_path / "claub.sqlite3"
    first = _runtime(config, tmp_path, Store.open(path))
    conversation = first.new_conversation("main", "schedule")
    first.store.db.close()  # the crash
    second = _runtime(config, tmp_path, Store.open(path))
    _FakeProcess.made = []
    try:
        with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
            assert await second.run_turn("main", "go", conv=conversation) == TurnResult("reply to go")
        assert _FakeProcess.made[0].starts == [(None, True)]
        assert second.store.sessions.current_id(conversation) == _FakeProcess.made[0].session_id
    finally:
        second.store.close()
        first.archives.close()
        second.archives.close()


@pytest.mark.asyncio
async def test_a_clear_starts_the_next_generation_fresh_and_drops_queued_turns(runtime: AgentRuntime) -> None:
    from claude_assistant.agent_runtime import Cleared
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "a", conv=thread(runtime, 1))
        before = runtime.clear_count(thread(runtime, 1))
        await runtime.clear_conversation("main", thread(runtime, 1))
        with pytest.raises(Cleared):
            await runtime.run_turn("main", "queued before", conv=thread(runtime, 1), clear_count=before)
        await runtime.run_turn("main", "after", conv=thread(runtime, 1))
    first, second = _FakeProcess.made
    assert second.starts == [(None, True)]
    assert runtime.clear_count(thread(runtime, 1)) == 1
    assert runtime.store.sessions.current_id(thread(runtime, 1)) == second.session_id


# --- Supervisor and idle reaper ---


@pytest.mark.asyncio
async def test_a_dead_process_is_reported_once_with_its_conversation(runtime, monkeypatch) -> None:
    dead = _FakeProcess(); dead.is_alive = False
    place(runtime, thread(runtime, 1), dead)
    reported: list[tuple[str, str]] = []
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))  # _ticks(n): returns n times, then raises CancelledError
    async def on_death(agent: str, conv: str) -> None:
        reported.append((agent, conv))
    await runtime.supervise(on_death)
    assert reported == [("main", thread(runtime, 1))] and runtime.live() == [] and not runtime._slots


@pytest.mark.asyncio
async def test_supervisor_keeps_the_process_a_turn_started_while_it_reported(
    runtime, monkeypatch,
) -> None:
    """Regression: the supervisor awaited the death report (a network post),
    then deleted the agent's entry. A turn that restarted the agent during
    the post had stored a new live process there; deleting it left that
    process running untracked and never reaped, and the next turn started
    another one."""
    dead = _FakeProcess(); dead.is_alive = False
    place(runtime, thread(runtime, 1), dead)
    new = _FakeProcess(); new.is_alive = True
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))

    async def on_death(agent: str, conv: str) -> None:
        place(runtime, conv, new)

    await runtime.supervise(on_death)
    assert runtime.process_of(thread(runtime, 1)) is new


@pytest.mark.asyncio
async def test_supervisor_leaves_a_dead_process_to_its_running_turn(runtime, monkeypatch) -> None:
    """The turn restarts it and retries; nothing is reported."""
    dead = _FakeProcess(); dead.is_alive = False
    place(runtime, thread(runtime, 1), dead, running="chat")
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))
    on_death = AsyncMock()
    async with runtime._conv_lock(thread(runtime, 1)):
        await runtime.supervise(on_death)
    on_death.assert_not_awaited()
    assert runtime._slots


@pytest.mark.asyncio
async def test_a_process_idles_until_the_deadline_drawn_when_its_turn_ended(runtime: AgentRuntime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "a1", conv=thread(runtime, 1))
    slot = runtime._slots[thread(runtime, 1)]
    assert slot.idle_deadline == slot.last_activity + _FakeProcess.made[0].reap_threshold
    assert runtime.idle_past_deadline(slot.idle_deadline - 1) == []
    assert runtime.idle_past_deadline(slot.idle_deadline) == [slot]


@pytest.mark.asyncio
async def test_the_reaper_stops_only_idle_processes_past_their_deadline(runtime: AgentRuntime, monkeypatch) -> None:
    import time
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        for n in (1, 2, 3):
            await runtime.run_turn("main", "hi", conv=thread(runtime, n))
    overdue, fresh, running = (runtime._slots[thread(runtime, n)] for n in (1, 2, 3))
    overdue.idle_deadline = running.idle_deadline = time.monotonic() - 1
    running.running = "chat"  # a turn holds it
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) > 1:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await runtime.reap_idle()
    monkeypatch.setattr(asyncio, "sleep", real_sleep)

    first, second, third = _FakeProcess.made
    assert first.stops == [True] and second.stops == [] and third.stops == []
    assert runtime.process_of(thread(runtime, 1)) is None
    assert {live.conversation for live in runtime.live()} == {thread(runtime, 2), thread(runtime, 3)}
    # One tick of REAP_INTERVAL_S per pass, never a wait per process.
    from claude_assistant.agent_runtime import REAP_INTERVAL_S
    assert sleeps == [REAP_INTERVAL_S, REAP_INTERVAL_S]


@pytest.mark.asyncio
async def test_the_reaper_leaves_a_conversation_whose_turn_holds_its_lock(runtime: AgentRuntime) -> None:
    """A turn that has its lock but not yet its slot (the start of compact_idle) keeps the process."""
    import time
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "a1", conv=thread(runtime, 1))
    runtime._slots[thread(runtime, 1)].idle_deadline = time.monotonic() - 1
    async with runtime._conv_lock(thread(runtime, 1)):
        assert runtime.idle_past_deadline(time.monotonic()) == []


# --- Idle compaction: compact large conversations while their cache is warm ---


@pytest.fixture
def idle_runtime(runtime: AgentRuntime) -> Iterator[AgentRuntime]:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_compacting_build):
        yield runtime


async def _run_due_compactions(runtime: AgentRuntime, idle_for: float) -> list[str | None]:
    """Run the idle check as if *idle_for* seconds had passed since the turns ended."""
    import time
    return [
        await runtime.compact_idle(conv, idle)
        for conv, idle in runtime.due_idle_compactions(time.monotonic() + idle_for)
    ]


def _compactions(process: _CompactingProcess) -> list[tuple[str, dict]]:
    return [sent for sent in process.sent if sent[0] == "/compact"]


@pytest.mark.asyncio
async def test_idle_conversation_is_compacted_before_its_cache_expires(idle_runtime: AgentRuntime) -> None:
    from claude_assistant.idle_compaction import IDLE_S
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    process = _FakeProcess.made[0]

    assert await _run_due_compactions(runtime, IDLE_S - 60) == []
    assert _compactions(process) == [], "not idle long enough yet"
    notes = await _run_due_compactions(runtime, IDLE_S + 1)

    assert _compactions(process) == [("/compact", {"raw": True})]
    assert notes == [Compacted(50.0, 3.0)]
    assert runtime.store.conversations.get(thread(runtime, 300)).context_pct == 3
    assert notes[0].text == "Compacted while idle · context 50% → 3%"
    assert runtime.process_of(thread(runtime, 300)) is process, "a live process is left running"
    assert await _run_due_compactions(runtime, IDLE_S + 1) == []
    assert len(_compactions(process)) == 1, "once per idle stretch"


@pytest.mark.asyncio
async def test_idle_compaction_never_restarts_a_process_for_a_settings_change(idle_runtime: AgentRuntime) -> None:
    """Review S5: a changed topic setting waits for the next real turn; compaction leaves that process alone."""
    from claude_assistant.idle_compaction import IDLE_S
    runtime = idle_runtime
    conv = thread(runtime, 300)
    await runtime.run_turn("main", "hello", conv=conv)
    process = _FakeProcess.made[0]
    runtime.store.topics.set_setting(runtime.topic_id("main"), "effort", "max", actor="admin")
    assert await _run_due_compactions(runtime, IDLE_S + 1) == [None]
    assert _compactions(process) == [] and process.stops == [] and len(_FakeProcess.made) == 1
    assert runtime.process_of(conv) is process
    await runtime.run_turn("main", "next", conv=conv)
    assert len(_FakeProcess.made) == 2  # the real turn restarts it with the new settings


@pytest.mark.asyncio
async def test_idle_compaction_of_a_stopped_conversation_leaves_it_stopped(idle_runtime: AgentRuntime) -> None:
    """No process outlives the compaction, and the other conversations' processes are left alone."""
    from claude_assistant.idle_compaction import IDLE_S
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    await runtime.run_turn("main", "other", conv=thread(runtime, 301))
    first, other = _FakeProcess.made
    runtime._idle_convs.pop(thread(runtime, 301))
    await runtime._stop_slot(runtime._slots[thread(runtime, 300)])  # what the reaper does

    await _run_due_compactions(runtime, IDLE_S + 1)

    compactor = _FakeProcess.made[2]
    assert compactor.starts == [(first.session_id, True)]
    assert _compactions(compactor) == [("/compact", {"raw": True})]
    assert compactor.stops == [True]
    assert runtime.process_of(thread(runtime, 300)) is None
    assert runtime.process_of(thread(runtime, 301)) is other and other.stops == []
    assert runtime.store.sessions.current_id(thread(runtime, 300)) == first.session_id


@pytest.mark.asyncio
async def test_an_idle_compaction_is_skipped_when_the_pool_is_full(idle_runtime: AgentRuntime) -> None:
    """It never queues: with the one slot mid-turn it is skipped at once."""
    runtime = idle_runtime
    runtime.max_processes = 1
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    idle = runtime._idle_convs.pop(thread(runtime, 300))
    await runtime._stop_slot(runtime._slots[thread(runtime, 300)])
    busy = _FakeProcess(); busy.is_alive = True
    place(runtime, thread(runtime, 301), busy, running="chat")  # the one slot, mid-turn

    assert await asyncio.wait_for(runtime.compact_idle(thread(runtime, 300), idle), 1) is None

    assert len(_FakeProcess.made) == 1, "no process was started for it"
    assert runtime.queued() == 0
    assert runtime.store.conversations.get(thread(runtime, 300)).state == "idle"


@pytest.mark.asyncio
async def test_one_background_turn_runs_at_a_time(runtime: AgentRuntime) -> None:
    gate = asyncio.Event()

    def build(**kwargs: Any) -> _FakeProcess:
        process = _fake_build(**kwargs)
        process.release = gate
        return process

    with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
        first = asyncio.create_task(runtime.run_turn("main", "tidy", conv=runtime.new_conversation("main", "memory"), kind="memory"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(runtime.run_turn("journalist", "tidy", conv=runtime.new_conversation("journalist", "memory"), kind="memory"))
        chat = asyncio.create_task(runtime.run_turn("main", "hi", conv=thread(runtime, 1)))
        await asyncio.sleep(0.01)
        assert len(_FakeProcess.made) == 2, "the chat turn started; the second tidy-up waits"
        assert runtime.queued() == 1
        gate.set()
        await asyncio.gather(first, second, chat)
    assert len(_FakeProcess.made) == 3


@pytest.mark.asyncio
async def test_small_conversations_are_not_compacted(idle_runtime: AgentRuntime) -> None:
    from claude_assistant.idle_compaction import IDLE_S
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    process = _FakeProcess.made[0]
    process.turn_pct = 20.0
    await runtime.run_turn("main", "again", conv=thread(runtime, 300))

    assert await _run_due_compactions(runtime, IDLE_S + 1) == []

    assert _compactions(process) == []
    assert runtime._idle_convs == {}, "forgotten once idle"


@pytest.mark.asyncio
async def test_idle_compaction_skips_a_conversation_with_a_later_turn(idle_runtime: AgentRuntime) -> None:
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    idle = runtime._idle_convs.pop(thread(runtime, 300))
    await runtime.run_turn("main", "back again", conv=thread(runtime, 300))

    assert await runtime.compact_idle(thread(runtime, 300), idle) is None

    assert _compactions(_FakeProcess.made[0]) == []


@pytest.mark.asyncio
async def test_idle_busy_writer_retries_only_before_submission(idle_runtime: AgentRuntime) -> None:
    from claude_assistant.agent_process import SessionBusy
    from claude_assistant.idle_compaction import IDLE_S

    runtime = idle_runtime
    conv = thread(runtime, 300)
    await runtime.run_turn("main", "hello", conv=conv)
    idle = runtime._idle_convs[conv]
    with patch.object(runtime.process_of(conv), "send_message", side_effect=SessionBusy("busy")):
        assert await _run_due_compactions(runtime, IDLE_S) == [None]
    assert runtime._idle_convs[conv] == idle
    assert await _run_due_compactions(runtime, IDLE_S + 60) == [Compacted(50.0, 3.0)]
    assert conv not in runtime._idle_convs


@pytest.mark.asyncio
async def test_idle_skips_backend_change_after_reaping(idle_runtime: AgentRuntime) -> None:
    runtime = idle_runtime
    conv = thread(runtime, 300)
    await runtime.run_turn("main", "hello", conv=conv)
    idle = runtime._idle_convs.pop(conv)
    await runtime._stop_slot(runtime._slots[conv])
    runtime.models.set_agent_model("main", "gpt-6-luna")
    assert await runtime.compact_idle(conv, idle) is None
    assert runtime.store.sessions.current_id(conv) == idle.session_id
    assert len(_FakeProcess.made) == 1


@pytest.mark.asyncio
async def test_idle_compaction_skips_a_cleared_conversation(idle_runtime: AgentRuntime) -> None:
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    idle = runtime._idle_convs.pop(thread(runtime, 300))
    runtime.store.conversations.bump_generation(thread(runtime, 300))  # a /clear

    assert await runtime.compact_idle(thread(runtime, 300), idle) is None

    assert _compactions(_FakeProcess.made[0]) == []


@pytest.mark.asyncio
async def test_idle_compaction_gives_up_once_the_cache_may_have_expired(idle_runtime: AgentRuntime) -> None:
    """Waiting behind another turn can take it past the cache's life."""
    import dataclasses
    import time
    from claude_assistant.idle_compaction import LATEST_S
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    idle = dataclasses.replace(runtime._idle_convs.pop(thread(runtime, 300)), ended=time.monotonic() - LATEST_S - 1)

    assert await runtime.compact_idle(thread(runtime, 300), idle) is None

    assert _compactions(_FakeProcess.made[0]) == []


@pytest.mark.asyncio
async def test_idle_compaction_the_cli_declined_gives_no_note(idle_runtime: AgentRuntime) -> None:
    runtime = idle_runtime
    await runtime.run_turn("main", "hello", conv=thread(runtime, 300))
    process = _FakeProcess.made[0]
    process.compact_reply = "Not enough messages to compact."
    idle = runtime._idle_convs.pop(thread(runtime, 300))

    assert await runtime.compact_idle(thread(runtime, 300), idle) is None

    assert _compactions(process) == [("/compact", {"raw": True})]


@pytest.mark.asyncio
async def test_idle_state_follows_a_conversation_into_its_thread(idle_runtime: AgentRuntime) -> None:
    """A conversation keeps its id when it gets a thread, so nothing moves."""
    runtime = idle_runtime
    conversation = runtime.new_conversation("main", "schedule")
    await runtime.run_turn("main", "[scheduled] prompt", conv=conversation)
    runtime.link("main", conversation, "discord", "301")
    assert set(runtime._idle_convs) == {conversation} and thread(runtime, 301) == conversation


@pytest.mark.asyncio
async def test_on_start_runs_once_the_conversation_lock_is_held(runtime: AgentRuntime) -> None:
    order: list[str] = []
    process = _FakeProcess()

    async def send_message(content, **kwargs):
        order.append("send")
        return TurnResult("ok")

    process.send_message = send_message
    with patch("claude_assistant.process_builder.build_agent_process", return_value=process):
        async with runtime._conv_lock(thread(runtime, 1)):
            turn = asyncio.create_task(
                runtime.run_turn("main", "hi", conv=thread(runtime, 1), on_start=lambda: order.append("start")),
            )
            await asyncio.sleep(0.01)
            assert order == []  # still waiting for the agent
        await turn
    assert order == ["start", "send"]


@pytest.mark.asyncio
async def test_a_failed_start_reaches_health_and_a_later_start_clears_it(runtime: AgentRuntime) -> None:
    class Broken(_FakeProcess):
        async def start(self, session_id=None, run_hooks=True):
            raise OSError("claude not found")

    builds = iter([Broken(), _FakeProcess()])
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=lambda **kw: next(builds)):
        with pytest.raises(OSError):
            await runtime.run_turn("main", "hi", conv=thread(runtime, 1))
        state = runtime.health.snapshot()["process_start:main"]
        assert state["ok"] is False and "claude not found" in state["error"]
        await runtime.run_turn("main", "hi", conv=thread(runtime, 1))
    assert runtime.health.snapshot()["process_start:main"]["ok"] is True


def test_a_failed_archive_write_reaches_health(runtime: AgentRuntime, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed")

    record = runtime.store.messages.record
    monkeypatch.setattr(runtime.store.messages, "record", broken)
    assert runtime.record("main", thread(runtime, 1), "chat", "user", "hi") is None  # never raises
    state = runtime.health.snapshot()["archive_write:main"]
    assert state["ok"] is False and "malformed" in state["error"]
    monkeypatch.setattr(runtime.store.messages, "record", record)
    assert runtime.record("main", thread(runtime, 1), "chat", "user", "hi") is not None
    assert runtime.health.snapshot()["archive_write:main"]["ok"] is True


# --- The pool: cap, queue and eviction ---


def _gated_build(gates: dict[str, asyncio.Event], order: list[str]) -> Callable[..., _FakeProcess]:
    """Fake processes whose turn on content *c* waits for ``gates[c]`` (if any); runs are logged in *order*."""

    class Gated(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> str:
            order.append(content)
            if content in gates:
                await gates[content].wait()
            return TurnResult(f"reply to {content}")

    def build(**kwargs: Any) -> _FakeProcess:
        process = Gated(kwargs.get("model_override"))
        _FakeProcess.made.append(process)
        return process

    return build


@pytest.mark.asyncio
async def test_a_full_pool_queues_by_priority(runtime: AgentRuntime) -> None:
    """Review focus 2: with the cap of 4 mid-turn, a fifth conversation's turn
    queues and runs once one ends, and a chat turn goes ahead of a queued
    schedule firing."""
    assert runtime.max_processes == 4
    busy = {f"busy {n}": asyncio.Event() for n in range(4)}
    order: list[str] = []
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_gated_build(busy, order)):
        running = [
            asyncio.create_task(runtime.run_turn("main", content, conv=thread(runtime, n)))
            for n, content in enumerate(busy)
        ]
        await asyncio.sleep(0.01)
        firing = runtime.new_conversation("main", "schedule")
        scheduled = asyncio.create_task(runtime.run_turn("main", "firing", conv=firing, kind="schedule"))
        await asyncio.sleep(0.01)
        chat = asyncio.create_task(runtime.run_turn("journalist", "chat", conv=thread(runtime, 9, "journalist"), kind="chat"))
        await asyncio.sleep(0.01)
        assert order == list(busy) and runtime.queued() == 2
        assert runtime.store.conversations.get(firing).state == "queued"
        assert len(runtime.live()) == 4

        busy["busy 0"].set()
        assert await chat == TurnResult("reply to chat")
        assert _FakeProcess.made[0].stops == [True], "the least recently used idle process made room"
        assert await scheduled == TurnResult("reply to firing")
        assert order == [*busy, "chat", "firing"], "the chat turn went first"
        assert len(runtime.live()) == 4
        for gate in busy.values():
            gate.set()
        await asyncio.gather(*running)
    assert runtime.queued() == 0
    assert runtime.store.conversations.get(firing).state == "idle"


@pytest.mark.asyncio
async def test_only_an_idle_process_is_evicted(runtime: AgentRuntime) -> None:
    gates = {"busy": asyncio.Event()}
    order: list[str] = []
    runtime.max_processes = 2
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_gated_build(gates, order)):
        await runtime.run_turn("main", "first", conv=thread(runtime, 1))
        busy = asyncio.create_task(runtime.run_turn("main", "busy", conv=thread(runtime, 2)))
        await asyncio.sleep(0.01)
        waiting = asyncio.create_task(runtime.run_turn("main", "waits", conv=thread(runtime, 3)))
        await asyncio.sleep(0.01)
        # Thread 1's idle process was evicted for thread 3; thread 2 is mid-turn.
        assert await waiting == TurnResult("reply to waits")
        assert _FakeProcess.made[0].stops == [True] and _FakeProcess.made[1].stops == []
        gates["busy"].set()
        await busy
        # Thread 2 has its process: its next turn needs no slot.
        assert await runtime.run_turn("main", "again", conv=thread(runtime, 2)) == TurnResult("reply to again")
    assert len(_FakeProcess.made) == 3


@pytest.mark.asyncio
async def test_a_message_for_a_conversation_being_evicted_resumes_its_session(runtime: AgentRuntime) -> None:
    """Review focus 5: the turn waits for the old process to stop, then starts
    a new one on the same session; the turn runs once."""
    runtime.max_processes = 1
    stopping = asyncio.Event()
    order: list[str] = []
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_gated_build({}, order)):
        await runtime.run_turn("main", "a1", conv=thread(runtime, 1))
        old = _FakeProcess.made[0]
        real_stop = old.stop

        async def slow_stop(run_hooks: bool = True) -> None:
            await stopping.wait()
            order.append("old stopped")
            await real_stop(run_hooks)

        old.stop = slow_stop
        other = asyncio.create_task(runtime.run_turn("main", "b1", conv=thread(runtime, 2)))
        await asyncio.sleep(0.01)
        assert runtime.process_of(thread(runtime, 1)) is None, "evicted, still stopping"
        again = asyncio.create_task(runtime.run_turn("main", "a2", conv=thread(runtime, 1)))
        await asyncio.sleep(0.01)
        assert order == ["a1"], "neither starts before the old process has stopped"
        stopping.set()
        assert await other == TurnResult("reply to b1")
        assert await again == TurnResult("reply to a2")
    first, second, third = _FakeProcess.made
    assert order == ["a1", "old stopped", "b1", "a2"]
    assert third.starts == [(first.session_id, True)]
    assert runtime.store.sessions.current_id(thread(runtime, 1)) == first.session_id
    turns = runtime.store.turns.for_conversation(thread(runtime, 1))
    assert [t["state"] for t in turns] == ["replied", "replied"]


@pytest.mark.asyncio
async def test_a_message_for_a_conversation_whose_process_is_stopping_waits_for_it(runtime: AgentRuntime) -> None:
    """Review focus 5, the idle stop: one session never has two processes."""
    stopping = asyncio.Event()
    order: list[str] = []
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_gated_build({}, order)):
        await runtime.run_turn("main", "a1", conv=thread(runtime, 1))
        old = _FakeProcess.made[0]
        real_stop = old.stop

        async def slow_stop(run_hooks: bool = True) -> None:
            await stopping.wait()
            order.append("old stopped")
            await real_stop(run_hooks)

        old.stop = slow_stop
        stop = asyncio.create_task(runtime._stop_slot(runtime._slots[thread(runtime, 1)]))
        await asyncio.sleep(0)
        again = asyncio.create_task(runtime.run_turn("main", "a2", conv=thread(runtime, 1)))
        await asyncio.sleep(0.01)
        assert order == ["a1"]
        stopping.set()
        await stop
        assert await again == TurnResult("reply to a2")
    assert order == ["a1", "old stopped", "a2"]
    assert _FakeProcess.made[1].starts == [(_FakeProcess.made[0].session_id, True)]


@pytest.mark.asyncio
async def test_conversation_state_follows_its_turns(runtime: AgentRuntime) -> None:
    gates = {"slow": asyncio.Event()}
    seen: list[str] = []
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_gated_build(gates, [])):
        turn = asyncio.create_task(runtime.run_turn(
            "main", "slow", conv=thread(runtime, 1),
            on_start=lambda: seen.append(runtime.store.conversations.get(thread(runtime, 1)).state),
        ))
        await asyncio.sleep(0.01)
        assert runtime.store.conversations.get(thread(runtime, 1)).state == "running"
        gates["slow"].set()
        await turn
    assert seen == ["running"]
    assert runtime.store.conversations.get(thread(runtime, 1)).state == "idle"


@pytest.mark.asyncio
async def test_would_wait_only_when_no_slot_could_be_had(runtime: AgentRuntime) -> None:
    runtime.max_processes = 1
    busy = _live_process(busy=True)
    assert not runtime.would_wait(thread(runtime, 1)), "a free slot"
    slot = place(runtime, thread(runtime, 1), busy, running="chat")
    assert not runtime.would_wait(thread(runtime, 1)), "its own process"
    assert runtime.would_wait(thread(runtime, 2)), "the only process is mid-turn"
    slot.running, busy.busy = None, False
    assert not runtime.would_wait(thread(runtime, 2)), "an idle process to evict"


# --- Stop ---


class _Interruptible(_FakeProcess):
    """A fake whose turn waits until it is interrupted (or, with ``deaf``, forever), then returns."""

    deaf = False

    def __init__(self, model: str | None = None, cwd: Path | None = None) -> None:
        super().__init__(model, cwd)
        self.interrupted = asyncio.Event()
        self.gate = asyncio.Event()
        self.in_turn = False

    async def send_message(self, content: str, **kwargs: Any) -> str:
        self.in_turn = True
        try:
            waits = [asyncio.ensure_future(self.gate.wait())]
            if not self.deaf:
                waits.append(asyncio.ensure_future(self.interrupted.wait()))
            done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if not self.is_alive:
                raise RuntimeError("Claude process ended unexpectedly")
            return TurnResult("interrupted" if self.interrupted.is_set() else f"reply to {content}")
        finally:
            self.in_turn = False

    async def interrupt(self) -> bool:
        if not self.in_turn:
            return False
        self.interrupted.set()
        return True

    async def stop(self, run_hooks: bool = True) -> None:
        await super().stop(run_hooks)
        self.gate.set()


def _interruptible_build(**kwargs: Any) -> _Interruptible:
    process = _Interruptible(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


@pytest.mark.asyncio
async def test_stop_ends_only_its_conversations_turn(runtime: AgentRuntime) -> None:
    """Review focus 3: the other conversation's turn finishes, and no process
    is stopped (so no stop hook runs and the browser stays open)."""
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        first = asyncio.create_task(runtime.run_turn("main", "a", conv=thread(runtime, 1)))
        second = asyncio.create_task(runtime.run_turn("main", "b", conv=thread(runtime, 2)))
        await asyncio.sleep(0.01)
        one, two = _FakeProcess.made
        assert await runtime.stop_conversation(thread(runtime, 1)) is True
        assert await first == TurnResult("interrupted")
        assert not second.done() and not two.interrupted.is_set()
        two.gate.set()
        assert await second == TurnResult("reply to b")
    assert one.stops == [] and two.stops == []
    assert runtime.process_of(thread(runtime, 1)) is one, "the process and its session stay"
    assert await runtime.stop_conversation(thread(runtime, 1)) is False, "nothing left to stop"


@pytest.mark.asyncio
async def test_stop_kills_only_a_process_that_ignores_the_interrupt(runtime: AgentRuntime, monkeypatch) -> None:
    from claude_assistant.agent_runtime import Stopped
    monkeypatch.setattr("claude_assistant.agent_runtime.STOP_GRACE_S", 0.05)
    _Interruptible.deaf = True
    try:
        with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
            turn = asyncio.create_task(runtime.run_turn("main", "a", conv=thread(runtime, 1)))
            other = asyncio.create_task(runtime.run_turn("main", "b", conv=thread(runtime, 2)))
            await asyncio.sleep(0.01)
            assert await runtime.stop_conversation(thread(runtime, 1)) is True
            with pytest.raises(Stopped):
                await turn
            one, two = _FakeProcess.made
            assert one.stops == [True] and two.stops == [] and not other.done()
            two.gate.set()
            await other
    finally:
        _Interruptible.deaf = False
    turns = runtime.store.turns.for_conversation(thread(runtime, 1))
    assert [t["state"] for t in turns] == ["dropped"]


@pytest.mark.asyncio
async def test_stop_drops_the_conversations_waiting_turns(runtime: AgentRuntime) -> None:
    from claude_assistant.agent_runtime import Stopped
    runtime.max_processes = 1
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        running = asyncio.create_task(runtime.run_turn("main", "a", conv=thread(runtime, 1)))
        await asyncio.sleep(0.01)
        behind = asyncio.create_task(runtime.run_turn("main", "a2", conv=thread(runtime, 1)))
        queued = asyncio.create_task(runtime.run_turn("main", "b", conv=thread(runtime, 2)))
        await asyncio.sleep(0.01)
        assert runtime.is_queued(thread(runtime, 2))
        assert await runtime.stop_conversation(thread(runtime, 2)) is True
        with pytest.raises(Stopped):
            await queued
        assert runtime.queued() == 0 and not running.done()
        assert await runtime.stop_conversation(thread(runtime, 1)) is True
        assert await running == TurnResult("interrupted")
        with pytest.raises(Stopped):
            await behind
    assert len(_FakeProcess.made) == 1
    # A turn after the stop runs as usual.
    _FakeProcess.made[0].interrupted.clear()
    _FakeProcess.made[0].gate.set()
    assert await runtime.run_turn("main", "later", conv=thread(runtime, 1)) == TurnResult("reply to later")


@pytest.mark.asyncio
async def test_send_now_interrupts_the_running_turn_and_runs_the_waiting_one(runtime: AgentRuntime) -> None:
    """2.37: a chat turn queued behind the running one (an ACP backend takes no steers) counts as waiting; Send now
    interrupts the running turn and, unlike Stop, the waiting one runs next."""
    conv = thread(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        running = asyncio.create_task(runtime.run_turn("main", "a", conv=conv, kind="chat"))
        await asyncio.sleep(0.01)
        assert runtime.store.conversations.get(conv).waiting == 0
        assert await runtime.send_now(conv) is False, "nothing waits"
        behind = asyncio.create_task(runtime.run_turn("main", "b", conv=conv, kind="chat"))
        await asyncio.sleep(0.01)
        assert runtime.store.conversations.get(conv).waiting == 1
        assert await runtime.send_now(conv) is True
        assert await running == TurnResult("interrupted")
        process = _FakeProcess.made[0]
        process.interrupted.clear()
        process.gate.set()
        assert await behind == TurnResult("reply to b")
    assert runtime.store.conversations.get(conv).waiting == 0
    assert len(_FakeProcess.made) == 1, "the process and its session stay"


@pytest.mark.asyncio
async def test_waiting_counts_the_steers_a_process_has_not_taken_in(runtime: AgentRuntime) -> None:
    """The Claude CLI's steered messages wait until it echoes them: the process tells ``on_steers``."""
    conv = thread(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        running = asyncio.create_task(runtime.run_turn("main", "a", conv=conv, kind="chat"))
        await asyncio.sleep(0.01)
        process = _FakeProcess.made[0]
        process.steers_waiting = 2
        process.on_steers()
        assert runtime.store.conversations.get(conv).waiting == 2
        process.steers_waiting = 0
        process.on_steers()
        assert runtime.store.conversations.get(conv).waiting == 0
        process.gate.set()
        await running


@pytest.mark.asyncio
async def test_stop_while_the_process_starts_never_runs_the_turn(runtime: AgentRuntime) -> None:
    from claude_assistant.agent_runtime import Stopped
    starting = asyncio.Event()
    release = asyncio.Event()

    class Slow(_FakeProcess):
        async def start(self, session_id=None, run_hooks=True):
            starting.set()
            await release.wait()
            await super().start(session_id, run_hooks)

    process = Slow()
    with patch("claude_assistant.process_builder.build_agent_process", return_value=process):
        turn = asyncio.create_task(runtime.run_turn("main", "a", conv=thread(runtime, 1)))
        await starting.wait()
        stop = asyncio.create_task(runtime.stop_conversation(thread(runtime, 1)))
        await asyncio.sleep(0.01)
        release.set()
        assert await stop is True
        with pytest.raises(Stopped):
            await turn
    assert process.stops == [True] and runtime.live() == []


@pytest.mark.asyncio
async def test_stop_agent_stops_each_running_conversation_of_the_agent(runtime: AgentRuntime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        turns = [
            asyncio.create_task(runtime.run_turn(agent, "x", conv=thread(runtime, n, agent)))
            for n, agent in ((1, "main"), (2, "main"), (3, "journalist"))
        ]
        await asyncio.sleep(0.01)
        assert sorted(await runtime.stop_agent("main")) == sorted([thread(runtime, 1), thread(runtime, 2)])
        assert await turns[0] == TurnResult("interrupted") and await turns[1] == TurnResult("interrupted")
        assert not turns[2].done()
        _FakeProcess.made[2].gate.set()
        await turns[2]


@pytest.mark.asyncio
async def test_each_process_is_built_for_its_conversation(runtime: AgentRuntime) -> None:
    built: list[dict] = []

    def build(**kwargs: Any) -> _FakeProcess:
        built.append(kwargs)
        return _fake_build(**kwargs)

    runtime.builder.mcp_port = 9411
    runtime.builder.harness = harness_of(default_features(runtime.config))  # as ClaubCore sets it
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
        await runtime.run_turn("main", "a", conv=thread(runtime, 1))
        await runtime.run_turn("main", "b", conv=thread(runtime, 2))
    for kwargs, conv in zip(built, (thread(runtime, 1), thread(runtime, 2))):
        assert kwargs["conversation_id"] == conv and kwargs["topic_id"] == runtime.topic_id("main")
        memory = kwargs["harness_mcp"]["mcpServers"]["memory"]
        assert memory["url"] == "http://127.0.0.1:9411/memory/mcp"
        assert memory["headers"] == runtime.builder.harness_auth.headers("main", conv)
        assert memory["headers"]["Authorization"] == f"Bearer {runtime.builder.harness_auth.token('main', conv)}"
    voice = runtime.builder.build_voice_process("main", thread(runtime, 3))
    assert voice.conversation_id == thread(runtime, 3)
    assert voice.harness_mcp["mcpServers"]["voice"]["headers"]["X-Claub-Conversation"] == thread(runtime, 3)


@pytest.mark.asyncio
async def test_the_browser_lease_is_released_at_turn_end_and_process_stop(runtime: AgentRuntime) -> None:
    released: list[tuple[str, str]] = []
    runtime.on_released = lambda agent, conv: released.append((agent, conv))
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "a", conv=thread(runtime, 1))
        assert released == [("main", thread(runtime, 1))]
        await runtime._stop_slot(runtime._slots[thread(runtime, 1)])
    assert released == [("main", thread(runtime, 1))] * 2


@pytest.mark.asyncio
async def test_the_browser_profile_follows_the_topic(runtime: AgentRuntime) -> None:
    """The label by default (logins stay where they are); a child topic may use another one."""
    assert runtime.builder.build_process("main", thread(runtime, 1))._env()["CLAUB_BROWSER_PROFILE"] == "main"
    child = runtime.store.topics.create_child(runtime.topic_id("main"), "Shopping", actor="admin")
    runtime.store.topics.set_setting(child.id, "browser_profile", "shopping", actor="admin")
    conv = runtime.store.conversations.create(child.id, "chat").id
    process = runtime.builder.build_process("main", conv)
    assert process._env()["CLAUB_BROWSER_PROFILE"] == "shopping"
    assert process._env()["CLAUB_AGENT_NAME"] == "main"
    released: list[tuple[str, str]] = []
    runtime.on_released = lambda profile, c: released.append((profile, c))
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "a", conv=conv)
    assert released == [("shopping", conv)]


def test_priority_follows_the_kind() -> None:
    from claude_assistant.agent_runtime import priority_for
    assert [priority_for(k) for k in ("chat", "quick", "voice", None, "schedule", "heartbeat", "memory")] == [
        "chat", "chat", "chat", "chat", "scheduled", "scheduled", "background",
    ]


# --- Ported from test_backend_routing.py (logic that outlived Codex) ---


@pytest.mark.asyncio
async def test_failed_fresh_start_frees_its_slot(runtime: AgentRuntime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process") as factory:
        factory.return_value.start = AsyncMock(side_effect=RuntimeError("startup failed"))
        with pytest.raises(RuntimeError, match="startup failed"):
            await runtime.run_turn("main", "hi", conv=thread(runtime, 1))
    assert not runtime._slots and runtime.live() == []
    assert runtime.store.conversations.get(thread(runtime, 1)).state == "idle"


@pytest.mark.asyncio
@pytest.mark.parametrize("error_name", ["AuthenticationError", "ConfigurationError"])
async def test_auth_and_configuration_failures_are_not_retried_and_keep_resume_state(
    runtime: AgentRuntime, error_name: str,
) -> None:
    from claude_assistant import claude_process
    error_type = getattr(claude_process, error_name)
    conversation = thread(runtime, 1)
    runtime.store.sessions.set(conversation, "session-1")
    runtime.models.set_conversation_model(conversation, "opus")
    with patch("claude_assistant.process_builder.build_agent_process") as factory:
        factory.return_value.start = AsyncMock(side_effect=error_type("login or configuration required"))
        with pytest.raises(error_type):
            await runtime._start_agent("main", conversation)
        factory.return_value.start.assert_awaited_once()
    assert runtime.store.sessions.current_id(conversation) == "session-1"
    assert runtime.models.conversation_model(conversation) == "opus"
    assert not runtime._slots


def test_claude_auth_message_names_no_container_or_variable(runtime: AgentRuntime) -> None:
    message = authentication_message()
    assert "claude auth status" in message and "restart Claub" in message
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in message and "container" not in message


def test_the_debug_cli_runs_no_hooks_as_conversation_debug(tmp_path, monkeypatch) -> None:
    from claude_assistant import debug_agent
    config = AssistantConfig(on_stop=["echo stop"], on_start=["echo start"])
    monkeypatch.setattr(debug_agent, "_resolve_paths", lambda: (tmp_path, tmp_path / "config"))
    monkeypatch.setattr(debug_agent, "load_config", lambda path: config)
    bot = Store.open(tmp_path / "data" / "claub.sqlite3")  # the bot's first start made the topics
    _runtime(config, tmp_path, bot)
    bot.close()
    process = debug_agent._build_process("main")
    assert process.on_start_hooks == [] and process.on_stop_hooks == []
    assert process.conversation_id == "debug" and process._env()["CLAUB_CONVERSATION_ID"] == "debug"
    assert process.harness_mcp["mcpServers"]["memory"]["headers"]["X-Claub-Conversation"] == "debug"

# --- Races found in review (each was a proof test asserting the defect) ---


class _Racy:
    """A fake whose start, stop and send can each be held on a gate; a send fails if its process stops."""

    made: list["_Racy"] = []
    start_gate: asyncio.Event | None = None  # for the next processes built

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        self.is_alive = False; self.busy = False; self.session_id = None; self.context_pct = None
        self.model = None; self.reap_threshold = 3600.0; self.background = []; self.steers_waiting = 0
        self.start_gate = _Racy.start_gate; self.stop_gate = None; self.send_gate = None
        self.fail_next = False
        self.starts: list = []; self.stops = 0; self.sent: list[str] = []
        self._stopped: asyncio.Event | None = None

    async def start(self, session_id=None, run_hooks=True):
        self.starts.append(session_id)
        if self.start_gate:
            await self.start_gate.wait()
        self.is_alive = True; self.session_id = session_id or f"s{id(self)}"
        self._stopped = asyncio.Event()

    async def stop(self, run_hooks=True):
        self.stops += 1
        if self.stop_gate:
            await self.stop_gate.wait()
        self.is_alive = False
        if self._stopped:
            self._stopped.set()

    async def wait_until_idle(self):
        pass

    async def interrupt(self):
        return False

    async def send_message(self, content, **kw):
        self.sent.append(content)
        if self.fail_next:
            self.fail_next = False; self.is_alive = False
            raise RuntimeError("died")
        self.busy = True
        try:
            gate = self.send_gate
            if gate is not None:
                waits = {asyncio.ensure_future(gate.wait()), asyncio.ensure_future(self._stopped.wait())}
                _, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
                if not gate.is_set():
                    raise RuntimeError("process stopped mid-turn")
            return TurnResult(f"reply to {content}")
        finally:
            self.busy = False


def _racy_build(**kwargs: Any) -> _Racy:
    process = _Racy(kwargs["cwd"])
    _Racy.made.append(process)
    return process


@pytest.fixture
def racy(runtime: AgentRuntime) -> Iterator[AgentRuntime]:
    _Racy.made, _Racy.start_gate = [], None
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_racy_build):
        yield runtime


@pytest.mark.asyncio
async def test_the_reaper_leaves_a_turn_that_started_while_it_stopped_another(racy: AgentRuntime) -> None:
    """M1: both past their deadline in one pass; a turn starts on B while the reaper waits on A's stop."""
    import time
    runtime = racy
    a, b = thread(runtime, 1), thread(runtime, 2)
    await runtime.run_turn("main", "x", conv=a)
    await runtime.run_turn("main", "y", conv=b)
    pa, pb = _Racy.made
    runtime._slots[a].idle_deadline = runtime._slots[b].idle_deadline = time.monotonic() - 1
    pa.stop_gate = asyncio.Event()  # stopping A takes a while (SIGTERM grace, hooks)
    pb.send_gate = asyncio.Event()
    real = asyncio.sleep
    ticks = 0

    async def sleep(delay):
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError
        await real(0)

    with patch.object(asyncio, "sleep", sleep):  # only the reaper sleeps through asyncio.sleep here
        reaper = asyncio.ensure_future(runtime.reap_idle())
        await real(0.01)  # the reaper waits on A's stop
        turn = asyncio.ensure_future(runtime.run_turn("main", "user msg", conv=b))
        await real(0.01)
        assert runtime.is_running(b)
        pa.stop_gate.set()
        await asyncio.wait_for(reaper, 1)
    pb.send_gate.set()
    assert await turn == TurnResult("reply to user msg")
    assert pb.stops == 0 and runtime.process_of(b) is pb and pa.stops == 1

@pytest.mark.asyncio
async def test_a_clear_while_the_process_starts_drops_the_turn_and_its_process(racy: AgentRuntime) -> None:
    """M2: the cleared message does not run, and no process outlives it outside the pool."""
    from claude_assistant.agent_runtime import Cleared
    runtime = racy
    a = thread(runtime, 1)
    _Racy.start_gate = asyncio.Event()
    first = asyncio.ensure_future(runtime.run_turn("main", "hello", conv=a, clear_count=runtime.clear_count(a)))
    await asyncio.sleep(0.01)
    p = _Racy.made[0]
    assert p.starts and not p.is_alive
    gate, _Racy.start_gate = _Racy.start_gate, None
    await runtime.clear_conversation("main", a)
    gate.set()
    with pytest.raises(Cleared):
        await first
    assert not p.is_alive and p.sent == []
    assert await runtime.run_turn("main", "after clear", conv=a) == TurnResult("reply to after clear")
    assert [q for q in _Racy.made if q.is_alive] == [runtime.process_of(a)]
    await runtime.stop_all()
    assert not any(q.is_alive for q in _Racy.made)


@pytest.mark.asyncio
async def test_a_stop_during_the_retry_start_ends_the_turn_and_its_new_process(racy: AgentRuntime) -> None:
    """M2: Stop while _restart starts a new process after the old one died mid-turn."""
    from claude_assistant.agent_runtime import Stopped
    runtime = racy
    a = thread(runtime, 1)
    await runtime.run_turn("main", "x", conv=a)
    _Racy.made[0].fail_next = True
    original = runtime._start_agent
    gate = asyncio.Event()

    async def slow_start(name, conv, **_):
        await gate.wait()
        return await original(name, conv)

    runtime._start_agent = slow_start
    turn = asyncio.ensure_future(runtime.run_turn("main", "y", conv=a))
    await asyncio.sleep(0.01)
    stopper = asyncio.ensure_future(runtime.stop_conversation(a))
    await asyncio.sleep(0.01)
    gate.set()
    assert await stopper is True
    with pytest.raises(Stopped):
        await turn
    retried = _Racy.made[1]
    assert not retried.is_alive and retried.sent == []
    assert not any(q.is_alive for q in _Racy.made) and runtime.live() == []

@pytest.mark.asyncio
async def test_a_compaction_that_cannot_run_at_once_is_skipped_and_never_blocks_chat(racy: AgentRuntime) -> None:
    """S1: with another background turn running, the compaction is skipped; chat runs at once."""
    import time
    from claude_assistant.idle_compaction import IdleConversation
    runtime = racy
    a, other = thread(runtime, 1), runtime.new_conversation("main", "memory")
    await runtime.run_turn("main", "x", conv=a)
    pa = _Racy.made[0]
    session = runtime.store.sessions.current_id(a)
    await runtime.run_turn("main", "warm", conv=other, kind="memory")
    tidy_gate = asyncio.Event()
    _Racy.made[1].send_gate = tidy_gate
    tidy = asyncio.ensure_future(runtime.run_turn("main", "tidy", conv=other, kind="memory"))
    await asyncio.sleep(0.01)
    assert runtime._background_running() == 1
    runtime._idle_convs.pop(a, None)
    idle = IdleConversation("main", session, 60.0, time.monotonic())
    assert await asyncio.wait_for(runtime.compact_idle(a, idle), 1) is None
    assert not runtime.is_queued(a) and not runtime._conv_lock(a).locked()
    assert await asyncio.wait_for(runtime.run_turn("main", "user is back", conv=a), 1) == TurnResult("reply to user is back")
    assert pa.sent == ["x", "user is back"]
    tidy_gate.set()
    await tidy


@pytest.mark.asyncio
async def test_a_stopped_compaction_is_not_a_failure(racy: AgentRuntime) -> None:
    """Note N2: Stop of a running compaction ends it quietly, not as idle_compaction failing."""
    import time
    from claude_assistant.idle_compaction import IdleConversation
    runtime = racy
    a = thread(runtime, 1)
    await runtime.run_turn("main", "x", conv=a)
    process = _Racy.made[0]
    process.send_gate = asyncio.Event()
    runtime._idle_convs.pop(a, None)
    idle = IdleConversation("main", runtime.store.sessions.current_id(a), 60.0, time.monotonic())
    compaction = asyncio.ensure_future(runtime.compact_idle(a, idle))
    await asyncio.sleep(0.01)
    with patch.object(runtime, "health") as health:
        runtime._slots[a].stopped = True
        await runtime._stop_slot(runtime._slots[a])
        assert await compaction is None
    health.fail.assert_not_called()

@pytest.mark.asyncio
async def test_would_wait_ignores_a_background_turn_held_by_its_sub_cap(runtime: AgentRuntime) -> None:
    """Note N3: a chat turn with room is not reported queued behind a background waiter."""
    from claude_assistant.agent_runtime import _Waiter
    place(runtime, thread(runtime, 1), _live_process(busy=True), running="background")
    runtime._waiting.append(_Waiter(thread(runtime, 2), "main", "background", 0,
                                    asyncio.get_running_loop().create_future()))
    assert not runtime.would_wait(thread(runtime, 3))
    runtime._waiting.append(_Waiter(thread(runtime, 4), "main", "scheduled", 1,
                                    asyncio.get_running_loop().create_future()))
    assert runtime.would_wait(thread(runtime, 3))



def test_the_debug_cli_never_migrates_or_makes_topics(tmp_path, monkeypatch, capsys) -> None:
    """Review S6: on an older database it stops and says to start the bot first; an unknown label is refused."""
    from claude_assistant import debug_agent
    from claude_assistant.store import Database
    from claude_assistant.store.schema import BASE_VERSION, MIGRATIONS
    monkeypatch.setattr(debug_agent, "_resolve_paths", lambda: (tmp_path, tmp_path / "config"))
    monkeypatch.setattr(debug_agent, "load_config", lambda path: AssistantConfig())
    db_path = tmp_path / "data" / "claub.sqlite3"
    db = Database(db_path)
    db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    db.close()
    with pytest.raises(SystemExit):
        debug_agent._build_process("main")
    assert "start the bot on this image first" in capsys.readouterr().err
    db = sqlite3.connect(db_path)
    assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
    db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(BASE_VERSION + len(MIGRATIONS)),))  # as the bot left it; no topic is labelled main
    db.commit()
    db.close()
    with pytest.raises(SystemExit):
        debug_agent._build_process("main")
    assert "unknown agent 'main'" in capsys.readouterr().err
    store = Store.open(db_path)
    try:
        assert store.db.one("SELECT count(*) FROM topics WHERE agent IS NOT NULL")[0] == 0
    finally:
        store.close()


@pytest.mark.asyncio
async def test_a_process_that_ended_by_itself_leaves_no_private_files(runtime, monkeypatch, tmp_path) -> None:
    """Review S10: its MCP file (granted secrets) goes when the supervisor finds it dead, as at stop and kill."""
    from claude_assistant.claude_process import AgentProcess
    process = AgentProcess(workspace=tmp_path, config_dir=tmp_path)
    secret = process._write_private("granted", ".json", '{"TOKEN": "s3cret"}')
    process._process = MagicMock(returncode=1)  # it exited
    place(runtime, thread(runtime, 1), process)
    monkeypatch.setattr(asyncio, "sleep", _ticks(1))
    await runtime.supervise(AsyncMock())
    assert not secret.exists()
    killed = AgentProcess(workspace=tmp_path, config_dir=tmp_path)
    other = killed._write_private("granted", ".json", "{}")
    killed._process = MagicMock(returncode=None, wait=AsyncMock(side_effect=asyncio.TimeoutError))
    await killed.stop(run_hooks=False)
    assert not other.exists() and killed._process.kill.called


def test_the_bot_removes_config_snapshots_left_by_earlier_runs(tmp_path) -> None:
    """Review S10: a crash leaves /tmp/claub-config-*; the next start clears them, and nothing else."""
    from claude_assistant.main import remove_stale_snapshots
    old = tmp_path / "claub-config-abc123"
    old.mkdir()
    (old / "granted-main-x.json").write_text("secret")
    keep = tmp_path / "something-else"
    keep.mkdir()
    assert remove_stale_snapshots(tmp_path) == 1
    assert not old.exists() and keep.exists()


def test_labels_are_the_open_top_level_topics(tmp_path, store) -> None:
    layout = make_topics(store, tmp_path, ("research", "trips"))
    runtime = AgentRuntime(config=AssistantConfig(), store=store, config_dir=None, mcp_config=None, all_skills=[],
                           layout=layout)
    assert runtime.labels() == ["research", "trips"]  # the root takes no conversations: no inbox
    assert "main" not in runtime.known and "inbox" not in runtime.known
    store.db.execute("UPDATE topics SET state='closed' WHERE agent='trips'")
    assert runtime.labels() == ["research"]


def test_compact_pct_inherits_down_the_tree(tmp_path, store) -> None:
    runtime = _runtime(AssistantConfig(compact_pct=90), tmp_path, store)
    topics = runtime.store.topics
    topics.set_setting(topics.id_of("main"), "compact_pct", 70, actor="test")
    child = topics.create_child(topics.id_of("main"), "Trips", actor="test")
    conv = runtime.new_conversation("main", "chat", topic_id=child.id)
    assert runtime.settings_for("main", conv).compact_pct == 70
    assert runtime.builder.build_process("main", conv).compact_pct == 70
    topics.set_setting(child.id, "compact_pct", 40, actor="test")
    assert runtime.builder.build_process("main", conv).compact_pct == 40


@pytest.mark.asyncio
async def test_the_archive_keeps_narration_when_the_reply_had_scratch(runtime: AgentRuntime) -> None:
    process = _FakeProcess()
    process.send_message = AsyncMock(return_value=TurnResult(
        "The answer.", reply="The answer.", narration=("Let me look.",)))
    with patch("claude_assistant.process_builder.build_agent_process", return_value=process):
        conversation = thread(runtime, 778)
        await runtime.run_turn("main", "q", conv=conversation, kind="chat")
    assert [m.said for m in runtime.store.messages.said_in(conversation)] == ["q", "Let me look.\n\nThe answer."]


# --- A stale --resume (exited before init) restarts fresh with a recap ---


def _resume_failing_factory(runtime: AgentRuntime, built: list[dict]) -> Callable[..., Any]:
    """A process factory whose first process fails its resume; records each build's session and context."""
    from claude_assistant.claude_process import ResumeFailed

    class _Failing(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
            raise ResumeFailed("Claude process ended before it started: the session could not be resumed")

    def factory(agent, conv, *, voice, debug, call_context):
        built.append({"session": runtime.store.sessions.current_id(conv), "context": call_context})
        process = (_Failing if not built[:-1] else _FakeProcess)()
        _FakeProcess.made.append(process)
        return process

    return factory


@pytest.mark.asyncio
async def test_a_failed_resume_clears_the_session_and_restarts_with_a_recap(runtime: AgentRuntime) -> None:
    from claude_assistant.call_transcript import RECAP_HEADING
    conv = thread(runtime, 1)
    runtime.store.messages.record(conv, "user", "chat", shown="Book Rome?", said="Book Rome?")
    runtime.store.sessions.set(conv, "stale", str(runtime.layout.workspace_dir))
    built: list[dict] = []
    runtime.builder.process_factory = _resume_failing_factory(runtime, built)
    result = await runtime.run_turn("main", "hello", conv=conv)
    assert result == TurnResult("reply to hello")
    assert built[0] == {"session": "stale", "context": ""}
    assert built[1]["session"] is None
    assert built[1]["context"].startswith(RECAP_HEADING) and "Book Rome?" in built[1]["context"]
    assert _FakeProcess.made[1].starts == [(None, True)]


@pytest.mark.asyncio
async def test_a_failed_resume_with_nothing_shown_starts_without_a_recap(runtime: AgentRuntime) -> None:
    """Review Focus 4: no empty recap block."""
    conv = thread(runtime, 1)
    runtime.store.sessions.set(conv, "stale", str(runtime.layout.workspace_dir))
    built: list[dict] = []
    runtime.builder.process_factory = _resume_failing_factory(runtime, built)
    assert await runtime.run_turn("main", "hello", conv=conv) == TurnResult("reply to hello")
    assert built[1] == {"session": None, "context": ""}


@pytest.mark.asyncio
async def test_a_context_overflow_clears_the_session_and_restarts_with_a_recap(runtime: AgentRuntime) -> None:
    from claude_assistant.call_transcript import RECAP_HEADING
    from claude_assistant.claude_process import ContextOverflow

    conv = thread(runtime, 2)
    runtime.store.messages.record(conv, "user", "chat", shown="Original goal", said="Original goal")
    runtime.store.sessions.set(conv, "full-sess", str(runtime.layout.workspace_dir))
    built: list[dict] = []

    class _Overflowing(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
            raise ContextOverflow("Claude context overflow: Prompt is too long")

    def factory(agent, c, *, voice, debug, call_context):
        built.append({"session": runtime.store.sessions.current_id(c), "context": call_context})
        proc = (_Overflowing if not built[:-1] else _FakeProcess)()
        _FakeProcess.made.append(proc)
        return proc

    runtime.builder.process_factory = factory
    result = await runtime.run_turn("main", "next step", conv=conv)
    assert result == TurnResult("reply to next step")
    assert built[0] == {"session": "full-sess", "context": ""}
    assert built[1]["session"] is None
    assert built[1]["context"].startswith(RECAP_HEADING) and "Original goal" in built[1]["context"]
    assert _FakeProcess.made[1].starts == [(None, True)]


# --- The starting directory ---


def test_start_dir_resolution_order(tmp_path, store) -> None:
    """The session's directory, then the conversation's, the topic's, the instance default, the workspace."""
    dirs = {name: tmp_path / name for name in ("default", "topic", "conversation", "session")}
    for path in dirs.values():
        path.mkdir()
    runtime = _runtime(AssistantConfig(), tmp_path, store)
    conv = runtime.new_conversation("main", "chat")
    assert runtime.builder.start_dir("main", conv) == runtime.layout.workspace_dir
    runtime = _runtime(AssistantConfig(default_dir=str(dirs["default"])), tmp_path, store)
    assert runtime.builder.start_dir("main", conv) == dirs["default"]
    store.topics.set_setting(store.topics.id_of("main"), "start_dir", str(dirs["topic"]), actor="test")
    assert runtime.builder.start_dir("main", conv) == dirs["topic"]
    own = store.conversations.create(store.topics.id_of("main"), "chat", start_dir=str(dirs["conversation"])).id
    assert runtime.builder.start_dir("main", own) == dirs["conversation"]
    store.sessions.set(own, "s1", str(dirs["session"]))
    assert runtime.builder.start_dir("main", own) == dirs["session"]
    assert runtime.builder.build_process("main", own).cwd == dirs["session"]


@pytest.mark.asyncio
async def test_the_session_records_the_process_directory(tmp_path, store) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runtime = _runtime(AssistantConfig(default_dir=str(repo)), tmp_path, store)
    _FakeProcess.made = []
    conv = thread(runtime, 7)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "hi", conv=conv)
    assert _FakeProcess.made[0].cwd == repo
    assert store.sessions.current(conv).cwd == str(repo)
    runtime.archives.close()


@pytest.mark.asyncio
async def test_a_conversation_keeps_its_sessions_directory_after_the_topic_changes(runtime: AgentRuntime) -> None:
    """Review Focus 2: Claude Code keeps sessions per directory, so a resume must run where the session was made."""
    first, second = runtime.layout.home / "first", runtime.layout.home / "second"
    first.mkdir()
    second.mkdir()
    topics = runtime.store.topics
    topics.set_setting(topics.id_of("main"), "start_dir", str(first), actor="test")
    conv = thread(runtime, 8)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "one", conv=conv)
        topics.set_setting(topics.id_of("main"), "start_dir", str(second), actor="test")
        _FakeProcess.made[0].is_alive = False  # it went away: the next turn starts a process that resumes
        await runtime.run_turn("main", "two", conv=conv)
        fresh = thread(runtime, 9)
        await runtime.run_turn("main", "three", conv=fresh)
    assert [p.cwd for p in _FakeProcess.made] == [first, first, second]
    assert _FakeProcess.made[1].starts == [(_FakeProcess.made[0].session_id, True)]


@pytest.mark.asyncio
async def test_a_missing_start_dir_fails_the_turn_and_keeps_the_session(runtime: AgentRuntime) -> None:
    """Review Focus 1: the directory went away after the first turn; the turn says which, the session waits for it."""
    from claude_assistant.claude_process import ConfigurationError
    gone = runtime.layout.home / "gone"
    conv = thread(runtime, 10)
    runtime.store.sessions.set(conv, "session-1", str(gone))
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        with pytest.raises(ConfigurationError, match=f"The starting directory {gone} does not exist"):
            await runtime.run_turn("main", "hi", conv=conv)
    assert runtime.store.sessions.current_id(conv) == "session-1"
    assert not runtime._slots


# --- A turn that times out is not sent again ---


class _Stuck(_FakeProcess):
    """A process whose first turn goes silent (``TurnTimedOut``); ``sent`` records every message it was given."""

    sent: list[str] = []

    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        from claude_assistant.claude_process import TurnTimedOut
        _Stuck.sent.append(content)
        if len(_Stuck.sent) == 1:
            raise TurnTimedOut("Agent main stream silent for 1320s")
        return TurnResult(f"reply to {content}")


def _stuck_build(**kwargs: Any) -> _Stuck:
    process = _Stuck(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


@pytest.mark.asyncio
async def test_a_timed_out_turn_is_not_sent_again_and_the_next_turn_gets_a_fresh_process(runtime) -> None:
    """Its tool calls may already have acted (an email, a deploy): only a dead process's turn is retried."""
    from claude_assistant.claude_process import TurnTimedOut
    _Stuck.sent = []
    conv = thread(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_stuck_build):
        with pytest.raises(TurnTimedOut, match="not sent again"):
            await runtime.run_turn("main", "send the email", conv=conv, kind="chat")
        assert _Stuck.sent == ["send the email"]
        stuck = _FakeProcess.made[0]
        assert stuck.stops == [True] and runtime.process_of(conv) is None
        # Its session is kept, so the next turn resumes it on a fresh process.
        assert runtime.store.sessions.current_id(conv) == stuck.session_id
        assert await runtime.run_turn("main", "next", conv=conv) == TurnResult("reply to next")
    assert _FakeProcess.made[1].starts == [(stuck.session_id, True)]


@pytest.mark.asyncio
async def test_a_process_that_died_under_its_turn_still_gets_the_message_again(runtime) -> None:
    sent: list[str] = []

    class _Dies(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
            sent.append(content)
            if len(sent) == 1:
                self.is_alive = False
                raise RuntimeError("Claude process ended unexpectedly")
            return TurnResult(f"reply to {content}")

    def build(**kwargs: Any) -> _Dies:
        process = _Dies()
        _FakeProcess.made.append(process)
        return process

    with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
        assert await runtime.run_turn("main", "hi", conv=thread(runtime, 1)) == TurnResult("reply to hi")
    assert sent == ["hi", "hi"]


# --- Turns a process begins on its own ---


class _OwnTurns(_FakeProcess):
    """A live process that began a turn on its own; ``read_own_turn`` waits for ``gate``, then returns ``outcome``
    (a TurnResult, or an exception to raise)."""

    def __init__(self) -> None:
        super().__init__()
        self.is_alive = True
        self.session_id = "own-session"
        self.context_pct = 12.0
        self.own_turn_waiting = True
        self.gate = asyncio.Event()
        self.reading = asyncio.Event()
        self.outcome: Any = TurnResult("the task finished", "the task finished")
        self.interrupted = False

    async def read_own_turn(self, on_event=None):
        self.busy = True
        if on_event is not None:
            on_event(Narration("checking the results"))
        self.reading.set()
        try:
            await self.gate.wait()
        finally:
            self.busy = False
        self.own_turn_waiting = False
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def interrupt(self) -> bool:
        self.interrupted = True
        self.outcome = TurnResult("stopped halfway", "stopped halfway")
        self.gate.set()
        return True


def _own_turn_slot(runtime: AgentRuntime, conv: str) -> tuple[_OwnTurns, Any]:
    process = _OwnTurns()
    slot = place(runtime, conv, process)
    slot.idle_deadline = 0.0  # long idle: the reaper would take it
    process.on_turn_begun = functools.partial(runtime._own_turn_begun, slot, process)
    return process, slot


@pytest.mark.asyncio
async def test_a_turn_the_process_began_runs_as_a_turn_of_its_conversation(runtime) -> None:
    import time
    conv = thread(runtime, 1)
    posted: list[tuple] = []

    async def on_unprompted(agent, conv_id, text, message_id):
        posted.append((agent, conv_id, text, message_id))
    runtime.on_unprompted = on_unprompted
    process, slot = _own_turn_slot(runtime, conv)
    process.on_turn_begun()
    assert slot.idle_deadline is None  # not reaped before the read takes the slot
    await asyncio.wait_for(process.reading.wait(), 1)
    assert runtime.is_running(conv) and runtime.store.conversations.get(conv).state == "running"
    assert runtime.idle_past_deadline(time.monotonic() + 10**6) == []
    assert runtime._conv_busy(conv)  # a message meanwhile waits behind it
    process.gate.set()
    await asyncio.gather(*runtime._own_turns)
    assert not runtime.is_running(conv) and runtime.store.conversations.get(conv).state == "idle"
    assert slot.idle_deadline == slot.last_activity + process.reap_threshold  # idle from its end
    assert runtime.store.sessions.current_id(conv) == "own-session"
    assert conv in runtime._idle_convs  # tracked for idle compaction
    said = [m.said for m in runtime.store.messages.said_in(conv)]
    assert said == ["the task finished"]
    assert posted == [("main", conv, "the task finished", posted[0][3])] and posted[0][3] is not None


@pytest.mark.asyncio
async def test_a_turn_the_process_began_is_logged_and_shown_live(runtime) -> None:
    import contextlib
    conv = thread(runtime, 1)
    order: list[str] = []
    events: list = []
    shown: list[tuple] = []

    @contextlib.asynccontextmanager
    async def showing(agent, conv_id, turn):
        shown.append((agent, conv_id, turn, runtime.store.turns.get(turn)["state"]))
        yield events.append
        order.append("shown")

    async def on_unprompted(agent, conv_id, text, message_id):
        order.append("posted")
    runtime.showing_own_turn = showing
    runtime.on_unprompted = on_unprompted
    process, _ = _own_turn_slot(runtime, conv)
    process.on_turn_begun()
    await asyncio.wait_for(process.reading.wait(), 1)
    [(agent, conv_id, turn, state)] = shown
    assert (agent, conv_id, state) == ("main", conv, "running")
    assert runtime.store.conversations.facts([conv])[conv].turn_id == turn  # clients see its id while it runs
    assert events == [Narration("checking the results")]
    process.gate.set()
    await asyncio.gather(*runtime._own_turns)
    row = runtime.store.turns.get(turn)
    assert (row["kind"], row["state"]) == ("own", "replied")
    assert [m.turn_id for m in runtime.store.messages.said_in(conv)] == [turn]  # its reply is that turn's
    assert order == ["shown", "posted"]  # the live turn ends before its reply shows


@pytest.mark.asyncio
async def test_a_turn_the_process_began_runs_on_when_showing_it_fails(runtime) -> None:
    conv = thread(runtime, 1)

    def showing(agent, conv_id, turn):
        raise RuntimeError("no place to show it")
    runtime.showing_own_turn = showing
    runtime.on_unprompted = AsyncMock()
    process, _ = _own_turn_slot(runtime, conv)
    process.on_turn_begun()
    process.gate.set()
    await asyncio.sleep(0)
    await asyncio.gather(*runtime._own_turns)
    runtime.on_unprompted.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_own_turn_is_logged_failed(runtime) -> None:
    from claude_assistant.claude_process import OwnTurnFailed
    conv = thread(runtime, 1)
    runtime.on_unprompted = AsyncMock()
    process, _ = _own_turn_slot(runtime, conv)
    process.outcome = OwnTurnFailed("it died", None, timed_out=False)
    process.on_turn_begun()
    process.gate.set()
    await asyncio.sleep(0)
    await asyncio.gather(*runtime._own_turns)
    [row] = runtime.store.turns.for_conversation(conv)
    assert (row["kind"], row["state"], row["error"]) == ("own", "failed", "it died")


@pytest.mark.asyncio
async def test_stop_interrupts_a_turn_the_process_began(runtime) -> None:
    conv = thread(runtime, 1)
    runtime.on_unprompted = AsyncMock()
    process, _ = _own_turn_slot(runtime, conv)
    process.on_turn_begun()
    await asyncio.wait_for(process.reading.wait(), 1)
    assert await runtime.stop_conversation(conv) is True
    assert process.interrupted
    await asyncio.gather(*runtime._own_turns)
    assert not runtime.is_running(conv)


@pytest.mark.asyncio
async def test_a_silent_own_turn_stops_its_process_and_posts_what_it_wrote(runtime) -> None:
    from claude_assistant.claude_process import OwnTurnFailed
    conv = thread(runtime, 1)
    runtime.on_unprompted = AsyncMock()
    process, _ = _own_turn_slot(runtime, conv)
    process.outcome = OwnTurnFailed("silent", TurnResult("halfway there", "halfway there"), timed_out=True)
    process.on_turn_begun()
    process.gate.set()
    await asyncio.sleep(0)
    await asyncio.gather(*runtime._own_turns)
    assert process.stops == [True] and runtime.process_of(conv) is None
    runtime.on_unprompted.assert_awaited_once()
    assert runtime.on_unprompted.await_args.args[2] == "halfway there"


@pytest.mark.asyncio
@pytest.mark.parametrize("result, posted", [
    (TurnResult("checking\n\nall done", "all done", ("checking",)), "all done"),
    (TurnResult("checking", "", ("checking",)), "checking"),  # it ended on a tool call: the narration stands in
])
async def test_an_own_turn_posts_its_reply_without_its_narration(runtime, result, posted) -> None:
    """2026-12-23: the updates between its steps were posted run together with the report they led to."""
    conv = thread(runtime, 1)
    runtime.on_unprompted = AsyncMock()
    process, _ = _own_turn_slot(runtime, conv)
    process.outcome = result
    process.on_turn_begun()
    process.gate.set()
    await asyncio.sleep(0)
    await asyncio.gather(*runtime._own_turns)
    assert runtime.on_unprompted.await_args.args[2] == posted
    assert [m.said for m in runtime.store.messages.said_in(conv)] == [result.said]  # memory keeps all of it


@pytest.mark.asyncio
async def test_an_own_turn_a_sent_turn_already_read_runs_nothing(runtime) -> None:
    conv = thread(runtime, 1)
    process, slot = _own_turn_slot(runtime, conv)
    process.own_turn_waiting = False
    process.on_turn_begun()
    await asyncio.gather(*runtime._own_turns)
    assert not process.reading.is_set() and not runtime.is_running(conv)
    assert slot.idle_deadline is not None  # reapable again


# --- What the runtime keeps per conversation stays bounded ---


@pytest.mark.asyncio
async def test_a_conversations_lock_and_stop_count_are_forgotten_once_its_process_is_gone(runtime) -> None:
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        convs = [thread(runtime, n) for n in range(1, 4)]
        for conv in convs:
            await runtime.run_turn("main", "hi", conv=conv)
            await runtime.stop_conversation(conv)  # nothing running: counted, then forgotten with no slot
        assert set(runtime._conv_locks) == set(convs)  # their processes idle in the pool
        for conv in convs:
            await runtime._stop_slot(runtime._slots[conv])
    assert runtime._conv_locks == {} and runtime._stop_counts == {} and runtime._lock_users == {}


@pytest.mark.asyncio
async def test_a_lock_a_turn_waits_for_is_never_forgotten(runtime) -> None:
    """Forgetting it would let the next turn take a fresh lock and run beside the waiting one."""
    conv = thread(runtime, 1)
    gate = asyncio.Event()

    class _Slow(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
            await gate.wait()
            return TurnResult(f"reply to {content}")

    def build(**kwargs: Any) -> _Slow:
        process = _Slow()
        _FakeProcess.made.append(process)
        return process

    with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
        first = asyncio.create_task(runtime.run_turn("main", "a", conv=conv))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(runtime.run_turn("main", "b", conv=conv))
        await asyncio.sleep(0.01)
        lock = runtime._conv_locks[conv]
        runtime._drop(runtime._slots[conv])  # its process leaves the pool under the turn
        assert runtime._conv_locks.get(conv) is lock
        gate.set()
        await asyncio.gather(first, second, return_exceptions=True)


def test_last_active_remembers_a_bounded_number_of_conversations(runtime) -> None:
    from claude_assistant.agent_runtime import ACTIVITY_KEPT
    convs = [thread(runtime, n) for n in range(1, ACTIVITY_KEPT + 20)]
    for conv in convs:
        runtime._touch("main", conv)
    assert len(runtime._activity) == ACTIVITY_KEPT
    assert runtime.last_active("main") == convs[-1]
    assert runtime.last_active("main", "discord") == convs[-1]


# --- The background loops survive a failed pass ---


@pytest.mark.asyncio
async def test_a_failed_supervisor_pass_is_reported_and_the_next_runs(runtime, monkeypatch) -> None:
    dead = _FakeProcess(); dead.is_alive = False
    place(runtime, thread(runtime, 1), dead)
    monkeypatch.setattr(asyncio, "sleep", _ticks(3))
    calls: list[str] = []

    async def on_death(agent: str, conv: str) -> None:
        calls.append(conv)
        if len(calls) == 1:
            place(runtime, conv, dead)  # dead again, for the next pass
            raise RuntimeError("could not post")

    await runtime.supervise(on_death)
    assert calls == [thread(runtime, 1), thread(runtime, 1)], "the loop went on after the failed pass"
    assert runtime.health.snapshot()["supervisor"]["ok"] is True


@pytest.mark.asyncio
async def test_a_failed_reaper_pass_is_reported_and_the_next_runs(runtime, monkeypatch) -> None:
    passes: list[int] = []

    async def reap_once() -> None:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(runtime, "_reap_once", reap_once)
    monkeypatch.setattr(asyncio, "sleep", _ticks(3))
    failed: list[str] = []
    real_fail = runtime.health.fail
    monkeypatch.setattr(runtime.health, "fail", lambda name, error: (failed.append(name), real_fail(name, error)))
    await runtime.reap_idle()
    assert len(passes) == 3 and failed == ["idle_reaper"]
    assert runtime.health.snapshot()["idle_reaper"]["ok"] is True


@pytest.mark.asyncio
async def test_send_now_groups_only_the_waiting_messages(runtime: AgentRuntime, monkeypatch) -> None:
    conv = thread(runtime, 1)
    prompts = []
    original = _Interruptible.send_message

    async def capture(self, content, **kwargs):
        prompts.append(content)
        return await original(self, content, **kwargs)

    monkeypatch.setattr(_Interruptible, "send_message", capture)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        running = asyncio.create_task(runtime.run_turn("main", "first", conv=conv, kind="chat"))
        await asyncio.sleep(0.01)
        process = _FakeProcess.made[0]
        queued, rows = [], []
        for text in ("second", "third", "fourth"):
            row = runtime.store.messages.record(conv, "user", "chat", shown=text, said=text)
            rows.append(row.id)
            def admitted(turn, mid=row.id):
                runtime.store.messages.admit(mid, turn_id=turn, disposition="queued", steered=False)
            queued.append(asyncio.create_task(runtime.run_turn(
                "main", text, conv=conv, kind="chat", record_user=False, on_turn=admitted)))
        await asyncio.sleep(0)
        assert runtime.store.conversations.get(conv).waiting == 3
        assert await runtime.send_now(conv)
        late = asyncio.create_task(runtime.run_turn("main", "later", conv=conv, kind="chat"))
        await running
        process.interrupted.clear()
        process.gate.set()
        results = await asyncio.gather(*queued, late)
    assert prompts == ["first", "second\n\nthird\n\nfourth", "later"]
    assert [r.text for r in results] == ["reply to second\n\nthird\n\nfourth", "", "", "reply to later"]
    messages = [runtime.store.messages.get(mid) for mid in rows]
    assert len({m.turn_id for m in messages}) == 1
    assert [m.shown for m in messages] == ["second", "third", "fourth"]
    assert runtime.store.conversations.get(conv).waiting == 0


@pytest.mark.asyncio
async def test_failed_send_now_keeps_the_normal_queue(runtime: AgentRuntime, monkeypatch) -> None:
    conv = thread(runtime, 1)

    async def refused():
        return False

    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_interruptible_build):
        first = asyncio.create_task(runtime.run_turn("main", "one", conv=conv, kind="chat"))
        await asyncio.sleep(0.01)
        process = _FakeProcess.made[0]
        monkeypatch.setattr(process, "interrupt", refused)
        rest = [asyncio.create_task(runtime.run_turn("main", s, conv=conv, kind="chat")) for s in ("two", "three")]
        await asyncio.sleep(0)
        assert runtime.store.conversations.get(conv).waiting == 2
        assert not await runtime.send_now(conv)
        process.gate.set()
        results = await asyncio.gather(first, *rest)
    assert [r.text for r in results] == ["reply to one", "reply to two", "reply to three"]
    assert runtime.store.conversations.get(conv).waiting == 0
