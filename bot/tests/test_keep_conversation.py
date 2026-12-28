"""An agent keeps its ephemeral conversation (``keep_conversation``): the prompt that asks it to, and what it does."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from claude_assistant.agent_process import KEEP_INSTRUCTIONS
from claude_assistant.agent_runtime import KEPT_EFFORT, AgentRuntime
from claude_assistant.claude_process import AgentProcess
from claude_assistant.config import AssistantConfig
from claude_assistant.store import Store
from claude_assistant.topics_server import KEPT, create_topics_server
from tests.fakes import harness_auth, harness_request, make_topics


@pytest.fixture
def runtime(tmp_path, store: Store) -> AgentRuntime:
    layout = make_topics(store, tmp_path, ("main",), channels={"main": "1"})
    runtime = AgentRuntime(config=AssistantConfig(), layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    for key, value in (("ephemeral", True), ("quiet", True), ("effort", "low")):
        store.topics.set_setting(runtime.topic_id("main"), key, value, actor="admin")
    return runtime


async def _keep(runtime: AgentRuntime, conv: str, title: str = "Cancel Internet") -> str:
    server = create_topics_server(runtime, ["main"], auth=harness_auth())
    tool = await server.get_tool("keep_conversation")
    return await tool.fn(title=title, request=harness_request("main", conv))


def _quick(runtime: AgentRuntime, title: str = "Okay, I need you to call…") -> str:
    conv = runtime.new_conversation("main", "chat")
    runtime.store.conversations.set_title(conv, title, provisional=True)
    return conv


class _Process:
    def __init__(self, live: bool) -> None:
        self.live, self.efforts = live, []

    async def set_effort(self, effort: str) -> bool:
        self.efforts.append(effort)
        return self.live


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_it_becomes_ordinary_named_and_thinks_harder_from_the_running_turn_on(runtime, live) -> None:
    conv = _quick(runtime)
    before = runtime.builder.fingerprint("main", conv)
    process = _Process(live)
    runtime._slots[conv] = slot = SimpleNamespace(process=process, fingerprint=before)
    assert await _keep(runtime, conv, "  Cancel   Internet ") == KEPT
    c = runtime.store.conversations.get(conv)
    assert (c.ephemeral, c.kept, c.title, c.title_provisional) == (False, True, "Cancel Internet", False)
    assert c.effort_override == KEPT_EFFORT and process.efforts == [KEPT_EFFORT]
    # Told live, the next turn finds nothing to restart it for; else the new effort does.
    assert (slot.fingerprint == runtime.builder.fingerprint("main", conv)) is live
    assert "already" in await _keep(runtime, conv)
    runtime._slots.clear()


@pytest.mark.asyncio
async def test_the_users_own_title_and_effort_stay(runtime) -> None:
    conv = _quick(runtime)
    runtime.store.conversations.set_title(conv, "Porch light")
    runtime.models.set_conversation_effort(conv, "medium")
    assert await _keep(runtime, conv) == KEPT
    c = runtime.store.conversations.get(conv)
    assert (c.title, c.effort_override) == ("Porch light", "medium")


@pytest.mark.asyncio
async def test_a_higher_topic_effort_stays_and_a_subagent_keeps_nothing(runtime) -> None:
    runtime.store.topics.set_setting(runtime.topic_id("main"), "effort", "max", actor="admin")
    conv = _quick(runtime)
    child = runtime.store.conversations.create(runtime.topic_id("main"), "subagent", parent_id=conv).id
    assert "already" in await _keep(runtime, child)
    assert await _keep(runtime, conv) == KEPT
    assert runtime.store.conversations.get(conv).effort_override is None
    assert "Error" in await _keep(runtime, conv, "  ")


def test_only_an_ephemeral_conversations_prompt_asks_for_it(runtime) -> None:
    def told(conv: str, **kw) -> bool:
        return KEEP_INSTRUCTIONS in runtime.builder.build_process("main", conv, **kw).call_context
    conv = _quick(runtime)
    assert told(conv) and told("c_prepared") and not told(conv, voice=True)
    runtime.store.conversations.set_ephemeral(conv, False)
    assert not told(conv)
    runtime.store.topics.set_setting(runtime.topic_id("main"), "ephemeral", False, actor="admin")
    assert not told("c_prepared")


@pytest.mark.asyncio
async def test_the_cli_is_told_its_new_effort(tmp_path) -> None:
    process = AgentProcess(workspace=tmp_path, effort="low")
    assert await process.set_effort("high") is False and process.effort == "low"  # not running
    written: list[bytes] = []

    async def drain() -> None: ...
    process._process = SimpleNamespace(returncode=None, stdin=SimpleNamespace(write=written.append, drain=drain))
    assert await process.set_effort("high") is True and process.effort == "high"
    request = json.loads(written[0])
    assert request["type"] == "control_request"
    assert request["request"] == {"subtype": "apply_flag_settings", "settings": {"effortLevel": "high"}}
