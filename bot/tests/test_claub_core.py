import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from claude_assistant.features import Heartbeat, Reach, Schedules, default_features
from claude_assistant.providers import authentication_message
from claude_assistant.turn_events import ToolUse, TurnResult
from claude_assistant import (
    bridge_links, browser, claub_core, connector, daily_backup, reach_engine, scheduled_turns, voice_calls,
)
from claude_assistant.agent_runtime import AgentRuntime, Cleared
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.app_connector import AppConnector
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.store import Store
from tests.fakes import FakeConnector, linked, make_topics

AGENTS = ("main", "journalist")


@pytest.fixture
def config() -> AssistantConfig:
    return AssistantConfig()


@pytest.fixture
def fake() -> FakeConnector:
    return FakeConnector(AGENTS)


def _core(config: AssistantConfig, tmp_path: Path, *, store_path: Path | None = None, labels=AGENTS,
          **kwargs) -> ClaubCore:
    store = Store.open(store_path or tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, labels, channels={"main": "100", "journalist": "200"})
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    return ClaubCore(config=config, runtime=runtime, features=default_features(config), **kwargs)


def _no_heartbeat(core: ClaubCore, agent: str) -> None:
    store = core.runtime.store
    store.topics.set_setting(store.topics.id_of(agent), "heartbeat", {"enabled": False}, actor="test")


@pytest.fixture
def core(config: AssistantConfig, tmp_path: Path, fake: FakeConnector) -> ClaubCore:
    core = _core(config, tmp_path)
    core.attach(fake)
    fake.store = core.runtime.store
    return core


@pytest.fixture
def conv(core: ClaubCore) -> str:
    """A chat conversation of main's that no connector shows."""
    return core.runtime.new_conversation("main", "chat")


@pytest.fixture
def thread(core: ClaubCore) -> str:
    """A conversation of main's in the fake connector, which calls it "300"."""
    return linked(core.runtime.store, "main", "fake", "300")


@pytest.mark.parametrize(("generated", "env", "model"), [
    (True, None, "haiku"),  # home: Claub's small model, the CLI's latest Haiku
    (False, None, "haiku"),  # the user's own config too
    (True, "sonnet", "sonnet"),
    (False, "my-gateway-small", "my-gateway-small"),  # explicitly chosen
])
def test_the_one_shot_model_is_haiku_unless_chosen(tmp_path, config, monkeypatch, generated, env, model):
    """Thread titles and the message router use ``small_model``."""
    if env is None:
        monkeypatch.delenv("CLAUB_SMALL_MODEL", raising=False)
    else:
        monkeypatch.setenv("CLAUB_SMALL_MODEL", env)
    config_dir = tmp_path / "runtime"
    config_dir.mkdir()
    if generated:
        (config_dir / ".claub-generated").touch()
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, AGENTS)
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=config_dir, mcp_config=None,
                           all_skills=[])
    assert ClaubCore(config=config, runtime=runtime, features=default_features(config)).small_model == model
    store.close()


def test_core_has_no_discord_dependency() -> None:
    for module in (claub_core, connector, voice_calls, reach_engine, scheduled_turns, daily_backup, bridge_links,
                   browser):
        source = Path(module.__file__).read_text()
        assert "import discord" not in source
        assert "claude_assistant.discord" not in source


def test_only_discord_uses_its_activity_formatting() -> None:
    """The runtime, the core, a voice session and the app handle a turn's events as data."""
    from claude_assistant import (
        agent_runtime, app_activity, app_connector, app_v2, app_voice, app_wire, claude_process, model_choice,
        process_builder, turn_events, voice,
    )
    from claude_assistant.app_v2 import (
        conversations, devices, messages, reminders, request, schedules, search, settings, sync, topics,
        voice as v2_voice,
    )

    for module in (claub_core, voice_calls, reach_engine, scheduled_turns, connector, agent_runtime, process_builder,
                   model_choice, claude_process, turn_events, voice, app_activity, app_v2, conversations, devices,
                   messages, reminders, request, schedules, search, settings, sync, topics, v2_voice, app_wire,
                   app_connector, app_voice):
        assert "claude_assistant.discord" not in Path(module.__file__).read_text(), module.__name__


