import asyncio
from pathlib import Path

import pytest

from claude_assistant import turn_events
from claude_assistant.discord import activity as discord_activity
from claude_assistant.discord.activity import ToolProgress, describe_tool_call


def test_describe_built_in_tool_shows_workspace_relative_path() -> None:
    line = describe_tool_call("Read", {"file_path": "/claub/workspaces/main/notes/todo.md"},
                              Path("/claub/workspaces/main"))
    assert str(line) == "-# \N{OPEN BOOK} Read `notes/todo.md`"


def test_describe_keeps_paths_outside_the_workspace() -> None:
    line = describe_tool_call("Read", {"file_path": "/claub/attachments/main/1/a.png"},
                              Path("/claub/workspaces/main"))
    assert "`/claub/attachments/main/1/a.png`" in str(line)


def test_describe_mcp_tool_uses_server_dot_tool_and_first_string_argument() -> None:
    line = describe_tool_call("mcp__hass__get_state", {"limit": 3, "entity_id": "light.desk"})
    assert str(line) == "-# \N{WRENCH} hass.get_state `light.desk`"


def test_describe_cleans_and_truncates_previews() -> None:
    line = str(describe_tool_call("WebSearch", {"query": "a `b`\n\n  c " + "x" * 200}))
    preview = line.split(" `", 1)[1].rstrip("`")
    assert preview.startswith("a 'b' c x")
    assert len(preview) == turn_events.DETAIL_CHARS
    assert preview.endswith("\N{HORIZONTAL ELLIPSIS}")
    assert "\n" not in line


def test_describe_without_preview_and_for_subagents() -> None:
    assert str(describe_tool_call("TodoWrite", {"todos": []})) == "-# \N{MEMO} TodoWrite"
    assert str(describe_tool_call("Grep", {"pattern": "TODO"}, subagent=True)).startswith(
        "-# \N{DOWNWARDS ARROW WITH TIP RIGHTWARDS} ")


class FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.edits: list[str] = []

    async def edit(self, *, content: str) -> None:
        self.content = content
        self.edits.append(content)


class FakeChannel:
    def __init__(self, fail: bool = False) -> None:
        self.messages: list[FakeMessage] = []
        self.fail = fail

    async def send(self, content: str) -> FakeMessage:
        if self.fail:
            raise RuntimeError("discord down")
        message = FakeMessage(content)
        self.messages.append(message)
        return message


READ = "\N{OPEN BOOK} Read"
GREP = "\N{LEFT-POINTING MAGNIFYING GLASS} Grep"
EDIT = "\N{PENCIL}\N{VARIATION SELECTOR-16} Edit"
BASH = "\N{PERSONAL COMPUTER} Bash"
X = "\N{MULTIPLICATION SIGN}"


def _read(path: str):
    return describe_tool_call("Read", {"file_path": path})


def _grep(pattern: str):
    return describe_tool_call("Grep", {"pattern": pattern})


def _edit(path: str):
    return describe_tool_call("Edit", {"file_path": path})


def _bash(command: str):
    return describe_tool_call("Bash", {"command": command})


@pytest.mark.asyncio
async def test_calls_share_one_message_that_collapses_when_the_turn_ends() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    await asyncio.sleep(0.05)
    progress.add(_grep("x"))
    progress.add(_bash("ls"))
    await progress.close()
    [message] = channel.messages
    assert message.edits == [
        f"-# {READ} `a.md`\n-# {GREP} `x`\n-# {BASH} `ls`",
        f"-# {READ} \N{MIDDLE DOT} {GREP} \N{MIDDLE DOT} {BASH}",
    ]


@pytest.mark.asyncio
async def test_consecutive_calls_to_one_tool_share_a_line() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    progress.add(_read("b.md"))
    progress.add(_read("a.md"))
    progress.add(_grep("x"))
    progress.add(_read("c.md"))
    await asyncio.sleep(0.05)
    assert [m.content for m in channel.messages] == [
        f"-# {READ} {X}3: `a.md`, `b.md`\n-# {GREP} `x`\n-# {READ} `c.md`",
    ]
    await progress.close()


@pytest.mark.asyncio
async def test_grouped_line_shortens_long_argument_lists() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    for i in range(40):
        progress.add(_read(f"stories/file-{i:02}.md"))
    await progress.close()
    [message] = channel.messages
    assert message.content.startswith(f"-# {READ} {X}40: `stories/file-00.md`")
    assert message.content.endswith(" more")
    assert len(message.content) < 250


@pytest.mark.asyncio
async def test_a_finished_step_collapses_to_one_summary_line() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.narrate("Let me look.")
    progress.add(_read("a.md"))
    progress.add(_grep("x"))
    progress.add(_read("b.md"))
    progress.narrate("Found it.")
    progress.add(_bash("ls"))
    await asyncio.sleep(0.05)
    assert [m.content for m in channel.messages] == [
        f"Let me look.\n-# {READ} {X}2 \N{MIDDLE DOT} {GREP}\nFound it.\n-# {BASH} `ls`",
    ]
    await progress.close()


@pytest.mark.asyncio
async def test_a_summary_names_only_the_files_a_step_changed() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    for call in [_read("a.md"), _edit("x.py"), _bash("pytest"), _edit("y.py"),
                 _edit("x.py"), _read("b.md")]:
        progress.add(call)
    await progress.close()
    assert [m.content for m in channel.messages] == [
        f"-# {READ} {X}2 \N{MIDDLE DOT} {EDIT} {X}3: `x.py`, `y.py` \N{MIDDLE DOT} {BASH}",
    ]


