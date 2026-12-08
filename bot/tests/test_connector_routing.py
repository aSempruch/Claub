"""Which attached connector each flow reaches the user through.

A conversation goes to the connector that owns its ID; one the core starts
itself goes to a connector ready for outreach, else to ``home`` (Discord when
the instance has it, else the app). Voice-channel joins and notices go to
Discord when there is one.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from claude_assistant.connector import Notice
from claude_assistant.idle_compaction import Compacted
from claude_assistant.turn_events import TurnResult
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.discord_connector import DiscordConnector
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
    return ClaubCore(config=config, runtime=runtime)


@pytest.fixture
def discord_fake(config: AssistantConfig) -> FakeConnector:
    return FakeConnector(AGENTS, name="discord")


@pytest.fixture
def app(config: AssistantConfig) -> FakeConnector:
    return FakeConnector(AGENTS, name="app")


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
    await core.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=in_app)
    app.post.assert_awaited_with("main", in_app, "Noted.", message_id=None)


@pytest.mark.asyncio
async def test_outreach_prefers_a_ready_app(core, discord_fake, app) -> None:
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    assert core.outreach is discord_fake
    app.ready = True
    assert core.outreach is app
    await core.handle_scheduled("main", "water the plants")
    await core.handle_heartbeat_escalation("main", "chain is dead")
    assert app.post_new_conversation.await_count == 2
    discord_fake.post_new_conversation.assert_not_awaited()

    app.ready = False
    await core.handle_scheduled("main", "water the plants")
    discord_fake.post_new_conversation.assert_awaited_once()
    assert app.post_new_conversation.await_count == 2


@pytest.mark.asyncio
async def test_outreach_checks_reachability_on_its_own_connector(core, discord_fake, app) -> None:
    app.ready = True
    app.reachable_agents = set()
    core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    await core.handle_scheduled("main", "check")
    core.runtime.run_turn.assert_not_awaited()
    discord_fake.post_new_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_join_and_notices_go_to_discord(core, discord_fake, app) -> None:
    app.ready = True
    discord_fake.prepare_voice_call.return_value = "Join the configured voice channel first."
    assert await core.join_voice("main", "Say hi") == "Join the configured voice channel first."
    app.prepare_voice_call.assert_not_awaited()

    await core.notify("main", "Agent `main` died.")
    discord_fake.notify.assert_awaited_once_with("main", "Agent `main` died.")
    app.notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_core_without_a_connector_does_not_start(config: AssistantConfig, tmp_path: Path) -> None:
    none = _core(config, tmp_path)
    with pytest.raises(RuntimeError, match="No connector"):
        await none.start()


def test_home_is_discord_when_attached_else_the_app(config: AssistantConfig, tmp_path: Path) -> None:
    both = _core(config, tmp_path)
    app, discord_fake = FakeConnector(AGENTS, name="app"), FakeConnector(AGENTS, name="discord")
    both.attach(app)
    both.attach(discord_fake)
    assert both.home is discord_fake and both.outreach is discord_fake
    app.ready = True
    assert both.outreach is app

    alone = _core(config, tmp_path / "alone")
    only = FakeConnector(AGENTS, name="app")
    alone.attach(only)
    assert alone.home is only and alone.outreach is only  # ready or not: there is nowhere else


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