@pytest.mark.asyncio
async def test_scheduled_post_opens_a_conversation_through_the_connector(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    await core.scheduled_turns.handle_scheduled("main", "water the plants")
    agent, conversation_id, text = fake.post_new_conversation.await_args.args
    assert (agent, text) == ("main", "done")
    assert core.runtime.store.conversations.get(conversation_id).origin == "schedule"
    assert core.runtime.run_turn.await_args.kwargs["conv"] == conversation_id
    assert core.runtime.store.conversations.external_id(conversation_id, "fake") == "fake-1"
    assert fake.post_new_conversation.await_args.kwargs == {
        "kind": "schedule", "title_source": "water the plants\n\ndone", "message_id": None,
    }


@pytest.mark.asyncio
async def test_a_firing_of_a_child_topics_schedule_starts_its_conversation_there(core, fake) -> None:
    store = core.runtime.store
    child = store.topics.create_child(store.topics.id_of("main"), "Plants", actor="admin")
    firing = store.firings.start(lane="schedule", topic_id=child.id, schedule_id="abc123", started_at=0)
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    await core.scheduled_turns.handle_scheduled("main", "water the plants", firing_id=firing)
    conversation_id = core.runtime.run_turn.await_args.kwargs["conv"]
    assert store.conversations.get(conversation_id).topic_id == child.id
    assert core.runtime.run_turn.await_args.args[0] == "main"


@pytest.mark.asyncio
async def test_a_scheduled_post_leaves_out_the_turns_narration(core, fake) -> None:
    """Alan reads a firing's result, not its "now I'll check X" lines; they stay in the transcript (``said``)."""
    result = TurnResult("Checking mail.\n\nNothing new.", reply="Nothing new.", narration=("Checking mail.",))
    core.runtime.run_turn = AsyncMock(return_value=result)
    await core.scheduled_turns.handle_scheduled("main", "check")
    assert fake.post_new_conversation.await_args.args[2] == "Nothing new."


@pytest.mark.asyncio
async def test_a_heartbeat_post_leaves_out_the_turns_narration(core, fake) -> None:
    result = TurnResult("Looking.\n\nAll quiet.", reply="All quiet.", narration=("Looking.",))
    core.runtime.run_turn = AsyncMock(return_value=result)
    await core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")
    assert fake.post_new_conversation.await_args.args[2] == "All quiet."


@pytest.mark.asyncio
async def test_a_no_post_in_the_narration_still_opts_out(core, fake) -> None:
    result = TurnResult("[NO_POST] nothing to say\n\nok", reply="ok", narration=("[NO_POST] nothing to say",))
    core.runtime.run_turn = AsyncMock(return_value=result)
    assert await core.scheduled_turns.handle_scheduled("main", "check") == "no_post"
    fake.post_new_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_no_post_leaves_the_conversation_without_a_thread(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("[NO_POST]"))
    await core.scheduled_turns.handle_scheduled("main", "check")
    fake.post_new_conversation.assert_not_awaited()
    conversation_id = core.runtime.run_turn.await_args.kwargs["conv"]
    assert core.runtime.store.conversations.links(conversation_id) == {}


@pytest.mark.asyncio
async def test_scheduled_turn_needs_a_reachable_agent(core, fake) -> None:
    fake.reachable_agents = set()
    core.runtime.run_turn = AsyncMock()
    await core.scheduled_turns.handle_scheduled("main", "check")
    core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_failure_is_reported_through_the_connector(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("agent crashed"))
    await core.scheduled_turns.handle_scheduled("main", "check")
    fake.notify.assert_awaited_once_with("main", "Scheduled task failed: agent crashed", failure=True)
    fake.post_new_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_heartbeat_post_opens_a_conversation_through_the_connector(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("on it"))
    await core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")
    agent, conversation_id, text = fake.post_new_conversation.await_args.args
    assert (agent, text) == ("main", "on it")
    assert core.runtime.store.conversations.get(conversation_id).origin == "heartbeat"
    assert fake.post_new_conversation.await_args.kwargs["kind"] == "heartbeat"


@pytest.mark.asyncio
async def test_turn_outcome_replied_extracts_files(core, conv) -> None:
    attachment = core.runtime.layout.agent_dir("main").resolve() / "x.txt"
    attachment.parent.mkdir(parents=True, exist_ok=True)
    attachment.write_text("x")
    reply = f"Here it is [FILE:{attachment}]"
    core.runtime.run_turn = AsyncMock(return_value=TurnResult(reply))
    outcome = await core.run_conversation_turn("main", conv, "send it", kind="chat", steerable=False)
    assert outcome.status == "replied"
    assert outcome.files == (attachment,)
    assert "[FILE:" not in outcome.text and outcome.text == "Here it is"
    assert outcome.raw == reply


@pytest.mark.asyncio
async def test_turn_outcome_refuses_a_file_outside_the_agents_roots(core, conv, tmp_path) -> None:
    """Markers attach only from the workspace and the agent's own attachment folders."""
    theirs = tmp_path.resolve() / "elsewhere" / "x.txt"
    theirs.parent.mkdir(parents=True, exist_ok=True)
    theirs.write_text("x")
    core.runtime.run_turn = AsyncMock(return_value=TurnResult(f"Here it is [FILE:{theirs}]"))
    outcome = await core.run_conversation_turn("main", conv, "send it", kind="chat", steerable=False)
    assert outcome.status == "replied" and outcome.files == () and outcome.text == "Here it is"


@pytest.mark.asyncio
async def test_turn_outcome_failed_keeps_stalled_text(core, conv) -> None:
    core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("boom"))
    outcome = await core.run_conversation_turn(
        "main", conv, "hi", kind="voice", steerable=False, label="voice request",
    )
    assert outcome.status == "failed"
    assert outcome.text == "Agent stalled on the voice request: boom"
    core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("boom"))
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=True)
    assert outcome.text == "Agent stalled: boom"


@pytest.mark.asyncio
async def test_turn_outcome_failed_on_authentication(core, conv) -> None:
    core.runtime.run_turn = AsyncMock(side_effect=AuthenticationError("logged out"))
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=True)
    assert outcome.status == "failed"
    assert outcome.text == authentication_message()


@pytest.mark.asyncio
async def test_turn_outcome_dropped_after_clear(core, conv) -> None:
    core.runtime.run_turn = AsyncMock(side_effect=Cleared())
    outcome = await core.run_conversation_turn("main", conv, "hi", kind="chat", steerable=True)
    assert outcome == connector.TurnOutcome(status="dropped")


@pytest.mark.asyncio
async def test_turn_outcome_steered(core, conv) -> None:
    core.runtime.steer = AsyncMock(return_value=True)
    core.runtime.run_turn = AsyncMock()
    outcome = await core.run_conversation_turn(
        "main", conv, "also this", kind="voice", said="this", steerable=True, label="voice request",
    )
    assert outcome.status == "steered"
    core.runtime.steer.assert_awaited_once_with("main", conv, "also this", kind="voice", said="this", record=True)
    core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_turn_outcome_unsteerable_runs_and_passes_callbacks(core, conv) -> None:
    core.runtime.steer = AsyncMock(return_value=True)
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("ok"))
    on_event = lambda event: None  # noqa: E731
    outcome = await core.run_conversation_turn(
        "main", conv, "hi", kind="voice", said="hi", steerable=False, on_event=on_event,
    )
    assert outcome.status == "replied" and outcome.text == "ok"
    core.runtime.steer.assert_not_awaited()
    kwargs = core.runtime.run_turn.await_args.kwargs
    assert callable(kwargs.pop("on_reply"))
    assert kwargs == {
        "steerable": False, "clear_count": 0, "conv": conv, "kind": "voice", "said": "hi",
        "on_event": on_event, "record_user": True,
    }