@pytest.mark.asyncio
async def test_a_long_step_shows_its_latest_calls_below_a_summary() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    calls = [_read("a.md"), _grep("p"), _read("b.md"), _grep("q"), _edit("c.py")]
    for call in calls:
        progress.add(call)
    await asyncio.sleep(0.05)
    # One more line than the tail would only trade a line for a summary line.
    assert channel.messages[0].content == "\n".join(map(str, calls))
    progress.add(_bash("ls"))
    progress.add(_read("d.md"))
    await asyncio.sleep(0.05)
    assert channel.messages[0].content == "\n".join([
        f"-# {READ} {X}2 \N{MIDDLE DOT} {GREP}",
        f"-# {GREP} `q`",
        f"-# {EDIT} `c.py`",
        f"-# {BASH} `ls`",
        f"-# {READ} `d.md`",
    ])
    await progress.close()
    assert [m.content for m in channel.messages] == [
        f"-# {READ} {X}3 \N{MIDDLE DOT} {GREP} {X}2 \N{MIDDLE DOT} {EDIT} `c.py` "
        f"\N{MIDDLE DOT} {BASH}",
    ]


@pytest.mark.asyncio
async def test_a_long_turn_folds_its_oldest_steps_into_one_line() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    for i in range(30):
        progress.narrate(f"Step {i:02}: " + "y" * 100)
        progress.add(_edit(f"f{i:02}.py"))
        progress.add(_bash("pytest"))
    await progress.close()
    [message] = channel.messages
    assert len(message.content) <= discord_activity.MESSAGE_LIMIT
    first = message.content.split("\n", 1)[0]
    folded = 30 - message.content.count("Step ")
    assert folded > 0
    assert first.startswith(f"-# \N{MIDLINE HORIZONTAL ELLIPSIS} {EDIT} {X}{folded}: `f00.py`")
    assert first.endswith(f"\N{MIDDLE DOT} {BASH} {X}{folded}")
    assert "Step 00" not in message.content
    assert message.content.endswith(f"Step 29: {'y' * 100}\n-# {EDIT} `f29.py` \N{MIDDLE DOT} {BASH}")


@pytest.mark.asyncio
async def test_a_step_too_long_to_fold_continues_in_a_new_message() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.narrate("y" * 1890)
    progress.add(_read("a.md"))
    await progress.close()
    assert [m.content for m in channel.messages] == ["y" * 1890, f"-# {READ} `a.md`"]


@pytest.mark.asyncio
async def test_a_steer_collapses_the_message_and_moves_later_calls_below_it() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    progress.add(_grep("x"))
    await asyncio.sleep(0.05)
    progress.split()
    progress.add(_read("b.md"))
    await progress.close()
    assert [m.content for m in channel.messages] == [
        f"-# {READ} \N{MIDDLE DOT} {GREP}", f"-# {READ} `b.md`",
    ]


@pytest.mark.asyncio
async def test_close_without_calls_posts_nothing() -> None:
    channel = FakeChannel()
    await ToolProgress(channel.send).close()
    assert channel.messages == []


@pytest.mark.asyncio
async def test_close_shows_calls_still_waiting_for_the_edit_interval() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=60)
    progress.add(_read("a.md"))
    await asyncio.sleep(0.01)
    progress.add(_read("b.md"))
    await asyncio.wait_for(progress.close(), timeout=1)
    assert channel.messages[0].content == f"-# {READ} {X}2: `a.md`, `b.md`"


@pytest.mark.asyncio
async def test_failed_send_stops_progress_without_raising() -> None:
    channel = FakeChannel(fail=True)
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    await asyncio.sleep(0.05)
    progress.add(_read("b.md"))
    await progress.close()
    assert channel.messages == []


@pytest.mark.asyncio
async def test_narration_and_calls_share_one_message() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.narrate("Let me look.")
    progress.add(_read("a.md"))
    await asyncio.sleep(0.05)
    progress.add(_read("b.md"))
    progress.narrate("Found it.")
    await asyncio.sleep(0.05)
    progress.narrate("Now the fix.")
    progress.add(_edit("f.py"))
    await progress.close()
    final = (f"Let me look.\n-# {READ} {X}2: `a.md`, `b.md`\nFound it.\n\nNow the fix.\n"
             f"-# {EDIT} `f.py`")
    assert [m.content for m in channel.messages] == [final]
    assert channel.messages[0].edits[-1] == final


@pytest.mark.asyncio
async def test_calls_after_narration_still_group_by_tool() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    progress.narrate("Next.")
    progress.add(_read("b.md"))
    progress.add(_read("c.md"))
    await progress.close()
    assert [m.content for m in channel.messages] == [
        f"-# {READ} `a.md`\nNext.\n-# {READ} {X}2: `b.md`, `c.md`",
    ]


@pytest.mark.asyncio
async def test_long_narration_spans_messages() -> None:
    channel = FakeChannel()
    progress = ToolProgress(channel.send, interval=0.01)
    progress.narrate("\n".join(["x" * 900] * 3))
    await progress.close()
    assert len(channel.messages) == 2
    assert all(len(m.content) <= discord_activity.MESSAGE_LIMIT for m in channel.messages)


@pytest.mark.asyncio
async def test_narration_still_posts_after_a_failed_call_update() -> None:
    channel = FakeChannel(fail=True)
    progress = ToolProgress(channel.send, interval=0.01)
    progress.add(_read("a.md"))
    await asyncio.sleep(0.05)
    channel.fail = False
    progress.add(_read("b.md"))
    progress.narrate("Still here.")
    await progress.close()
    assert [m.content for m in channel.messages] == ["Still here."]
