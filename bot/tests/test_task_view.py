"""What a background task shows while it runs (protocol 2.51): an agent's steps, a command's output."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from claude_assistant import task_output
from claude_assistant.remote import Remote
from tests.test_background_tasks import _feed, _make_proc, _settle, _started


def _from_agent(call: str, role: str, *blocks: object) -> dict:
    return {"type": role, "parent_tool_use_id": call, "message": {"role": role, "content": list(blocks)}}


def _result(call: str, text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": call, "content": text}]}}


@pytest.mark.asyncio
async def test_a_running_agents_steps_are_followed_between_turns(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    _feed(stdout, _started("b1", task_type="local_agent", description="Explore the repo"),
          _from_agent("toolu_1", "assistant", {"type": "text", "text": "Looking around."}),
          _from_agent("toolu_1", "assistant", {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pwd"}}),
          _from_agent("toolu_1", "user", {"type": "tool_result", "tool_use_id": "t1", "content": "bin"}),
          _from_agent("toolu_1", "assistant", {"type": "tool_use", "id": "t2", "name": "Read",
                                               "input": {"file_path": "notes.md"}}),
          _from_agent("toolu_1", "assistant", "odd"),
          _from_agent("toolu_9", "assistant", {"type": "text", "text": "another agent"}))
    await _settle()
    view = await proc.task_view("b1")
    assert [(i["kind"], i["label"], i["detail"], i["text"]) for i in view["items"]] == [
        ("narration", None, None, "Looking around."), ("tool", "Bash", "pwd", None), ("tool", "Read", "notes.md", None)]
    assert view["running"] == [view["items"][2]["id"]]
    _feed(stdout, {"type": "system", "subtype": "task_notification", "task_id": "b1", "status": "completed"})
    await _settle()
    assert await proc.task_view("b1") is None and not proc._task_steps


@pytest.mark.asyncio
async def test_a_commands_output_is_read_from_the_file_its_own_result_named(tmp_path: Path) -> None:
    proc, stdout, _told = _make_proc(tmp_path)
    (tmp_path / "tasks").mkdir()
    file = tmp_path / "tasks" / "b1.output"
    file.write_bytes(b"one\n\x1b[32mtwo\x1b[0m\n10%\r90%\n")
    _feed(stdout, _started("b1"),
          _result("toolu_1", f"Command running in background with ID: b1. Output is being written to: {file}. You will"))
    await _settle()
    assert await proc.task_view("b1") == {"output": "one\ntwo\n90%"}
    # Text that some other call returned names no file of this task.
    _feed(stdout, _result("toolu_2", "Output is being written to: /elsewhere/tasks/b1.output."))
    await _settle()
    assert await proc.task_view("b1") == {"output": "one\ntwo\n90%"}


@pytest.mark.asyncio
async def test_a_machines_output_is_read_over_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ssh = tmp_path / "ssh"
    ssh.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/args\necho hello\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    output = task_output.TaskOutput("/tmp/a/tasks/b1.output", "toolu_1")
    assert await output.tail(Remote("box", tmp_path / "cfg", 19400, 9400)) == "hello"
    args = (tmp_path / "args").read_text()
    assert "box" in args and "tail -c 16000 -- /tmp/a/tasks/b1.output" in args and "-R" not in args.split()


def test_a_long_output_starts_at_a_whole_line() -> None:
    text = task_output.readable(b"x" * 10 + b"\n" + b"y" * task_output.TAIL_BYTES)
    assert text == "y" * task_output.TAIL_BYTES