def test_speech_server_comes_from_the_environment(core, monkeypatch) -> None:
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.example:10301")
    monkeypatch.delenv("CLAUB_VOICE_NAME", raising=False)
    assert core.voice.speech_server("main") == ("ws://voice.example:10301", None)


def test_speech_server_without_an_address_is_a_clear_error(core, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_VOICE_SERVER_URL", raising=False)
    with pytest.raises(voice_calls.VoiceUnavailable, match="CLAUB_VOICE_SERVER_URL is not set"):
        core.voice.speech_server("main")


@pytest.mark.asyncio
async def test_voice_join_without_a_voice_server_is_refused_before_the_call(core, fake, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_VOICE_SERVER_URL", raising=False)
    result = await core.voice.join_voice("main", "Say hi")
    assert "CLAUB_VOICE_SERVER_URL is not set" in result
    fake.prepare_voice_call.assert_not_awaited()
    assert core.voice.voice_session is None and not core.voice.voice_busy


@pytest.mark.asyncio
async def test_voice_join_refusal_from_the_connector_is_returned(core, fake, monkeypatch) -> None:
    fake.has_voice_channel = True
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.example:10301")
    fake.prepare_voice_call.return_value = "Join the configured voice channel first."
    assert await core.voice.join_voice("main", "Say hi") == "Join the configured voice channel first."
    assert core.voice.voice_session is None


@pytest.mark.asyncio
async def test_voice_handoff_posts_in_the_calls_conversation(core, fake, thread) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("Noted."))
    await core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=thread)
    assert core.runtime.run_turn.await_args.kwargs["conv"] == thread
    fake.post.assert_awaited_once_with("main", thread, "Noted.", message_id=None)


@pytest.mark.asyncio
async def test_a_call_handing_off_frees_the_slot_and_its_copys_requests_still_reach_its_conversation(
    core, fake, thread,
) -> None:
    release = asyncio.Event()
    ending = SimpleNamespace(agent_name="main", conversation_id=thread, hang_up=AsyncMock(), hand_off=release.wait)
    core.voice._voice_session = ending
    finishing = asyncio.create_task(core.voice.finish_voice(ending))
    await asyncio.sleep(0.01)
    ending.hang_up.assert_awaited_once()
    assert core.voice.voice_session is None and not core.voice.voice_busy and not finishing.done()
    core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id="c_new_call")  # the next call
    fake.run_request = AsyncMock()
    assert "Sent" in await core.voice.voice_request("main", "Write it up", caller=thread)
    await asyncio.gather(*core.voice._voice_requests)
    assert fake.run_request.await_args.kwargs["conversation_id"] == thread
    release.set()
    await finishing
    assert core.voice._voice_handoffs == {}


@pytest.mark.asyncio
async def test_shutdown_hands_off_a_live_call_before_the_connector_closes(core, fake) -> None:
    order: list[str] = []
    core.voice._voice_session = SimpleNamespace(
        agent_name="main", hang_up=AsyncMock(), hand_off=AsyncMock(side_effect=lambda: order.append("handoff")))
    fake.close = AsyncMock(side_effect=lambda: order.append("close"))
    fake.run = AsyncMock()                 # returns at once, as when the client stops
    with patch.object(core, "start", new=AsyncMock()):
        await core.run()
    assert order == ["handoff", "close"]


def _blocked_call(core: ClaubCore, fake: FakeConnector, order: list[str]) -> asyncio.Event:
    """A live call whose handoff waits for the returned event; records the stop's steps."""
    release = asyncio.Event()

    async def handoff() -> None:
        await release.wait()
        order.append("handoff")

    core.voice._voice_session = SimpleNamespace(agent_name="main", hang_up=AsyncMock(), hand_off=handoff)
    core.runtime.stop_all = AsyncMock(side_effect=lambda: order.append("stop_all"))
    fake.close = AsyncMock(side_effect=lambda: order.append("close"))
    return release


@pytest.mark.asyncio
async def test_a_second_signal_waits_for_the_handoff_before_closing(core, fake) -> None:
    order: list[str] = []
    release = _blocked_call(core, fake, order)
    first, second = core._stop(), core._stop()     # two signals during the call
    assert first is second
    await asyncio.sleep(0.01)
    assert order == [], "nothing closes while the debrief is pending"
    release.set()
    await second
    assert order == ["handoff", "stop_all", "close"]
    fake.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_waits_for_a_signalled_stop_before_returning(core, fake) -> None:
    order: list[str] = []
    release = _blocked_call(core, fake, order)

    async def signalled_then_returns() -> None:
        core._stop()                                # SIGTERM arrives
        asyncio.get_running_loop().call_later(0.01, release.set)

    fake.run = AsyncMock(side_effect=signalled_then_returns)
    with patch.object(core, "start", new=AsyncMock()):
        await core.run()
    assert order == ["handoff", "stop_all", "close"]


@pytest.mark.asyncio
async def test_a_failed_stop_is_logged(core, fake, caplog) -> None:
    fake.close = AsyncMock(side_effect=RuntimeError("gateway gone"))
    with pytest.raises(RuntimeError):
        await core._stop()
    await asyncio.sleep(0)
    assert "Shutdown failed" in caplog.text


@pytest.mark.asyncio
async def test_start_twice_is_refused(core) -> None:
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
        with pytest.raises(RuntimeError):
            await core.start()
    await core.shutdown()


@pytest.mark.asyncio
async def test_a_dead_process_is_announced_in_its_conversation(core, fake) -> None:
    conv = linked(core.runtime.store, "main", "fake", "t-1")
    fake.note.return_value = True
    await core._on_agent_death("main", conv)
    fake.note.assert_awaited_once()
    agent, where, notice = fake.note.await_args.args
    assert (agent, where, notice.kind, notice.passing) == ("main", conv, "note", False)
    assert "stopped unexpectedly in this conversation" in notice.text
    fake.post.assert_not_awaited()
    fake.notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_dead_process_of_an_unshown_conversation_is_only_logged(core, fake, caplog) -> None:
    await core._on_agent_death("main", core.runtime.new_conversation("main", "schedule"))
    fake.note.assert_not_awaited()
    fake.notify.assert_not_awaited()
    assert "no connector to tell" in caplog.text


