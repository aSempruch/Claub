"""The ``reach`` MCP server: its tools call the core as the agent named in X-Agent-Name.

The core's reach engine itself is tested in test_reach_engine.py; here the
core is a stand-in, except for the mount test, which builds the real MCP app.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_assistant.features import default_features
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.reach import Reminder, Step
from claude_assistant.reach_server import create_reach_server
from claude_assistant.store import Store
from tests.fakes import harness_auth, harness_request, make_topics

AGENTS = ("main", "bookworm")


def _request(agent: str) -> MagicMock:
    return harness_request(agent)


def _reminder(**changes) -> Reminder:
    values = dict(
        id="r_abc123", agent="bookworm", conversation_id="app-1", text="Bins out", reminder=True,
        step=Step.BUBBLE, top_step=Step.CALL, state="open", snoozed_until=None,
        next_escalation_at=None, created_at=1.0, updated_at=1.0, last_delivered_step=Step.BUBBLE,
    )
    values.update(changes)
    return Reminder(**values)


@pytest.fixture
def core() -> MagicMock:
    core = MagicMock()
    core.config = AssistantConfig(app_enabled=True)
    core.runtime.known = set(AGENTS)  # AgentRuntime.known: the labels a caller may have
    core.reach_engine.reach_user = AsyncMock(return_value=_reminder())
    core.reach_engine.reminder_outcomes = MagicMock(return_value=[{"id": "r_abc123", "outcomes": []}])
    return core


async def _call(server, name: str, agent: str = "bookworm", **args) -> str:
    tool = await server.get_tool(name)
    return await tool.fn(request=_request(agent), **args)


@pytest.mark.asyncio
async def test_reach_tools_call_core_with_agent_from_header(core) -> None:
    server = create_reach_server(core, auth=harness_auth())

    out = await _call(server, "reach_user", message="Bins out", step="bubble", reminder=True, top_step="call")
    core.reach_engine.reach_user.assert_awaited_once_with(
        "bookworm", "Bins out", step=Step.BUBBLE, reminder=True, top_step=Step.CALL, conversation="c_calling",
    )
    assert out == "Sent as reminder r_abc123 at bubble."

    # A one-off message capped by the ceiling: the step it was shown at is reported.
    core.reach_engine.reach_user.reset_mock()
    core.reach_engine.reach_user.return_value = _reminder(reminder=False, step=Step.BUBBLE, top_step=Step.NAG)
    out = await _call(server, "reach_user", agent="main", message="Done", step="nag")
    core.reach_engine.reach_user.assert_awaited_once_with(
        "main", "Done", step=Step.NAG, reminder=False, top_step=None, conversation="c_calling",
    )
    assert out == "Sent as message r_abc123 at bubble."

    listed = await _call(server, "list_reminders", days=3)
    core.reach_engine.reminder_outcomes.assert_called_once_with("bookworm", days=3)
    assert json.loads(listed) == [{"id": "r_abc123", "outcomes": []}]

    with pytest.raises(ValueError, match="X-Agent-Name"):
        await _call(server, "list_reminders", agent="stranger")
    no_conversation = MagicMock()
    no_conversation.headers = {"x-agent-name": "main"}
    with pytest.raises(ValueError, match="X-Claub-Conversation"):
        await (await server.get_tool("reach_user")).fn(message="hi", request=no_conversation)


@pytest.mark.asyncio
async def test_reach_user_without_outreach_says_it_went_to_discord(core) -> None:
    core.reach_engine.reach_user.return_value = None
    out = await _call(create_reach_server(core, auth=harness_auth()), "reach_user", message="Bins out", reminder=True)
    assert "Discord" in out and "not tracked" in out and "None" not in out


@pytest.mark.asyncio
async def test_bad_step_is_an_error_string(core) -> None:
    server = create_reach_server(core, auth=harness_auth())

    out = await _call(server, "reach_user", message="Bins out", step="loud")
    assert out.startswith("Error:") and "'loud'" in out and "quiet, bubble, nag, call" in out
    out = await _call(server, "reach_user", message="Bins out", top_step="shout")
    assert out.startswith("Error:") and "'shout'" in out
    core.reach_engine.reach_user.assert_not_awaited()

    core.reach_engine.reach_user.side_effect = ValueError("top_step bubble is below step nag")
    out = await _call(server, "reach_user", message="Bins out", step="nag", top_step="bubble")
    assert out == "Error: top_step bubble is below step nag"


def _core(tmp_path: Path, app_enabled: bool) -> ClaubCore:
    config = AssistantConfig(app_enabled=app_enabled)
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    runtime = AgentRuntime(config=config, layout=make_topics(store, tmp_path, AGENTS), store=store, config_dir=None,
                           mcp_config=None, all_skills=[])
    return ClaubCore(config=config, runtime=runtime, features=default_features(config))


def test_reach_server_not_mounted_without_app(tmp_path: Path) -> None:
    discord_only = {route.path for route in _core(tmp_path / "a", app_enabled=False)._build_mcp_app().routes}
    assert "/reach" not in discord_only
    assert {"/memory", "/voice", ""} <= discord_only

    with_app = {route.path for route in _core(tmp_path / "b", app_enabled=True)._build_mcp_app().routes}
    assert with_app == discord_only | {"/reach"}
