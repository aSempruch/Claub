"""Which attached connector each flow reaches the user through.

A conversation goes to the connector that owns its ID; one the core starts
itself goes to a connector ready for outreach, else to ``home`` (Discord when
the instance has it, else the app). Voice-channel joins and notices go to
Discord when there is one. The core picks by what each connector says it can
do (``serves_as_home``, ``has_voice_channel``, ``rings_user``,
``keeps_reminders``), never by its name.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from claude_assistant.features import default_features
from claude_assistant.connector import Notice
from claude_assistant.idle_compaction import Compacted
from claude_assistant.turn_events import TurnResult
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.app_connector import AppConnector
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.discord.connector import DiscordConnector
from claude_assistant.idle_compaction import IdleConversation
from claude_assistant.store import Store
from tests.fakes import FakeConnector, linked, make_topics

AGENTS = ("main",)


@pytest.fixture(autouse=True)
def _voice_server(monkeypatch):
    """The deployment names the voice server; calls here never reach it."""
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")


@pytest.fixture
def config() -> AssistantConfig:
    return AssistantConfig()


def _core(config: AssistantConfig, tmp_path: Path) -> ClaubCore:
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    return ClaubCore(config=config, runtime=runtime, features=default_features(config))


@pytest.fixture
def discord_fake(config: AssistantConfig) -> FakeConnector:
    return FakeConnector(AGENTS, like=DiscordConnector)


@pytest.fixture
def app(config: AssistantConfig) -> FakeConnector:
    return FakeConnector(AGENTS, like=AppConnector)


@pytest.fixture
def core(config: AssistantConfig, tmp_path: Path, discord_fake: FakeConnector, app: FakeConnector) -> ClaubCore:
    core = _core(config, tmp_path)
    core.attach(discord_fake)
    core.attach(app)
    discord_fake.store = app.store = core.runtime.store
    return core


@pytest.mark.asyncio
async def test_foreign_conversation_routes_to_its_owner(core, discord_fake, app) -> None:
    """Ownership is a link lookup: the connector with a link to the conversation owns it."""
    store = core.runtime.store
    in_app, in_thread = linked(store, "main", "app", "app-1"), linked(store, "main", "discord", "42")
    assert core.owner(in_app) is app and core.owner(in_thread) is discord_fake
    assert core.owns(app, in_app) and not core.owns(discord_fake, in_app)
    with pytest.raises(KeyError):
        core.owner(core.runtime.new_conversation("main", "schedule"))
    with pytest.raises(KeyError):
        core.owner(linked(store, "main", "elsewhere", "x"))

    compacted = Compacted(50.0, None)
    core.runtime.compact_idle = AsyncMock(return_value=compacted)
    app.has_conversation.return_value = discord_fake.has_conversation.return_value = True
    await core._compact_and_note(in_app, IdleConversation("main", "s", 50.0, 0.0))
    app.note.assert_awaited_once_with("main", in_app, Notice("compaction", compacted.text, passing=True))
    discord_fake.has_conversation.assert_not_awaited()
    await core._compact_and_note(in_thread, IdleConversation("main", "s", 50.0, 0.0))
    discord_fake.note.assert_awaited_once_with("main", in_thread, Notice("compaction", compacted.text, passing=True))

    core.runtime.run_turn = AsyncMock(return_value=TurnResult("Noted."))
    await core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=in_app)
    app.post.assert_awaited_with("main", in_app, "Noted.", message_id=None)


@pytest.mark.asyncio
async def test_outreach_prefers_a_ready_app(core, discord_fake, app) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    assert core.outreach is discord_fake
    app.ready = True
    assert core.outreach is app
    await core.scheduled_turns.handle_scheduled("main", "water the plants")
    await core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")
    assert app.post_new_conversation.await_count == 2
    discord_fake.post_new_conversation.assert_not_awaited()

    app.ready = False
    await core.scheduled_turns.handle_scheduled("main", "water the plants")
    discord_fake.post_new_conversation.assert_awaited_once()
    assert app.post_new_conversation.await_count == 2


@pytest.mark.asyncio
async def test_outreach_checks_reachability_on_its_own_connector(core, discord_fake, app) -> None:
    app.ready = True
    app.reachable_agents = set()
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    await core.scheduled_turns.handle_scheduled("main", "check")
    core.runtime.run_turn.assert_not_awaited()
    discord_fake.post_new_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_join_and_notices_go_to_discord(core, discord_fake, app) -> None:
    app.ready = True
    discord_fake.prepare_voice_call.return_value = "Join the configured voice channel first."
    assert await core.voice.join_voice("main", "Say hi") == "Join the configured voice channel first."
    app.prepare_voice_call.assert_not_awaited()

    await core.notify("main", "Agent `main` died.")
    discord_fake.notify.assert_awaited_once_with("main", "Agent `main` died.", failure=True)
    app.notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_core_without_a_connector_does_not_start(config: AssistantConfig, tmp_path: Path) -> None:
    none = _core(config, tmp_path)
    with pytest.raises(RuntimeError, match="No connector"):
        await none.start()


def test_home_is_discord_when_attached_else_the_app(config: AssistantConfig, tmp_path: Path) -> None:
    both = _core(config, tmp_path)
    app, discord_fake = FakeConnector(AGENTS, like=AppConnector), FakeConnector(AGENTS, like=DiscordConnector)
    both.attach(app)
    both.attach(discord_fake)
    assert both.home is discord_fake and both.outreach is discord_fake
    app.ready = True
    assert both.outreach is app

    alone = _core(config, tmp_path / "alone")
    only = FakeConnector(AGENTS, like=AppConnector)
    alone.attach(only)
    assert alone.home is only and alone.outreach is only  # ready or not: there is nowhere else


def test_each_connector_says_what_it_can_do() -> None:
    assert (DiscordConnector.serves_as_home, DiscordConnector.has_voice_channel,
            DiscordConnector.rings_user, DiscordConnector.keeps_reminders) == (True, True, False, False)
    assert (AppConnector.serves_as_home, AppConnector.has_voice_channel,
            AppConnector.rings_user, AppConnector.keeps_reminders) == (False, False, True, True)
    assert DiscordConnector.show_secret is None and callable(AppConnector.show_secret)


def test_home_is_the_connector_that_serves_as_home_whatever_the_attach_order(config, tmp_path) -> None:
    core = _core(config, tmp_path)
    discord_fake, app = FakeConnector(AGENTS, like=DiscordConnector), FakeConnector(AGENTS, like=AppConnector)
    core.attach(discord_fake)
    core.attach(app)
    assert core.home is discord_fake

    neither = _core(config, tmp_path / "neither")
    first, second = FakeConnector(AGENTS, name="one"), FakeConnector(AGENTS, name="two")
    neither.attach(first)
    neither.attach(second)
    assert neither.home is first


def _voice_tools(core: ClaubCore) -> dict:
    """What ``_build_mcp_app`` gives the voice server: whether it joins calls, and whether they ring a phone."""
    from claude_assistant import embedded_mcp
    seen: dict = {}
    real = embedded_mcp.create_voice_server

    def record(known, join_voice=None, text_self=None, text_status=None, *, auth, phone=False):
        seen.update(join=join_voice is not None, phone=phone)
        return real(known, join_voice, text_self, text_status, auth=auth, phone=phone)

    with patch.object(embedded_mcp, "create_voice_server", record):
        core._build_mcp_app()
    return seen


@pytest.mark.parametrize(("likes", "voice_channel_id", "expected"), [
    ((DiscordConnector,), "123", {"join": True, "phone": False}),
    ((DiscordConnector,), None, {"join": False, "phone": False}),
    ((AppConnector, DiscordConnector), "123", {"join": True, "phone": False}),
    # A connector with a voice channel decides, configured or not: the app does not ring in its place.
    ((AppConnector, DiscordConnector), None, {"join": False, "phone": False}),
    ((AppConnector,), "123", {"join": True, "phone": True}),
    ((), None, {"join": False, "phone": True}),
])
def test_the_voice_tools_follow_what_the_connectors_can_do(tmp_path, likes, voice_channel_id, expected) -> None:
    core = _core(AssistantConfig(voice_channel_id=voice_channel_id), tmp_path)
    for like in likes:
        core.attach(FakeConnector(AGENTS, like=like))
    if not likes:
        core.attach(FakeConnector(AGENTS))  # a connector that can do neither
    assert _voice_tools(core) == expected


@pytest.mark.asyncio
async def test_an_agents_call_joins_the_voice_channel_else_rings_the_user(config, tmp_path) -> None:
    both = _core(config, tmp_path)
    app = FakeConnector(AGENTS, like=AppConnector)
    both.attach(app)
    both.attach(FakeConnector(AGENTS, like=DiscordConnector))
    with patch.object(both.voice, "join_voice", new=AsyncMock(return_value="joined")) as join:
        assert await both.voice.start_voice("main", "Say hi", "c_1") == "joined"
    assert "via" not in join.await_args.kwargs  # the voice channel's connector, ``join_voice``'s default

    alone = _core(config, tmp_path / "alone")
    alone.attach(app)
    with patch.object(alone.voice, "join_voice", new=AsyncMock(return_value="rang")) as join:
        assert await alone.voice.start_voice("main", "Say hi", "c_1") == "rang"
    assert join.await_args.kwargs["via"] is app and join.await_args.kwargs["conversation_id"] == "c_1"

    neither = _core(config, tmp_path / "neither")
    neither.attach(FakeConnector(AGENTS))
    refused = await neither.voice.start_voice("main", "Say hi", "c_1")
    assert refused == "This instance has no voice channel and no phone to call."
    assert await neither.voice.join_voice("main", "Say hi") == "This instance has no Discord voice channel."


@pytest.mark.asyncio
async def test_an_alert_waits_for_each_connector_and_one_failing_does_not_stop_the_others(core, discord_fake,
                                                                                           app) -> None:
    app.alert.side_effect = RuntimeError("db locked")
    await core.alert("Claub test: x is failing: y")
    discord_fake.wait_until_connected.assert_awaited_once()
    app.wait_until_connected.assert_awaited_once()
    discord_fake.alert.assert_awaited_once_with("main", "Claub test: x is failing: y")
    app.alert.assert_awaited_once_with("main", "Claub test: x is failing: y")


@pytest.mark.asyncio
async def test_run_runs_every_connector_and_closes_them_all(core, discord_fake, app) -> None:
    with patch.object(core, "start", new=AsyncMock()):
        await core.run()
    discord_fake.run.assert_awaited_once()
    app.run.assert_awaited_once()
    discord_fake.close.assert_awaited_once()
    app.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_voice_thread_ignores_foreign_ids(config: AssistantConfig, tmp_path: Path) -> None:
    core = _core(config, tmp_path)
    bot = DiscordConnector(core, "")
    core.attach(bot)
    core.runtime._touch("main", linked(core.runtime.store, "main", "app", "app-1"))
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 100
    new_thread = MagicMock(spec=discord.Thread)
    bot._send_response = AsyncMock(return_value=MagicMock(id=55))
    bot._open_thread = AsyncMock(return_value=new_thread)
    with patch.object(bot._client, "get_channel", return_value=channel):
        assert await bot._voice_call_thread("main", "let's talk") is new_thread