@pytest.mark.asyncio
async def test_idle_compaction_is_noted_in_passing_in_its_conversation(core, fake, thread) -> None:
    """The core says what happened in plain text; how a passing remark looks is each connector's."""
    from claude_assistant.connector import Notice
    from claude_assistant.idle_compaction import Compacted, IdleConversation
    fake.has_conversation.return_value = True
    core.runtime.compact_idle = AsyncMock(return_value=Compacted(50.0, 3.0))
    await core._compact_and_note(thread, IdleConversation("main", "s", 50.0, 0.0))
    fake.has_conversation.assert_awaited_once_with("main", thread)
    fake.note.assert_awaited_once_with("main", thread, Notice(
        "compaction", "Compacted while idle · context 50% → 3%", passing=True))


@pytest.mark.asyncio
async def test_idle_compaction_skips_a_conversation_no_connector_shows(core, fake, conv) -> None:
    from claude_assistant.idle_compaction import IdleConversation
    core.runtime.compact_idle = AsyncMock()
    await core._compact_and_note(conv, IdleConversation("main", "s", 50.0, 0.0))
    fake.has_conversation.assert_not_awaited()
    core.runtime.compact_idle.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_starts_heartbeat_tasks(core) -> None:
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert set(core.feature(Heartbeat).tasks) == {"main", "journalist"}
        for task in core.feature(Heartbeat).tasks.values():
            assert not task.done()
    finally:
        await core.shutdown()
    # shutdown cancels them; they finish on the loop's next pass.
    await asyncio.gather(*core.feature(Heartbeat).tasks.values(), return_exceptions=True)
    assert all(t.cancelled() or t.done() for t in core.feature(Heartbeat).tasks.values())


@pytest.mark.asyncio
async def test_heartbeat_disabled_agent_gets_no_task(tmp_path: Path) -> None:
    core = _core(AssistantConfig(), tmp_path)
    _no_heartbeat(core, "journalist")
    core.attach(FakeConnector(AGENTS))
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert set(core.feature(Heartbeat).tasks) == {"main"}
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_without_schedules_nothing_fires_and_no_process_is_offered_them(tmp_path: Path) -> None:
    """``schedules.enabled: false``: no scheduler, no reminder escalation, neither MCP server mounted."""
    from claude_assistant.reach import ReachStore

    def routes(core: ClaubCore) -> set:
        return {getattr(r, "path", None) for r in core._build_mcp_app().routes}

    on = _core(AssistantConfig(app_enabled=True), tmp_path / "on")
    assert {"", "/reach"} <= routes(on)
    config = AssistantConfig(app_enabled=True, schedules_enabled=False)
    core = _core(config, tmp_path / "off")
    core.reach_engine.store = ReachStore(core.runtime.store)
    assert "" not in routes(core) and "/reach" not in routes(core) and {"/memory", "/topics"} <= routes(core)
    core.attach(FakeConnector(AGENTS))
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert core.feature(Schedules) is None and core.feature(Reach) is None
        assert core.status()["schedules"]["count"] == 0
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_an_agent_without_a_heartbeat_hears_of_missed_one_shots_in_its_channel(tmp_path: Path) -> None:
    """N3: the scheduler reports them for it; the agent with a heartbeat is told at a beat instead."""
    core = _core(AssistantConfig(), tmp_path)
    _no_heartbeat(core, "journalist")
    connector = FakeConnector(AGENTS)
    core.attach(connector)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert list(core.scheduler._report_agents()) == ["journalist"]
        entry = core.schedule_store.create("journalist", cron="0 9 1 1 *", prompt="file the story", one_shot=True)
        await core._report_missed("journalist", [core.runtime.store.schedules.get(entry["id"])])
        agent, text = connector.notify.await_args.args
        assert agent == "journalist" and "did not fire" in text and "file the story" in text
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_turns_left_open_by_a_crash_are_interrupted_at_start(config, tmp_path: Path) -> None:
    """SF2: a turn row never stays queued or running."""
    core = _core(config, tmp_path)
    core.attach(FakeConnector(AGENTS))
    store = core.runtime.store
    conversation = store.conversations.create(store.topics.by_agent("main").id, "chat")
    turn = store.turns.queue(conversation.id, "chat")
    store.turns.start(turn)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert store.turns.get(turn)["state"] == "interrupted"
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_a_failed_voice_request_is_logged_and_forgotten(core, fake, thread, caplog) -> None:
    core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=thread)
    fake.run_request = AsyncMock(side_effect=ValueError("thread deleted"))
    with caplog.at_level(logging.ERROR):
        await core.voice.voice_request("main", "Look this up")
        await asyncio.gather(*core.voice._voice_requests, return_exceptions=True)
        await asyncio.sleep(0)
    assert "Voice request for main failed" in caplog.text
    assert "thread deleted" in caplog.text
    assert core.voice._voice_requests == set()


# --- Health and notices ---


def _recording_health() -> tuple["Health", list[str]]:
    from claude_assistant.health import Health
    sent: list[str] = []

    async def notify(text: str) -> None:
        sent.append(text)

    async def no_wait(seconds: float) -> None:
        await asyncio.sleep(0)

    return Health(notify, instance="test", sleep=no_wait), sent


@pytest.mark.asyncio
async def test_alert_without_the_app_goes_to_the_default_agent_in_discord(core, fake) -> None:
    fake.name = "discord"
    await core.alert("Claub test: scheduler is failing: boom")
    fake.alert.assert_awaited_once_with("main", "Claub test: scheduler is failing: boom")
    fake.wait_until_connected.assert_awaited_once()


@pytest.mark.asyncio
async def test_alert_failure_in_one_connector_keeps_the_text_and_reaches_the_other(core, fake, caplog) -> None:
    other = FakeConnector(AGENTS)
    other.name = "other"
    core.attach(other)
    core.alerts = "all"
    fake.alert.side_effect = RuntimeError("send failed")
    with caplog.at_level(logging.ERROR):
        await core.alert("scheduler is failing: boom")
    other.alert.assert_awaited_once_with("main", "scheduler is failing: boom")
    assert "scheduler is failing: boom" in caplog.text


