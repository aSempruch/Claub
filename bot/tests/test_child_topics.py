"""Child topics end to end: made by the agent, conversations and schedules in them."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.embedded_mcp import harness_mcp_config
from claude_assistant.features import default_features, harness_of
from claude_assistant.mcp_server import _create_schedule
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.store import Store
from claude_assistant.topics_server import create_topics_server
from tests.fakes import harness_auth, harness_request, make_topics


@pytest.fixture
def runtime(tmp_path: Path, store: Store) -> AgentRuntime:
    layout = make_topics(store, tmp_path, ("main", "coach"), channels={"main": "1", "coach": "2"})
    return AgentRuntime(config=AssistantConfig(), layout=layout, store=store, config_dir=None, mcp_config=None,
                        all_skills=[])


def _request(agent: str, conversation: str) -> MagicMock:
    return harness_request(agent, conversation)


async def _call(server, name: str, agent: str, conversation: str, **args) -> str:
    tool = await server.get_tool(name)
    return await tool.fn(request=_request(agent, conversation), **args)


def test_every_process_gets_the_topics_server() -> None:
    servers = harness_of(default_features(AssistantConfig()))
    entry = harness_mcp_config(9400, harness_auth(), "main", "c_1", servers)["mcpServers"]["topics"]
    assert entry["url"] == "http://127.0.0.1:9400/topics/mcp"
    assert entry["headers"] == harness_auth().headers("main", "c_1")


@pytest.mark.asyncio
async def test_the_agent_creates_lists_and_renames_children_of_its_topic(runtime: AgentRuntime, tmp_path) -> None:
    server = create_topics_server(runtime, ["main", "coach"], auth=harness_auth())
    conv = runtime.new_conversation("main", "chat")
    made = json.loads(await _call(server, "create_topic", "main", conv, title="Trip to Japan"))
    child = runtime.store.topics.get(made["id"])
    folder = runtime.layout.folder_path(child.id)
    assert made == {"id": child.id, "title": "Trip to Japan", "folder": str(folder)}
    assert folder.is_dir() and child.parent_id == runtime.topic_id("main")
    assert runtime.store.topics.log(child.id)[0]["actor"] == f"agent:{conv}"
    listed = json.loads(await _call(server, "list_topics", "main", conv))
    assert listed["this"]["title"] == "main" and [c["id"] for c in listed["children"]] == [child.id]
    assert "Renamed" in await _call(server, "rename_topic", "main", conv, topic_id=child.id, title="Japan")
    assert runtime.store.topics.get(child.id).title == "Japan"
    # Only children of the caller's topic: not its own, not another agent's.
    assert "not a child" in await _call(server, "rename_topic", "main", conv, topic_id=runtime.topic_id("main"),
                                        title="x")
    coach_conv = runtime.new_conversation("coach", "chat")
    assert "not a child" in await _call(server, "rename_topic", "coach", coach_conv, topic_id=child.id, title="x")
    # A conversation in the child makes grandchildren and sees its chain.
    in_child = runtime.new_conversation("main", "chat", topic_id=child.id)
    grand = json.loads(await _call(server, "create_topic", "main", in_child, title="Kyoto"))
    listed = json.loads(await _call(server, "list_topics", "main", in_child))
    assert [t["title"] for t in listed["chain"]] == ["main", "Japan"] and listed["children"][0]["id"] == grand["id"]
    assert "Error" in await _call(server, "create_topic", "main", conv, title="  ")


def test_conversations_in_a_child_run_as_the_agent_with_the_childs_chain(runtime: AgentRuntime, tmp_path) -> None:
    child = runtime.store.topics.create_child(runtime.topic_id("main"), "Japan", actor="admin")
    conv = runtime.new_conversation("main", "chat", topic_id=child.id)
    process = runtime.builder.build_process("main", conv)
    assert process.workspace == runtime.layout.workspace_dir
    assert process.topic_id == child.id and process._env()["CLAUB_TOPIC_ID"] == child.id
    assert [(t.title, t.folder) for t in process.topic_chain] == [("main", "main-000000"), ("Japan", child.folder)]
    assert runtime.layout.folder_path(child.id).is_dir()
    # Another agent's or a closed topic is no place for a new conversation.
    coach = runtime.new_conversation("coach", "chat", topic_id=child.id)
    assert runtime.store.conversations.get(coach).topic_id == runtime.topic_id("coach")


@pytest.mark.asyncio
async def test_a_schedule_in_a_child_topic_fires_there(runtime: AgentRuntime) -> None:
    store = runtime.store
    schedules = ScheduleStore(store)
    child = store.topics.create_child(runtime.topic_id("main"), "Japan", actor="admin")
    scheduler = MagicMock()
    out = await _create_schedule("main", "0 9 1 1 *", "check flights", True, schedules, scheduler, topic="Japan")
    assert out.startswith("Created schedule")
    listed = schedules.list("main")
    assert listed[0]["topic"] == "Japan" and listed[0]["prompt"] == "check flights"
    assert store.schedules.list(topic_id=child.id)[0].prompt == "check flights"
    # From a conversation in the child, the child is the default.
    in_child = runtime.new_conversation("main", "chat", topic_id=child.id)
    await _create_schedule("main", "0 9 2 1 *", "pack", True, schedules, scheduler, conversation=in_child)
    assert {s.prompt for s in store.schedules.list(topic_id=child.id)} == {"check flights", "pack"}
    assert "no topic" in await _create_schedule("coach", "0 9 1 1 *", "x", True, schedules, scheduler, topic="Japan")
    # Closing the child pauses both.
    store.topics.close(child.id, actor="admin")
    assert store.schedules.list(topic_id=child.id) == []
