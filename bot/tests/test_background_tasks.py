"""Background tasks (a backgrounded Bash, a background subagent, a Monitor): the CLI's ``task_*`` events tell each
process what runs on after its turn; while any does, its conversation counts as running and is not reaped."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_assistant.claude_process import AgentProcess, BackgroundTask


def _make_proc(workspace: Path) -> tuple[AgentProcess, asyncio.StreamReader, list[list[BackgroundTask]]]:
    proc = AgentProcess(workspace=workspace, agent_name="main")
    proc._process = MagicMock()
    proc._process.returncode = None
    proc._process.stdout = stdout = asyncio.StreamReader()
    proc._process.stdin = MagicMock()
    proc._process.stdin.drain = AsyncMock()
    proc._ready.set()
    proc._echoes = True
    told: list[list[BackgroundTask]] = []
    proc.on_background = lambda tasks: told.append(list(tasks))
    proc._stream()
    return proc, stdout, told


def _feed(stdout: asyncio.StreamReader, *events: dict) -> None:
    for event in events:
        stdout.feed_data(json.dumps(event).encode() + b"\n")


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _started(task_id: str, *, backgrounded: bool | None = True, task_type: str = "local_bash",
             description: str = "sleep 600") -> dict:
    event = {"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": "toolu_1",
             "description": description, "task_type": task_type}
    if backgrounded is not None:
        event["is_backgrounded"] = backgrounded
    return event


def _tool_call(tool_use_id: str, name: str, tool_input: dict) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tool_use_id, "name": name, "input": tool_input}]}}


@pytest.mark.asyncio
async def test_a_task_is_named_by_its_tool_calls_description_not_its_command(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    _feed(stdout, _tool_call("toolu_1", "Bash", {"command": "ssh box 'cd x && ./run.sh 2>&1 | grep y'",
                                                "description": "Run the bake-off on the box",
                                                "run_in_background": True}),
          _started("b1", description="ssh box 'cd x && ./run.sh 2>&1 | grep y'"))
    await _settle()
    assert [t.description for t in proc.background] == ["Run the bake-off on the box"]


@pytest.mark.asyncio
async def test_a_task_keeps_its_whole_command_to_show_when_opened(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    command = "ssh box 'cd x && ./run.sh 2>&1 | grep y'"
    _feed(stdout, _tool_call("toolu_1", "Bash", {"command": command, "description": "Run the bake-off on the box",
                                                "run_in_background": True}),
          _started("b1", description=command))
    await _settle()
    assert [(t.description, t.detail) for t in proc.background] == [("Run the bake-off on the box", command)]


@pytest.mark.asyncio
async def test_a_subagents_detail_is_its_prompt(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    _feed(stdout, _tool_call("toolu_1", "Agent", {"description": "Explore the repo", "prompt": "Find every caller.",
                                                 "run_in_background": True}),
          _started("b1", task_type="local_agent", description="Explore the repo"))
    await _settle()
    assert [(t.description, t.detail) for t in proc.background] == [("Explore the repo", "Find every caller.")]


@pytest.mark.asyncio
async def test_a_task_with_no_call_seen_keeps_the_clis_whole_description_as_detail(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    command = "for i in $(seq 1 180); do adb shell dumpsys package x | grep versionCode; sleep 5; done"
    _feed(stdout, _started("b1", description=command))
    await _settle()
    [task] = proc.background
    assert task.description.endswith("\N{HORIZONTAL ELLIPSIS}") and task.detail == command


@pytest.mark.asyncio
async def test_a_huge_prompt_is_cut(tmp_path: Path) -> None:
    from claude_assistant.claude_process import TASK_DETAIL_CHARS
    proc, stdout, _told = _make_proc(tmp_path)
    _feed(stdout, _tool_call("toolu_1", "Agent", {"description": "Read it all", "prompt": "x " * 5000,
                                                 "run_in_background": True}),
          _started("b1", task_type="local_agent", description="Read it all"))
    await _settle()
    [task] = proc.background
    assert len(task.detail) == TASK_DETAIL_CHARS and task.detail.endswith("\N{HORIZONTAL ELLIPSIS}")


@pytest.mark.asyncio
async def test_a_task_whose_tool_call_has_no_description_keeps_the_clis(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    _feed(stdout, _tool_call("toolu_1", "Bash", {"command": "npm run dev", "run_in_background": True}),
          _started("b1", description="npm run dev"))
    await _settle()
    assert [t.description for t in proc.background] == ["npm run dev"]


@pytest.mark.asyncio
async def test_a_long_command_with_no_description_is_shortened_to_one_line(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    command = ("W=$(cat /tmp/watch-serial); for i in $(seq 1 180); do v=$(adb -s $W shell dumpsys package x);\n"
               "  [ \"$v\" = versionCode=273 ] && break; sleep 5; done")
    _feed(stdout, _tool_call("toolu_1", "Bash", {"command": command, "run_in_background": True}),
          _started("b1", description=command))
    await _settle()
    [label] = [t.description for t in proc.background]
    assert label == "W=$(cat /tmp/watch-serial); for i in $(seq 1\N{HORIZONTAL ELLIPSIS}"
    assert len(label) <= 48 and "\n" not in label


@pytest.mark.asyncio
async def test_a_backgrounded_task_is_tracked_until_its_notification(tmp_path: Path) -> None:
    proc, stdout, told = _make_proc(tmp_path)
    _feed(stdout, _started("b1", description="npm run dev"))
    await _settle()
    assert [(t.id, t.description, t.kind) for t in proc.background] == [("b1", "npm run dev", "local_bash")]
    assert proc.background[0].started_at > 0
    assert [[t.id for t in tasks] for tasks in told] == [["b1"]]
    _feed(stdout, {"type": "system", "subtype": "task_notification", "task_id": "b1", "status": "completed",
                   "output_file": "/tmp/x", "summary": "done"})
    await _settle()
    assert proc.background == []
    assert told[-1] == []


@pytest.mark.asyncio
async def test_a_foreground_task_counts_once_it_is_backgrounded(tmp_path: Path) -> None:
    proc, stdout, told = _make_proc(tmp_path)
    _feed(stdout, _started("f1", backgrounded=False, task_type="local_agent", description="Explore the repo"))
    await _settle()
    assert proc.background == [] and told == []
    _feed(stdout, {"type": "system", "subtype": "task_updated", "task_id": "f1", "patch": {"is_backgrounded": True}})
    await _settle()
    assert [t.id for t in proc.background] == ["f1"]
    _feed(stdout, {"type": "system", "subtype": "task_updated", "task_id": "f1", "patch": {"status": "killed"}})
    await _settle()
    assert proc.background == [] and told[-1] == []


@pytest.mark.asyncio
async def test_a_foreground_task_that_ends_in_its_turn_is_never_told(tmp_path: Path) -> None:
    proc, stdout, told = _make_proc(tmp_path)
    _feed(stdout, _started("f1", backgrounded=False),
          {"type": "system", "subtype": "task_notification", "task_id": "f1", "status": "completed"})
    await _settle()
    assert proc.background == [] and told == []


@pytest.mark.asyncio
async def test_the_tasks_end_with_the_output(tmp_path: Path) -> None:
    """A process that exits (stopped, killed, crashed) takes its tasks with it."""
    proc, stdout, told = _make_proc(tmp_path)
    _feed(stdout, _started("b1"), _started("b2", task_type="monitor_mcp", description="watch the deploy log"))
    await _settle()
    assert [t.id for t in proc.background] == ["b1", "b2"]
    stdout.feed_eof()
    await _settle()
    assert proc.background == [] and told[-1] == []


def test_background_tasks_are_no_longer_disabled(tmp_path: Path) -> None:
    proc = AgentProcess(workspace=tmp_path, agent_name="main")
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in proc._claub_env()


# --- The runtime: a process with background tasks is running, never reaped, evicted last ---

from collections.abc import Iterator  # noqa: E402
from unittest.mock import patch  # noqa: E402

from claude_assistant.agent_runtime import AgentRuntime  # noqa: E402
from claude_assistant.config import AssistantConfig  # noqa: E402
from claude_assistant.store import Store  # noqa: E402
from claude_assistant.turn_events import TurnResult  # noqa: E402
from tests.fakes import _FakeProcess, _fake_build, make_topics  # noqa: E402

TASK = BackgroundTask("b1", "npm run dev", "local_bash", 1764300000.0)


@pytest.fixture
def runtime(tmp_path: Path, store: Store) -> Iterator[AgentRuntime]:
    _FakeProcess.made = []
    layout = make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    runtime = AgentRuntime(config=AssistantConfig(), layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    yield runtime
    runtime.archives.close()


def _conv(runtime: AgentRuntime, n: int) -> str:
    return runtime.conversation_for("main", "discord", n)


def _report(process: _FakeProcess, tasks: list[BackgroundTask]) -> None:
    """What AgentProcess does on a task event: its list changes, then it tells the runtime."""
    process.background = list(tasks)
    process.on_background(process.background)


@pytest.mark.asyncio
async def test_the_tasks_are_stored_for_the_clients_and_put_the_conversation_in_running(runtime) -> None:
    conv = _conv(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "start the dev server", conv=conv)
    process = _FakeProcess.made[0]
    _report(process, [TASK])
    c = runtime.store.conversations.get(conv)
    assert c.state == "idle"
    assert c.background == ({"id": "b1", "description": "npm run dev", "kind": "local_bash",
                             "started_at": 1764300000.0, "detail": None},)
    (_, derived), = runtime.store.conversations.derived([c]).values()
    assert derived.bucket == "running" and derived.live
    seq = c.seq
    _report(process, [])
    c = runtime.store.conversations.get(conv)
    assert c.background == () and c.seq > seq
    (_, derived), = runtime.store.conversations.derived([c]).values()
    assert derived.bucket == "idle"


@pytest.mark.asyncio
async def test_the_reaper_leaves_a_process_with_background_tasks_and_restarts_its_clock_after(runtime) -> None:
    import time
    conv = _conv(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "watch the logs", conv=conv)
    process, slot = _FakeProcess.made[0], runtime._slots[conv]
    _report(process, [TASK])
    late = slot.idle_deadline + 1
    assert runtime.idle_past_deadline(late) == []
    assert runtime.live()[0].background == 1
    _report(process, [])
    assert slot.idle_deadline >= time.monotonic() + process.reap_threshold - 5
    assert runtime.idle_past_deadline(slot.idle_deadline) == [slot]


@pytest.mark.asyncio
async def test_a_full_pool_evicts_a_process_without_background_tasks_first(runtime) -> None:
    runtime.max_processes = 2
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "older, with a task", conv=_conv(runtime, 1))
        await runtime.run_turn("main", "newer, none", conv=_conv(runtime, 2))
        _report(_FakeProcess.made[0], [TASK])
        assert await runtime.run_turn("main", "third", conv=_conv(runtime, 3)) == TurnResult("reply to third")
    assert _FakeProcess.made[0].stops == [] and _FakeProcess.made[1].stops == [True]


@pytest.mark.asyncio
async def test_a_process_stopped_outside_the_pool_clears_what_it_stored(runtime) -> None:
    conv = _conv(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "go", conv=conv)
    process = _FakeProcess.made[0]
    _report(process, [TASK])
    await runtime.stop_conversation(conv)
    _report(process, [])  # its output ended after it left the pool
    assert runtime.store.conversations.get(conv).background == ()


@pytest.mark.asyncio
async def test_stopping_claub_keeps_what_was_stored_for_the_next_start(runtime) -> None:
    """The next start wakes the conversations whose tasks a restart ended (``ClaubCore.start``)."""
    conv = _conv(runtime, 1)
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "go", conv=conv)
    process = _FakeProcess.made[0]
    _report(process, [TASK])
    await runtime.stop_all()
    _report(process, [])  # its output ended as Claub stopped
    assert [t["id"] for t in runtime.store.conversations.get(conv).background] == ["b1"]


def test_a_restart_forgets_the_tasks(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    topic = store.topics.all()[1]
    conv = store.conversations.create(topic.id, "chat").id
    store.conversations.set_background(conv, [{"id": "b1", "description": "x", "kind": "local_bash",
                                               "started_at": 1.0}])
    assert store.conversations.reset_states() == 0
    assert store.conversations.get(conv).background == ()


def test_the_conversations_a_restart_cut_off_are_listed_before_the_reset(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path, ("main",), channels={"main": "100"})
    topic = store.topics.all()[1]
    busy, quiet = (store.conversations.create(topic.id, "chat").id for _ in range(2))
    task = {"id": "b1", "description": "watch the GPU run", "kind": "monitor_mcp", "started_at": 1.0}
    store.conversations.set_background(busy, [task])
    assert store.conversations.with_background() == [(busy, (task,))]
    store.conversations.reset_states()
    assert store.conversations.with_background() == []