@pytest.mark.asyncio
async def test_alert_still_sends_when_waiting_for_a_connector_raises(core, fake) -> None:
    other = FakeConnector(AGENTS)
    other.name = "other"
    core.attach(other)
    core.alerts = "all"
    fake.wait_until_connected.side_effect = RuntimeError("probe broke")
    await core.alert("notice")
    fake.alert.assert_awaited_once_with("main", "notice")
    other.alert.assert_awaited_once_with("main", "notice")


def test_default_agent_is_main_else_the_first(tmp_path) -> None:
    assert _core(AssistantConfig(), tmp_path / "a", labels=("bookworm", "coach")).default_agent == "bookworm"
    assert _core(AssistantConfig(), tmp_path / "b", labels=("bookworm", "main")).default_agent == "main"


@pytest.mark.asyncio
async def test_health_notices_go_through_alert(config, tmp_path, fake, monkeypatch) -> None:
    from claude_assistant import health as health_module
    monkeypatch.setattr(health_module, "COALESCE_S", 0)
    core = _core(config, tmp_path)
    core.attach(fake)
    core.health.fail("scheduler", "boom")
    for _ in range(5):
        await asyncio.sleep(0)
    fake.alert.assert_awaited_once_with("main", "Claub claub: scheduler is failing: boom")


@pytest.mark.asyncio
async def test_a_failed_mcp_server_task_reaches_health(config, tmp_path, fake) -> None:
    health, sent = _recording_health()
    core = _core(config, tmp_path, health=health)
    core.attach(fake)
    with patch.object(core, "_start_mcp_server", new=AsyncMock(side_effect=OSError("address already in use"))):
        await core.start()
        for _ in range(5):
            await asyncio.sleep(0)
    try:
        state = health.snapshot()["mcp_server"]
        assert state["ok"] is False and "address already in use" in state["error"]
        assert sent == [f"Claub test: mcp_server is failing: {state['error']}"]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_uvicorn_exiting_on_a_bind_failure_is_an_error_not_an_exit(core) -> None:
    class Server:
        def __init__(self, config):
            pass

        async def serve(self):
            raise SystemExit(1)

    with patch.object(core, "_build_mcp_app", return_value=None), \
         patch.object(claub_core.uvicorn, "Server", Server), \
         patch.object(claub_core.uvicorn, "Config", lambda *a, **k: None):
        with pytest.raises(RuntimeError, match="could not serve on 127.0.0.1:9400"):
            await core._start_mcp_server()


@pytest.mark.asyncio
async def test_a_failed_non_primary_connector_reaches_health(config, tmp_path, fake) -> None:
    health, _ = _recording_health()
    core = _core(config, tmp_path, health=health)
    core.attach(fake)
    app = FakeConnector(AGENTS, like=AppConnector)
    app.run = AsyncMock(side_effect=OSError("port 9420 in use"))
    core.attach(app)

    async def primary_runs_a_while() -> None:
        await asyncio.sleep(0.05)

    fake.run = AsyncMock(side_effect=primary_runs_a_while)
    with patch.object(core, "start", new=AsyncMock()):
        await core.run()
    state = health.snapshot()["connector:app"]
    assert state["ok"] is False and "port 9420 in use" in state["error"]


@pytest.mark.asyncio
async def test_link_probe_fails_only_after_two_misses_in_a_row(core, monkeypatch) -> None:
    monkeypatch.setattr(bridge_links, "LINK_PROBE_INTERVAL_S", 0)
    monkeypatch.setenv("CLAUB_BROWSER_BRIDGE_URL", "http://mac-link:8931/")
    monkeypatch.setenv("BROWSER_BRIDGE_SECRET", "s3")
    monkeypatch.delenv("EXEC_BRIDGE_URL", raising=False)
    results = iter(["refused", None, "refused", "refused"])
    seen: list[tuple[str, dict, dict]] = []
    done = asyncio.Event()

    async def probe(url, headers):
        try:
            result = next(results)
        except StopIteration:
            done.set()
            await asyncio.Event().wait()
        seen.append((url, headers, dict(core.health.snapshot())))
        return result

    monkeypatch.setattr(core.bridges, "_probe", probe)
    task = asyncio.create_task(core.bridges.probe_links())
    await asyncio.wait_for(done.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert seen[0][:2] == ("http://mac-link:8931/status", {"X-Bridge-Secret": "s3"})
    assert "browser_bridge" not in seen[1][2]               # one miss: not yet a failure
    assert seen[2][2]["browser_bridge"]["ok"] is True       # a success between resets the count
    assert seen[3][2]["browser_bridge"]["ok"] is True       # one miss again
    assert core.health.snapshot()["browser_bridge"]["ok"] is False
    assert "exec_bridge" not in core.health.snapshot()


@pytest.mark.asyncio
async def test_probe_sends_the_secret_and_reads_the_status(core) -> None:
    from aiohttp import web

    async def status(request):
        if request.headers.get("X-Exec-Secret") != "right":
            return web.json_response({"error": "missing or invalid secret"}, status=401)
        return web.json_response({"running": {}})

    app = web.Application()
    app.router.add_get("/status", status)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        url = f"http://127.0.0.1:{port}/status"
        assert await core.bridges._probe(url, {"X-Exec-Secret": "right"}) is None
        assert await core.bridges._probe(url, {"X-Exec-Secret": "wrong"}) == "GET /status answered 401"
    finally:
        await runner.cleanup()
    assert (await core.bridges._probe(url, {})).startswith("GET /status failed: ClientConnectorError")


@pytest.mark.asyncio
async def test_reminder_loop_reports_each_tick(config, tmp_path, fake, monkeypatch) -> None:
    health, _ = _recording_health()
    core = _core(config, tmp_path, health=health)
    core.attach(fake)
    monkeypatch.setattr(reach_engine, "REACH_INTERVAL_S", 0)
    ticks = iter([RuntimeError("db locked"), None, "stop"])
    states: list[bool] = []
    done = asyncio.Event()

    async def tick():
        if "reminders" in health.snapshot():
            states.append(health.snapshot()["reminders"]["ok"])
        outcome = next(ticks)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "stop":
            done.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(core.reach_engine, "_escalate_due", tick)
    task = asyncio.create_task(core.reach_engine.escalate_reminders())
    await asyncio.wait_for(done.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert states == [False, True]


@pytest.mark.asyncio
async def test_a_failed_heartbeat_escalation_is_raised_to_the_loop(core) -> None:
    core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("agent stalled"))
    with pytest.raises(RuntimeError):
        await core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")


@pytest.mark.asyncio
async def test_a_damaged_archive_at_startup_still_starts_and_notices_once(config, tmp_path, fake) -> None:
    """Review focus 2 (the /status half is in test_status)."""
    from claude_assistant.integrity import check_databases, claub_databases
    from tests.fakes import damage_archive
    data = tmp_path / "data"
    damage_archive(data / "claub.sqlite3")
    integrity = check_databases(claub_databases(data))
    health, sent = _recording_health()
    core = _core(config, tmp_path, store_path=tmp_path / "elsewhere.sqlite3", health=health, integrity=integrity)
    core.attach(fake)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        for _ in range(5):
            await asyncio.sleep(0)
        state = health.snapshot()["integrity"]
        assert state["ok"] is False and state["error"].startswith("claub.sqlite3: ")
        assert len(sent) == 1 and sent[0].startswith("Claub test: integrity is failing: claub.sqlite3: ")
        assert set(core.feature(Heartbeat).tasks) == {"main", "journalist"}
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_clean_databases_report_integrity_ok(config, tmp_path, fake) -> None:
    health, sent = _recording_health()
    core = _core(config, tmp_path, health=health, integrity={tmp_path / "a.sqlite3": "ok"})
    core.attach(fake)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert health.snapshot()["integrity"]["ok"] is True and sent == []
    finally:
        await core.shutdown()


# --- Backups ---


def test_next_backup_delay_is_four_oclock_plus_jitter() -> None:
    from datetime import datetime
    class Fixed:
        def __init__(self, value):
            self.value = value

        def uniform(self, a, b):
            return self.value

    night = datetime(2026, 11, 14, 1, 0)
    assert daily_backup.next_backup_delay(night, Fixed(0)) == 3 * 3600
    assert daily_backup.next_backup_delay(night, Fixed(1800)) == 3 * 3600 + 1800
    after = datetime(2026, 11, 14, 4, 40)
    assert daily_backup.next_backup_delay(after, Fixed(600)) == 23 * 3600 + 20 * 60 + 600


def _backup_core(config, tmp_path, fake, backup_dir):
    health, sent = _recording_health()
    # The store lives outside data/ here, so each test decides which databases data/ holds.
    core = _core(config, tmp_path, health=health, backup_dir=backup_dir, store_path=tmp_path / "store.sqlite3")
    core.attach(fake)
    (tmp_path / "data").mkdir(exist_ok=True)
    return core, health, sent


@pytest.mark.asyncio
async def test_back_up_records_success(config, tmp_path, fake) -> None:
    import sqlite3
    (tmp_path / "backups").mkdir()
    core, health, sent = _backup_core(config, tmp_path, fake, tmp_path / "backups")
    sqlite3.connect(tmp_path / "data" / "app.sqlite3").execute("CREATE TABLE t (x)").connection.close()
    await core.daily_backup.back_up()
    assert health.snapshot()["backup"]["ok"] is True
    last = core.daily_backup.last_backup
    assert last and (tmp_path / "backups" / last / "app.sqlite3").exists()
    assert sent == []


@pytest.mark.asyncio
async def test_a_failed_backup_is_recorded_and_noticed_and_never_raises(config, tmp_path, fake) -> None:
    """Review focus 3, at the core: the bot is unaffected."""
    core, health, sent = _backup_core(config, tmp_path, fake, tmp_path / "not-mounted")
    await core.daily_backup.back_up()
    for _ in range(5):
        await asyncio.sleep(0)
    assert health.snapshot()["backup"]["ok"] is False
    assert len(sent) == 1 and sent[0].startswith("Claub test: backup is failing: FileNotFoundError")
    assert core.daily_backup.last_backup is None


@pytest.mark.asyncio
async def test_a_backup_runs_off_the_event_loop(config, tmp_path, fake) -> None:
    import time as _time
    (tmp_path / "backups").mkdir()
    core, _, _ = _backup_core(config, tmp_path, fake, tmp_path / "backups")
    ticks = 0

    def slow(*args, **kwargs):
        _time.sleep(0.3)
        raise OSError(28, "No space left on device")

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    with patch.object(daily_backup, "run_backup", slow):
        await core.daily_backup.back_up()
    task.cancel()
    assert ticks >= 10


@pytest.mark.asyncio
async def test_startup_backs_up_only_without_a_recent_backup(config, tmp_path, fake, monkeypatch) -> None:
    from datetime import datetime, timedelta
    backups = tmp_path / "backups"
    backups.mkdir()
    core, _, _ = _backup_core(config, tmp_path, fake, backups)
    runs = []
    monkeypatch.setattr(core.daily_backup, "back_up", AsyncMock(side_effect=lambda: runs.append(1)))
    monkeypatch.setattr(daily_backup, "next_backup_delay", lambda now: 3600)

    async def run_once():
        task = asyncio.create_task(core.daily_backup.back_up_daily())
        for _ in range(20):
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    (backups / "2020-01-01").mkdir()
    await run_once()
    assert runs == [1] and core.daily_backup.last_backup == "2020-01-01"
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    (backups / yesterday).mkdir()
    await run_once()
    assert runs == [1] and core.daily_backup.last_backup == yesterday


@pytest.mark.asyncio
async def test_alerts_off_sends_nothing_but_status_still_records(config, tmp_path, fake, monkeypatch) -> None:
    from claude_assistant import health as health_module
    monkeypatch.setattr(health_module, "COALESCE_S", 0)
    monkeypatch.setenv("CLAUB_ALERTS", "off")
    core = _core(config, tmp_path)
    core.attach(fake)
    core.health.fail("backup", "disk full")
    await core.alert("direct")
    for _ in range(10):
        await asyncio.sleep(0)
    fake.alert.assert_not_awaited()
    body = core.status()
    assert body["alerts"] == "off" and body["health"]["backup"]["ok"] is False


def test_alert_mode_reads_the_environment(monkeypatch) -> None:
    for value, mode in (("", "all"), ("APP", "app"), (" off ", "off"), ("loud", "all")):
        monkeypatch.setenv("CLAUB_ALERTS", value)
        assert claub_core.alert_mode() == mode


def test_next_backup_delay_after_todays_backup_is_tomorrow() -> None:
    from datetime import datetime

    class Fixed:
        def uniform(self, a, b):
            return 1500  # 04:25

    after_early_run = datetime(2026, 11, 14, 4, 5)  # today's backup ran at 04:05
    assert daily_backup.next_backup_delay(after_early_run, Fixed()) == 20 * 60  # the bug: again at 04:25
    assert daily_backup.next_backup_delay(after_early_run, Fixed(), done_today=True) == 24 * 3600 + 20 * 60


@pytest.mark.asyncio
async def test_a_backup_already_running_is_not_a_failure(config, tmp_path, fake) -> None:
    from claude_assistant import backup as backup_module
    (tmp_path / "backups").mkdir()
    core, health, sent = _backup_core(config, tmp_path, fake, tmp_path / "backups")
    with backup_module._locked(tmp_path / "backups"):
        await core.daily_backup.back_up()
    assert "backup" not in health.snapshot() and core.daily_backup.last_backup is None


@pytest.mark.asyncio
async def test_a_backup_that_skipped_pruning_is_a_failure(config, tmp_path, fake) -> None:
    (tmp_path / "backups").mkdir()
    core, health, _ = _backup_core(config, tmp_path, fake, tmp_path / "backups")
    await core.daily_backup.back_up()  # sessions.json only: no databases
    state = health.snapshot()["backup"]
    assert state["ok"] is False and "no databases" in state["error"]


def _returning_server(core, monkeypatch):
    class Server:
        def __init__(self, config):
            pass

        async def serve(self):
            return None

    monkeypatch.setattr(claub_core, "MCP_STOP_GRACE_S", 0)
    monkeypatch.setattr(core, "_build_mcp_app", lambda: None)
    monkeypatch.setattr(claub_core.uvicorn, "Server", Server)
    monkeypatch.setattr(claub_core.uvicorn, "Config", lambda *a, **k: None)


@pytest.mark.asyncio
async def test_an_mcp_server_that_stops_serving_on_its_own_is_an_error(core, monkeypatch) -> None:
    _returning_server(core, monkeypatch)
    with pytest.raises(RuntimeError, match="stopped serving"):
        await core._start_mcp_server()


@pytest.mark.asyncio
async def test_an_mcp_server_that_stops_for_the_shutdown_is_not(core, monkeypatch) -> None:
    _returning_server(core, monkeypatch)
    core._shutting_down = True
    await core._start_mcp_server()


@pytest.mark.asyncio
async def test_a_task_failing_during_shutdown_is_retrieved_but_not_reported(config, tmp_path, fake) -> None:
    health, _ = _recording_health()
    core = _core(config, tmp_path, health=health)

    async def boom():
        raise OSError("closed under us")

    task = asyncio.create_task(boom())
    for _ in range(3):
        await asyncio.sleep(0)
    assert task.done() and task._log_traceback  # nothing has looked at its exception yet
    core._shutting_down = True
    core._report_stopped("mcp_server", task)
    assert task._log_traceback is False
    assert "mcp_server" not in health.snapshot()


@pytest.mark.asyncio
async def test_start_builds_the_notes_index_from_the_note_files(core) -> None:
    """The index has nothing to migrate: a new database gets it from the files at start."""
    memory = core.runtime.layout.agent_dir("main") / "memory"
    memory.mkdir(parents=True)
    (memory / "profile.md").write_text("# Home\nLives in Boston.\n")
    store = core.runtime.store
    assert store.notes.paths(store.topics.id_of("main")) == []
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert store.notes.paths(store.topics.id_of("main")) == ["memory/profile.md"]
        assert store.notes.paths(store.topics.id_of("journalist")) == []
        assert [n.heading for n in core.runtime.archives.get("main").search("boston").notes] == ["Home"]
    finally:
        await core.shutdown()



@pytest.mark.asyncio
async def test_a_released_conversation_frees_its_browser_lease_at_the_bridge(core, monkeypatch) -> None:
    from aiohttp import web
    seen: list[tuple[str, str, str]] = []

    async def release(request):
        seen.append((request.path, request.headers["X-Bridge-Secret"], request.headers["X-Claub-Conversation"]))
        return web.json_response({"status": "released"})

    app = web.Application()
    app.router.add_post("/release/{agent}", release)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        monkeypatch.setenv("CLAUB_BROWSER_BRIDGE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("BROWSER_BRIDGE_SECRET", "b-secret")
        core.runtime.on_released("main", "c_1")
        await asyncio.gather(*core.browser._releases)
        monkeypatch.delenv("CLAUB_BROWSER_BRIDGE_URL")
        core.runtime.on_released("main", "c_2")  # no bridge: nothing to tell
        assert not core.browser._releases
    finally:
        await runner.cleanup()
    assert seen == [("/release/main", "b-secret", "c_1")]


@pytest.mark.asyncio
async def test_a_failed_idle_compaction_pass_is_reported_and_the_next_runs(core, monkeypatch) -> None:
    from tests.fakes import _ticks
    passes: list[int] = []

    def due(now: float) -> list:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(core.runtime, "due_idle_compactions", due)
    monkeypatch.setattr(asyncio, "sleep", _ticks(3))
    await core._compact_idle_conversations()
    assert len(passes) == 3
    state = core.health.snapshot()["idle_compactor"]
    assert state["ok"] is True and state["last_fail"] is not None


@pytest.mark.asyncio
async def test_a_loop_task_that_ends_with_an_error_reaches_health(config, tmp_path, fake) -> None:
    health, _ = _recording_health()
    core = _core(config, tmp_path, health=health)
    core.attach(fake)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()), \
            patch.object(core.runtime, "reap_idle", new=AsyncMock(side_effect=ValueError("broken"))):
        await core.start()
        for _ in range(5):
            await asyncio.sleep(0)
    try:
        state = health.snapshot()["idle_reaper"]
        assert state["ok"] is False and "broken" in state["error"]
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_a_call_ended_for_an_empty_channel_is_kept_until_it_ends(core) -> None:
    gate = asyncio.Event()

    async def finishing() -> None:
        await gate.wait()

    core.voice._end_call(finishing())
    assert len(core.voice._voice_ends) == 1
    gate.set()
    await asyncio.gather(*core.voice._voice_ends)
    await asyncio.sleep(0)
    assert core.voice._voice_ends == set()


@pytest.mark.asyncio
async def test_a_scheduled_turn_the_user_stopped_is_dropped_not_failed(core, fake) -> None:
    from claude_assistant.agent_runtime import Stopped
    core.runtime.run_turn = AsyncMock(side_effect=Stopped())
    assert await core.scheduled_turns.handle_scheduled("main", "check") == "dropped"
    fake.notify.assert_not_awaited()
    core.runtime.run_turn = AsyncMock(side_effect=Cleared())
    assert await core.scheduled_turns.handle_scheduled("main", "check") == "dropped"


@pytest.mark.asyncio
async def test_a_heartbeat_escalation_or_tidy_up_the_user_stopped_is_no_failure(core, fake) -> None:
    from claude_assistant.agent_runtime import Stopped
    core.runtime.run_turn = AsyncMock(side_effect=Stopped())
    await core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")  # does not raise
    fake.post_new_conversation.assert_not_awaited()
    core.runtime.archives.get("main").conversations_since = lambda since: ["something"]
    with patch.object(scheduled_turns, "tidy_prompt", return_value="tidy"):
        await core.scheduled_turns.handle_memory_tidy("main")
    assert "memory_tidy:main" not in core.health.snapshot()


@pytest.mark.asyncio
async def test_heartbeat_loops_follow_the_top_level_topics_made_and_closed_while_running(core) -> None:
    store = core.runtime.store
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        assert set(core.feature(Heartbeat).tasks) == {"main", "journalist"}
        made = store.topics.create_top_level("Coach", actor="admin")
        coach = store.topics.get(made.id).agent
        journalist = core.feature(Heartbeat).tasks["journalist"]
        store.topics.close(store.topics.id_of("journalist"), actor="admin")
        core.feature(Heartbeat).follow()
        assert set(core.feature(Heartbeat).tasks) == {"main", coach}
        await asyncio.sleep(0)
        assert journalist.cancelled() or journalist.done()
        # One whose heartbeat is turned off is told of missed one-shots by the scheduler instead.
        _no_heartbeat(core, coach)
        assert list(core.scheduler._report_agents()) == [coach]
        core.feature(Heartbeat).follow()
        assert set(core.feature(Heartbeat).tasks) == {"main"}
    finally:
        await core.shutdown()


@pytest.mark.asyncio
async def test_following_the_topics_runs_every_minute_and_reports_a_failed_pass(core, monkeypatch) -> None:
    from tests.fakes import _ticks
    calls: list[int] = []

    def follow() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    heartbeat = core.feature(Heartbeat)
    heartbeat.core = core  # as its start sets it
    monkeypatch.setattr(heartbeat, "follow", follow)
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))
    await heartbeat.follow_topics()
    assert len(calls) == 2 and core.health.snapshot()["heartbeats"]["ok"] is True


@pytest.mark.asyncio
async def test_a_turn_a_process_began_shows_where_its_conversation_is(core, fake, thread) -> None:
    from claude_assistant.turn_events import Narration
    assert core.runtime.showing_own_turn == core.showing_turn
    async with core.showing_turn("main", thread, 7) as on_event:
        on_event(Narration("checking"))
    assert fake.shown_turns == [("main", thread, 7)] and fake.turn_events == [Narration("checking")]
    async with core.showing_turn("main", core.runtime.new_conversation("main", "chat"), 8) as on_event:
        assert on_event is None  # no connector shows it


def test_check_text_self_shows_the_text_selfs_work_since_the_call_began(core, thread) -> None:
    import time as _time
    from claude_assistant.app_activity import LiveTurn
    messages = core.runtime.store.messages
    began = _time.time()
    messages.record(thread, "agent", "chat", shown="Before the call", said="Before the call", at=began - 60)
    core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=thread, began_at=began)
    assert "idle" in core.voice.text_self_status("main", thread)
    assert "Nothing has been posted" in core.voice.text_self_status("main", thread)

    messages.record(thread, "user", "chat", shown="Request: research pricing", said="x")
    messages.record(thread, "agent", "chat", shown="Here is the pricing report", said="x")
    live = LiveTurn(SimpleNamespace(ephemeral=lambda frame: None), thread)
    live.turn(1)
    live.show(ToolUse("WebSearch", {"query": "kimi pricing"}))
    live.text("Kimi K3 costs ")
    with patch.object(core.runtime, "is_running", return_value=True), \
            patch.object(core, "owner", return_value=SimpleNamespace(live_turn=lambda conv: live)):
        status = core.voice.text_self_status("main", thread)
    assert "working on a turn now" in status
    assert "kimi pricing" in status and "Kimi K3 costs" in status
    assert "Here is the pricing report" in status and "research pricing" in status
    assert "Before the call" not in status
    assert "only for your voice copy" in core.voice.text_self_status("other", thread)
