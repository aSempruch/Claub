import asyncio
import base64
import json
import os
import pytest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock
from claude_assistant.claude_process import AgentProcess, _apply_reply_sentinel
from claude_assistant.turn_events import Narration, ReplyPart, TextDelta, ToolUse, TurnResult


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    return ws


class TestAgentProcess:
    @pytest.mark.asyncio
    async def test_build_command_first_run(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        cmd = proc._build_command(session_id=None)
        assert "claude" in cmd
        assert "--input-format" in cmd
        assert "stream-json" in cmd
        assert "--resume" not in cmd
        assert "--include-partial-messages" in cmd, "one way to start a process: always streaming"

    @pytest.mark.asyncio
    async def test_build_command_resume(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        cmd = proc._build_command(session_id="uuid-123")
        assert "--resume" in cmd
        idx = cmd.index("--resume")
        assert cmd[idx + 1] == "uuid-123"

    @pytest.mark.asyncio
    async def test_build_command_names_no_agent(
        self, workspace: Path
    ) -> None:
        """The main prompt is not an --agent definition: it is in the appended prompt."""
        proc = AgentProcess(workspace=workspace, agent_name="journalist")
        cmd = proc._build_command(session_id=None)
        assert "--agent" not in cmd
        assert "--agents" not in cmd

    @pytest.mark.asyncio
    async def test_format_input_message(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        msg = proc._format_input("hello", session_id="default")
        parsed = json.loads(msg)
        assert parsed["type"] == "user"
        assert parsed["message"]["role"] == "user"
        assert parsed["message"]["content"] == "hello"
        assert parsed["session_id"] == "default"
        assert parsed["parent_tool_use_id"] is None

    def test_format_input_embeds_only_voice_attachment_images(self, workspace, tmp_path):
        root = tmp_path / "attachments"
        image_dir = root / "main" / "123"
        image_dir.mkdir(parents=True)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII="
        )
        image = image_dir / "screen.png"
        image.write_bytes(png)
        outside = tmp_path / "outside.png"
        outside.write_bytes(png)
        proc = AgentProcess(workspace=workspace, agent_name="main", read_roots=[root / "main"])
        payload = json.loads(proc._format_input("Look", "default", images=[image, outside]))
        blocks = payload["message"]["content"]
        assert len(blocks) == 2
        assert blocks[1]["source"] == {
            "type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode(),
        }
        assert "Image not loaded" in blocks[0]["text"]

    @pytest.mark.asyncio
    async def test_on_start_hooks_run_with_agent_env(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        marker = tmp_path / "marker.txt"
        hook = f'echo "$CLAUB_AGENT_NAME" > {marker}'
        proc = AgentProcess(
            workspace=workspace,
            agent_name="journalist",
            on_start_hooks=[hook],
        )
        await proc._run_hooks(proc.on_start_hooks, phase="on_start")
        assert marker.read_text().strip() == "journalist"

    @pytest.mark.asyncio
    async def test_on_stop_hooks_run(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        marker = tmp_path / "stopped.txt"
        hook = f"echo stopped > {marker}"
        proc = AgentProcess(
            workspace=workspace,
            agent_name="main",
            on_stop_hooks=[hook],
        )
        await proc._run_hooks(proc.on_stop_hooks, phase="on_stop")
        assert marker.read_text().strip() == "stopped"

    @pytest.mark.asyncio
    async def test_hook_failure_is_non_fatal(
        self, workspace: Path, caplog
    ) -> None:
        import logging
        caplog.set_level(logging.WARNING)
        proc = AgentProcess(
            workspace=workspace,
            agent_name="main",
            on_start_hooks=["false"],
        )
        await proc._run_hooks(proc.on_start_hooks, phase="on_start")
        assert any("on_start hook failed" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_hook_timeout(
        self, workspace: Path, caplog
    ) -> None:
        import logging
        caplog.set_level(logging.WARNING)
        proc = AgentProcess(
            workspace=workspace,
            agent_name="main",
            on_start_hooks=["sleep 30"],
            hook_timeout=0.5,
        )
        await proc._run_hooks(proc.on_start_hooks, phase="on_start")
        assert any("timed out" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_hooks_default_empty(self, workspace: Path) -> None:
        proc = AgentProcess(workspace=workspace, agent_name="main")
        assert proc.on_start_hooks == []
        assert proc.on_stop_hooks == []

    @pytest.mark.asyncio
    async def test_parse_init_event(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        event = {"type": "system", "subtype": "init", "session_id": "abc-123"}
        assert proc._parse_session_id(event) == "abc-123"

    @pytest.mark.asyncio
    async def test_parse_result_event(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        event = {"type": "result", "subtype": "success", "result": "hello"}
        assert proc._is_result_event(event)
        assert proc._extract_result(event) == "hello"

    @pytest.mark.asyncio
    async def test_parse_non_result_event(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        event = {"type": "assistant", "message": {}}
        assert not proc._is_result_event(event)

    @pytest.mark.asyncio
    async def test_build_command_is_strict_only_on_generated_config(
        self, workspace: Path
    ) -> None:
        # Without Claub's generated config the user's own MCP servers load beside the files
        # passed here. On generated config --strict-mcp-config confines the agent to them
        # (tests/test_claub_runtime.py), so connectors synced from the authenticated claude.ai
        # account (e.g. mcp__claude_ai_Gmail__*) never reach the tool list.
        proc = AgentProcess(
            workspace=workspace,
            agent_name="main",
            mcp_configs=[Path("/claub/config/mcp.json")],
        )
        cmd = proc._build_command(session_id=None)
        assert "--strict-mcp-config" not in cmd
        assert cmd[cmd.index("--mcp-config") + 1] == "/claub/config/mcp.json"
        assert "--strict-mcp-config" not in AgentProcess(workspace=workspace, agent_name="main")._build_command(None)

    @pytest.mark.asyncio
    async def test_build_command_disallowed_skills(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(
            workspace=workspace,
            agent_name="main",
            disallowed_skills=["amazon-browse", "deploy"],
        )
        cmd = proc._build_command(session_id=None)
        idx = cmd.index("--disallowedTools")
        disallowed = cmd[idx + 1:]
        # Stop at the next flag if any
        disallowed = [x for x in disallowed if not x.startswith("--")]
        assert "Skill(amazon-browse)" in disallowed
        assert "Skill(deploy)" in disallowed
        # No Agent(...) entries — agents are isolated via --agents flag
        assert not any(x.startswith("Agent(") for x in disallowed)

    @pytest.mark.asyncio
    async def test_build_command_with_effort(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace, effort="high")
        cmd = proc._build_command(session_id=None)
        assert "--effort" in cmd
        idx = cmd.index("--effort")
        assert cmd[idx + 1] == "high"

    @pytest.mark.asyncio
    async def test_build_command_without_effort(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        cmd = proc._build_command(session_id=None)
        assert "--effort" not in cmd

    @pytest.mark.asyncio
    async def test_env_includes_agent_name(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace, agent_name="journalist")
        env = proc._env()
        assert env["CLAUB_AGENT_NAME"] == "journalist"

    @pytest.mark.asyncio
    async def test_env_no_agent_name(
        self, workspace: Path
    ) -> None:
        proc = AgentProcess(workspace=workspace)
        env = proc._env()
        assert "CLAUB_AGENT_NAME" not in env

    @pytest.mark.asyncio
    async def test_env_compact_pct(self, workspace: Path) -> None:
        proc = AgentProcess(workspace=workspace, compact_pct=75)
        env = proc._env()
        assert env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] == "75"

    @pytest.mark.asyncio
    async def test_env_no_compact_pct(self, workspace: Path) -> None:
        proc = AgentProcess(workspace=workspace)
        env = proc._env()
        assert "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" not in env

    @pytest.mark.asyncio
    async def test_env_does_not_override_home(self, workspace: Path) -> None:
        import os
        proc = AgentProcess(workspace=workspace)
        env = proc._env()
        assert env["HOME"] == os.environ["HOME"]


class TestReadUntilResult:
    """Tests for _read_until_result collecting text across multi-turn responses."""

    def _make_proc(self, workspace: Path, lines: list[str]) -> AgentProcess:
        """Create an AgentProcess with a mock stdout that yields the given JSON lines."""
        proc = AgentProcess(workspace=workspace)
        proc._process = MagicMock()
        data = b"\n".join(l.encode() for l in lines) + b"\n"
        proc._process.stdout = asyncio.StreamReader()
        proc._process.stdout.feed_data(data)
        proc._process.stdout.feed_eof()
        return proc

    @pytest.mark.asyncio
    async def test_simple_result(self, workspace: Path) -> None:
        """Result with text in result field, no assistant events."""
        lines = [
            json.dumps({"type": "result", "result": "Hello!"}),
        ]
        proc = self._make_proc(workspace, lines)
        assert (await proc._read_until_result()).text == "Hello!"

    @pytest.mark.asyncio
    async def test_text_before_tool_call_then_empty_result(self, workspace: Path) -> None:
        """Text in assistant event, tool call, then empty result — text should be preserved."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Here is your morning brief."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {}}]}}),
            json.dumps({"type": "result", "result": ""}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert "Here is your morning brief." in result

    @pytest.mark.asyncio
    async def test_text_before_tool_call_with_trailing_text(self, workspace: Path) -> None:
        """Text before tool call, then more text after — both should appear."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Here is a haiku."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Written to file."}]}}),
            json.dumps({"type": "result", "result": "Written to file."}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert "Here is a haiku." in result
        assert "Written to file." in result

    @pytest.mark.asyncio
    async def test_result_already_has_all_text(self, workspace: Path) -> None:
        """When result already contains the text, don't duplicate it."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello!"}]}}),
            json.dumps({"type": "result", "result": "Hello!"}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert result == "Hello!"

    @pytest.mark.asyncio
    async def test_session_id_still_captured(self, workspace: Path) -> None:
        """Init events should still set session_id."""
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-abc"}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hi"}]}}),
            json.dumps({"type": "result", "result": "Hi"}),
        ]
        proc = self._make_proc(workspace, lines)
        await proc._read_until_result()
        assert proc._session_id == "sess-abc"

    @pytest.mark.asyncio
    async def test_init_reports_the_granted_connected_servers_tools(self, workspace: Path) -> None:
        """The servers that connected, by bare name and sorted; one Claub did not give it (claub) is reported."""
        init = {"type": "system", "subtype": "init", "session_id": "s", "tools": [
            "Read", "mcp__google__gmail_search", "mcp__google__calendar_list", "mcp__claub__send",
            "mcp__notion__search", "mcp__google_rhs__x"],
            "mcp_servers": [{"name": "google", "status": "connected"}, {"name": "notion", "status": "pending"},
                            {"name": "claub", "status": "connected"}, {"name": "google_rhs", "status": "connected"}]}
        lines = [json.dumps(init), json.dumps({"type": "result", "result": "Hi"})]
        proc = self._make_proc(workspace, lines)
        seen: list[tuple] = []
        proc.on_tools = lambda tools, reported, narrowed: seen.append((tools, reported, narrowed))
        proc.granted_mcp = {"mcpServers": {"google": {}, "notion": {}, "google_rhs": {}}}
        await proc._read_until_result()
        assert seen == [({"claub": ["send"], "google": ["calendar_list", "gmail_search"], "google_rhs": ["x"]},
                         frozenset({"claub"}), {})]

    @pytest.mark.asyncio
    async def test_every_connected_server_is_reported_but_harness_and_partial_ones(self, workspace: Path) -> None:
        """At every init, with no grants file too: the user's own servers by the name their tools carry
        (Review Focus 3), a connected one without tools as []; harness servers are skipped, and those its grant
        narrows (whose init lists only what the grant leaves) come apart, to add to what is known of them rather
        than replace it. The ones Claub did not give it are reported."""
        init = {"type": "system", "subtype": "init", "session_id": "s", "tools": [
            "Read", "mcp__plugin_playwright_playwright__browser_click", "mcp__memory__search",
            "mcp__glean__search", "mcp__google__calendar_list"],
            "mcp_servers": [{"name": "plugin:playwright:playwright", "status": "connected"},
                            {"name": "memory", "status": "connected"}, {"name": "glean", "status": "connected"},
                            {"name": "quiet", "status": "connected"}, {"name": "google", "status": "connected"}]}
        lines = [json.dumps(init), json.dumps({"type": "result", "result": "Hi"})]
        proc = self._make_proc(workspace, lines)
        seen: list[tuple] = []
        proc.on_tools = lambda tools, reported, narrowed: seen.append((tools, reported, narrowed))
        proc.granted_mcp = {"mcpServers": {"google": {}}}
        proc.mcp_servers_narrowed = frozenset({"glean"})
        await proc._read_until_result()
        assert seen == [({"plugin_playwright_playwright": ["browser_click"], "quiet": [],
                          "google": ["calendar_list"]},
                         frozenset({"plugin_playwright_playwright", "quiet", "glean"}), {"glean": ["search"]})]

    @pytest.mark.asyncio
    async def test_multiple_text_blocks_across_turns(self, workspace: Path) -> None:
        """Multiple text blocks across multiple turns with tool calls between."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Part 1"}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Write", "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Part 2"}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Edit", "input": {}}]}}),
            json.dumps({"type": "result", "result": ""}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert "Part 1" in result
        assert "Part 2" in result

    @pytest.mark.asyncio
    async def test_reply_sentinel_strips_scratch(self, workspace: Path) -> None:
        """[REPLY] marker discards everything before it."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Let me think about this..."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Found it.\n\n[REPLY]\nThe answer is 42."}]}}),
            json.dumps({"type": "result", "result": "Found it.\n\n[REPLY]\nThe answer is 42."}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert result == "The answer is 42."
        assert "Let me think" not in result
        assert "Found it." not in result

    @pytest.mark.asyncio
    async def test_reply_sentinel_last_occurrence_wins(self, workspace: Path) -> None:
        """If [REPLY] appears multiple times, only text after the last one is sent."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "[REPLY]\nDraft 1"}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "[REPLY]\nFinal answer"}]}}),
            json.dumps({"type": "result", "result": "[REPLY]\nFinal answer"}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert result == "Final answer"
        assert "Draft 1" not in result

    @pytest.mark.asyncio
    async def test_no_sentinel_returns_full_text(self, workspace: Path) -> None:
        """Without [REPLY], current behavior is preserved — everything is sent."""
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "First part."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Second part."}]}}),
            json.dumps({"type": "result", "result": "Second part."}),
        ]
        proc = self._make_proc(workspace, lines)
        result = (await proc._read_until_result()).text
        assert "First part." in result
        assert "Second part." in result

    @pytest.mark.asyncio
    async def test_main_chain_text_deltas_are_reported_as_events(self, workspace: Path) -> None:
        """Only text deltas of the main chain stream; text blocks are separated."""
        def stream(event: dict, parent: str | None = None) -> str:
            return json.dumps({"type": "stream_event", "event": event, "parent_tool_use_id": parent})

        def text(value: str, parent: str | None = None) -> str:
            return stream({"type": "content_block_delta", "delta": {"type": "text_delta", "text": value}}, parent)

        lines = [
            stream({"type": "content_block_start", "content_block": {"type": "thinking"}}),
            stream({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
            stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}),
            text("Let me "),
            text("check."),
            text("SUBAGENT", parent="t1"),
            stream({"type": "content_block_start", "content_block": {"type": "tool_use"}}),
            stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}),
            text("Done."),
            json.dumps({"type": "result", "result": "Done."}),
        ]
        events: list = []
        proc = self._make_proc(workspace, lines)
        assert (await proc._read_until_result(on_event=events.append)).text == "Done."
        from claude_assistant.turn_events import Thinking
        assert events.pop(0) == Thinking()  # a phase signal only
        assert all(isinstance(event, TextDelta) for event in events)
        assert "".join(event.text for event in events) == "Let me check.\n\nDone."

    @pytest.mark.asyncio
    async def test_stream_events_leave_a_reply_read_without_callbacks_unchanged(self, workspace: Path) -> None:
        """The debug CLI reads with no callbacks: the partial-message events every process now gets change nothing."""
        def stream(event: dict) -> str:
            return json.dumps({"type": "stream_event", "event": event})

        plain = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking."}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Read",
                                                                       "input": {}}]}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Found it."}]}}),
            json.dumps({"type": "result", "result": "Found it."}),
        ]
        streamed = [
            stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}),
            stream({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Looking."}}),
            plain[0],
            stream({"type": "content_block_start", "content_block": {"type": "tool_use"}}),
            plain[1],
            stream({"type": "content_block_start", "content_block": {"type": "text", "text": ""}}),
            stream({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Found it."}}),
            plain[2], plain[3],
        ]
        without = await self._make_proc(workspace, plain)._read_until_result()
        assert await self._make_proc(workspace, streamed)._read_until_result() == without
        assert without == TurnResult("Looking.\n\nFound it.", reply="Found it.", narration=("Looking.",))

    @pytest.mark.asyncio
    async def test_failing_text_consumer_does_not_break_the_reader(self, workspace: Path) -> None:
        lines = [
            json.dumps({"type": "stream_event", "event": {
                "type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}}}),
            json.dumps({"type": "result", "result": "Hi"}),
        ]

        def fail(event) -> None:
            raise ValueError("consumer bug")

        proc = self._make_proc(workspace, lines)
        assert (await proc._read_until_result(on_event=fail)).text == "Hi"

    @pytest.mark.asyncio
    async def test_each_tool_call_is_reported_once(self, workspace: Path) -> None:
        def tool(id_: str, name: str, parent: str | None = None, **tool_input) -> str:
            return json.dumps({"type": "assistant", "parent_tool_use_id": parent, "message": {
                "content": [{"type": "tool_use", "id": id_, "name": name, "input": tool_input}]}})

        lines = [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Checking."}]}}),
            tool("t1", "Read", file_path="a.md"),
            tool("t1", "Read", file_path="a.md"),
            tool("t2", "Grep", parent="t9", pattern="x"),
            json.dumps({"type": "result", "result": "Done."}),
        ]
        events: list = []
        proc = self._make_proc(workspace, lines)
        result = await proc._read_until_result(on_event=events.append)
        assert [e for e in events if isinstance(e, ToolUse)] == [
            ToolUse("Read", {"file_path": "a.md"}, False), ToolUse("Grep", {"pattern": "x"}, True)]
        assert "Checking." in result.text

    @pytest.mark.asyncio
    async def test_a_tool_result_ends_its_call(self, workspace: Path) -> None:
        from claude_assistant.turn_events import ToolDone

        lines = [
            self._block({"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}),
            self._block({"type": "tool_use", "id": "t2", "name": "Read", "input": {}}),
            json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}),
            json.dumps({"type": "result", "result": "Hi"}),
        ]
        events: list = []
        await self._make_proc(workspace, lines)._read_until_result(on_event=events.append)
        assert events == [ToolUse("Bash", {}), ToolUse("Read", {}), ToolDone("t1")]
        assert [e.id for e in events] == ["t1", "t2", "t1"]

    @pytest.mark.asyncio
    async def test_failing_tool_consumer_does_not_break_the_reader(self, workspace: Path) -> None:
        lines = [
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}}),
            json.dumps({"type": "result", "result": "Hi"}),
        ]

        def fail(event) -> None:
            raise ValueError("consumer bug")

        proc = self._make_proc(workspace, lines)
        assert (await proc._read_until_result(on_event=fail)).text == "Hi"

    @staticmethod
    def _block(block: dict, parent: str | None = None) -> str:
        return json.dumps({"type": "assistant", "parent_tool_use_id": parent,
                           "message": {"content": [block]}})

    @pytest.mark.asyncio
    async def test_text_before_each_tool_call_is_reported_as_narration(self, workspace: Path) -> None:
        """Text before a tool call is narration; the reply is the text after the last one."""
        def text(value: str) -> str:
            return self._block({"type": "text", "text": value})

        def tool(id_: str, parent: str | None = None) -> str:
            return self._block({"type": "tool_use", "id": id_, "name": "Read", "input": {}}, parent)

        lines = [
            text("I'll look."),
            text("Starting with notes."),
            tool("t1"),
            tool("t1"),
            tool("t2", parent="t1"),
            text("Now the config."),
            tool("t3"),
            text("All done."),
            json.dumps({"type": "result", "result": "All done."}),
        ]
        events: list = []
        proc = self._make_proc(workspace, lines)
        result = await proc._read_until_result(on_event=events.append)
        assert events == [
            Narration("I'll look.\n\nStarting with notes."), ToolUse("Read", {}, False), ToolUse("Read", {}, True),
            Narration("Now the config."), ToolUse("Read", {}, False),
        ]
        assert result.reply == "All done."
        assert result.narration == ("I'll look.\n\nStarting with notes.", "Now the config.")
        assert result.text == result.said == "I'll look.\n\nStarting with notes.\n\nNow the config.\n\nAll done."

    @pytest.mark.asyncio
    async def test_reply_scratch_does_not_drop_narration_from_what_is_archived(self, workspace: Path) -> None:
        """``[REPLY]`` drops scratch within a piece: narration the user saw before a tool call is still said."""
        lines = [
            self._block({"type": "text", "text": "Let me look."}),
            self._block({"type": "tool_use", "id": "t1", "name": "Read", "input": {}}),
            self._block({"type": "text", "text": "scratch [REPLY] The answer."}),
            json.dumps({"type": "result", "result": "scratch [REPLY] The answer."}),
        ]
        result = await self._make_proc(workspace, lines)._read_until_result()
        assert result.reply == "The answer."   # what is posted after the narration
        assert result.text == "The answer."    # what a turn nobody showed posts
        assert result.said == "Let me look.\n\nThe answer."

    @pytest.mark.asyncio
    async def test_narration_is_sent_when_the_tool_call_starts(self, workspace: Path) -> None:
        """With partial messages, narration does not wait for the tool input to stream."""
        lines = [
            self._block({"type": "text", "text": "Writing the file."}),
            json.dumps({"type": "stream_event", "event": {
                "type": "content_block_start", "content_block": {"type": "tool_use"}}}),
            json.dumps({"type": "stream_event", "event": {
                "type": "content_block_delta", "delta": {"type": "input_json_delta"}}}),
            self._block({"type": "tool_use", "id": "t1", "name": "Write", "input": {}}),
            json.dumps({"type": "result", "result": "Written."}),
        ]
        events: list[str] = []
        proc = AgentProcess(workspace=workspace, agent_name="test")
        proc._process = MagicMock()
        proc._process.stdout = stdout = asyncio.StreamReader()
        turn = asyncio.create_task(proc._read_until_result(
            on_event=lambda event: events.append(f"text:{event.text}" if isinstance(event, Narration) else "tool"),
        ))
        stdout.feed_data((lines[0] + "\n" + lines[1] + "\n").encode())
        for _ in range(5):
            await asyncio.sleep(0)
        # Narrated once the content_block_start (2nd line) is read, before the tool_use (4th) has come.
        assert events == ["text:Writing the file."]
        stdout.feed_data(("\n".join(lines[2:]) + "\n").encode())
        result = await asyncio.wait_for(turn, 1)
        assert events == ["text:Writing the file.", "tool"]
        assert result.reply == "Written."

    @pytest.mark.asyncio
    async def test_reply_is_empty_when_all_text_was_narrated(self, workspace: Path) -> None:
        lines = [
            self._block({"type": "text", "text": "Checking."}),
            self._block({"type": "tool_use", "id": "t1", "name": "Read", "input": {}}),
            json.dumps({"type": "result", "result": "Checking."}),
        ]
        events: list = []
        proc = self._make_proc(workspace, lines)
        assert await proc._read_until_result(on_event=events.append) == TurnResult(
            "Checking.", reply="", narration=("Checking.",))
        assert events == [Narration("Checking."), ToolUse("Read", {}, False)]


class TestContextPct:
    """Context-window usage derived from stream events, for the webhook name tag."""

    def _make_proc(self, workspace: Path, lines: list[str]) -> AgentProcess:
        proc = AgentProcess(workspace=workspace)
        proc._process = MagicMock()
        proc._process.stdout = asyncio.StreamReader()
        proc._process.stdout.feed_data(b"\n".join(l.encode() for l in lines) + b"\n")
        proc._process.stdout.feed_eof()
        return proc

    @staticmethod
    def _assistant(usage: dict, **extra) -> str:
        msg = {"content": [{"type": "text", "text": "hi"}],
               "model": "claude-opus-5", "usage": usage}
        return json.dumps({"type": "assistant", "message": msg, **extra})

    @staticmethod
    def _result(windows: dict[str, int] | None = {"claude-opus-5": 200000}) -> str:
        event: dict = {"type": "result", "result": "hi",
                       # Cumulative turn total — deliberately huge, must be ignored.
                       "usage": {"input_tokens": 500_000}}
        if windows is not None:
            event["modelUsage"] = {m: {"contextWindow": w} for m, w in windows.items()}
        return json.dumps(event)

    @pytest.mark.asyncio
    async def test_input_only_formula_over_reported_window(self, workspace: Path) -> None:
        """Matches the CLI statusline: input + both cache legs, no output tokens."""
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 10, "cache_creation_input_tokens": 1_990,
                             "cache_read_input_tokens": 38_000, "output_tokens": 9_999}),
            self._result(),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(20.0)
        assert proc.turn_model == "claude-opus-5"

    @pytest.mark.asyncio
    async def test_uses_last_assistant_not_cumulative_result_usage(self, workspace: Path) -> None:
        """result.usage sums every API call of the turn and would overshoot wildly."""
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 20_000}),
            self._assistant({"input_tokens": 60_000}),
            self._result(),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(30.0)

    @pytest.mark.asyncio
    async def test_subagent_usage_ignored(self, workspace: Path) -> None:
        """A subagent's context is its own; reporting it would misstate ours."""
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 40_000}),
            self._assistant({"input_tokens": 180_000}, parent_tool_use_id="toolu_1"),
            self._result(),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(20.0)

    @pytest.mark.asyncio
    async def test_extended_context_window_read_from_cli(self, workspace: Path) -> None:
        """1M-context models must not be scored against a hardcoded 200k."""
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 100_000}),
            self._result({"claude-opus-5": 1_000_000}),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(10.0)

    @pytest.mark.asyncio
    async def test_none_when_window_unknown(self, workspace: Path) -> None:
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 40_000}),
            self._result(None),
        ])
        await proc._read_until_result()
        assert proc.context_pct is None

    @pytest.mark.asyncio
    async def test_none_before_any_turn_completes(self, workspace: Path) -> None:
        assert AgentProcess(workspace=workspace).context_pct is None

    @staticmethod
    def _compact_boundary(post_tokens: int) -> str:
        return json.dumps({"type": "system", "subtype": "compact_boundary",
                           "compact_metadata": {"trigger": "manual", "pre_tokens": 90_000,
                                                "post_tokens": post_tokens}})

    @pytest.mark.asyncio
    async def test_compact_turn_reports_the_summary_size(self, workspace: Path) -> None:
        """A /compact turn makes no call after compacting; the reading is not left stale."""
        proc = self._make_proc(workspace, [
            self._assistant({"input_tokens": 90_000}),
            self._compact_boundary(4_000),
            self._result(),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(2.0)

    @pytest.mark.asyncio
    async def test_calls_after_an_automatic_compaction_report_the_context(self, workspace: Path) -> None:
        proc = self._make_proc(workspace, [
            self._compact_boundary(4_000),
            self._assistant({"input_tokens": 10_000}),
            self._result(),
        ])
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(5.0)

    @pytest.mark.asyncio
    async def test_compact_boundary_without_post_tokens_clears_stale_context(self, workspace: Path) -> None:
        proc = self._make_proc(workspace, [
            json.dumps({"type": "system", "subtype": "compact_boundary",
                        "compact_metadata": {"trigger": "manual", "pre_tokens": 90_000}}),
            self._result(),
        ])
        proc._context_pct = 27.0
        await proc._read_until_result()
        assert proc.context_pct is None

    @pytest.mark.asyncio
    async def test_local_claude_falls_back_to_endpoint_context_window(self, workspace: Path) -> None:
        from claude_assistant.local_process import LocalClaudeProcess, LocalEndpoint

        endpoint = LocalEndpoint(base_url="http://127.0.0.1:9400/llm/c_1", token="tok",
                                 model="qwen4", label="Qwen4", context=100_000, output=8192)
        proc = LocalClaudeProcess(workspace=workspace, agent_name="testagent", model="local/qwen4", local=endpoint)
        proc._process = MagicMock()
        proc._process.stdout = asyncio.StreamReader()
        proc._process.stdout.feed_data(("\n".join([
            self._compact_boundary(4_000),
            self._result(None),
        ]) + "\n").encode())
        proc._process.stdout.feed_eof()
        await proc._read_until_result()
        assert proc.context_pct == pytest.approx(4.0)


class TestInactivityTimeout:
    """`_read_until_result` should raise if the stream stays silent too long."""

    @pytest.mark.asyncio
    async def test_silent_stream_raises(self, workspace: Path) -> None:
        proc = AgentProcess(workspace=workspace, agent_name="testagent")
        proc._process = MagicMock()
        proc._process.stdout = asyncio.StreamReader()

        with pytest.raises(RuntimeError, match="silent"):
            await proc._read_until_result(inactivity_timeout=0.05)

    @pytest.mark.asyncio
    async def test_slow_stream_within_timeout_succeeds(self, workspace: Path) -> None:
        """Events arriving slower than inactivity_timeout should still complete."""
        proc = AgentProcess(workspace=workspace, agent_name="testagent")
        proc._process = MagicMock()
        proc._process.stdout = asyncio.StreamReader()

        async def feeder():
            await asyncio.sleep(0.02)
            proc._process.stdout.feed_data(
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}}).encode() + b"\n"
            )
            await asyncio.sleep(0.02)
            proc._process.stdout.feed_data(
                json.dumps({"type": "result", "result": "hi"}).encode() + b"\n"
            )
            proc._process.stdout.feed_eof()

        feeder_task = asyncio.create_task(feeder())
        try:
            result = await proc._read_until_result(inactivity_timeout=0.5)
            assert result.text == "hi"
        finally:
            await feeder_task


class TestInterrupt:
    """interrupt() ends the running turn through the stream-json control channel."""

    @pytest.mark.asyncio
    async def test_interrupt_writes_control_request_and_turn_returns(self, workspace: Path) -> None:
        proc = AgentProcess(workspace=workspace, agent_name="voice")
        proc._process = MagicMock()
        proc._process.returncode = None
        proc._ready.set()
        written: list[dict] = []
        stdout = asyncio.StreamReader()
        proc._process.stdout = stdout
        proc._process.stdin = MagicMock()
        proc._process.stdin.drain = AsyncMock()

        def capture(data: bytes) -> None:
            message = json.loads(data)
            written.append(message)
            if message.get("type") == "control_request":
                # What Claude Code 2.1.283 emits for an interrupted turn.
                for event in (
                    {"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"]}},
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "partial"}]}},
                    {"type": "result", "subtype": "error_during_execution", "is_error": True},
                ):
                    stdout.feed_data(json.dumps(event).encode() + b"\n")

        proc._process.stdin.write = capture
        assert not await proc.interrupt()  # idle: nothing written
        assert written == []
        turn = asyncio.create_task(proc.send_message("long"))
        await asyncio.sleep(0)
        assert proc.busy
        assert await proc.interrupt()
        assert (await asyncio.wait_for(turn, 1)).text == "partial"
        assert written[1]["request"] == {"subtype": "interrupt"}
        assert not proc.busy


class TestSteer:
    """steer() adds a chat message to the running turn over stream-json stdin."""

    def _make_proc(self, workspace: Path, on_write) -> tuple[AgentProcess, list[dict]]:
        proc = AgentProcess(workspace=workspace, agent_name="main")
        proc._process = MagicMock()
        proc._process.returncode = None
        proc._ready.set()
        written: list[dict] = []
        stdout = asyncio.StreamReader()
        proc._process.stdout = stdout
        proc._process.stdin = MagicMock()
        proc._process.stdin.drain = AsyncMock()

        def feed(*events: dict) -> None:
            for event in events:
                stdout.feed_data(json.dumps(event).encode() + b"\n")

        def capture(data: bytes) -> None:
            message = json.loads(data)
            written.append(message)
            on_write(message, feed)

        proc._process.stdin.write = capture
        return proc, written

    @staticmethod
    def _replay(message: dict) -> dict:
        return {"type": "user", "isReplay": True, "uuid": message.get("uuid"), "message": message["message"]}

    @pytest.mark.asyncio
    async def test_steer_joins_the_running_turn(self, workspace: Path) -> None:
        def on_write(message, feed):
            if "uuid" not in message:
                feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]}})
            else:
                # What Claude Code 2.1.283 emits: the steer is echoed after the
                # tool result and answered within the same turn.
                feed(self._replay(message),
                     {"type": "assistant", "message": {"content": [{"type": "text", "text": "steered"}]}},
                     {"type": "result", "result": "steered"})

        proc, written = self._make_proc(workspace, on_write)
        assert not await proc.steer("early")  # idle: nothing written
        turn = asyncio.create_task(proc.send_message("work", steerable=True))
        await asyncio.sleep(0)
        taken = []
        assert await proc.steer("change of plan", lambda accepted: taken.append(proc.steers_waiting))
        assert not taken  # written, not read yet
        assert (await asyncio.wait_for(turn, 1)).text == "steered"
        assert taken == [0]
        assert written[1]["message"]["content"] == "change of plan"
        assert written[1]["uuid"]
        assert not await proc.steer("after")
        assert len(written) == 2

    @pytest.mark.asyncio
    async def test_late_steer_runs_as_follow_up_and_replies_join(self, workspace: Path) -> None:
        def on_write(message, feed):
            if "uuid" not in message:
                feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "first"}]}})
            else:
                # The first turn had already finished its last tool call, so the
                # CLI ends it and answers the steer as its own turn.
                feed({"type": "result", "result": "first"},
                     self._replay(message),
                     {"type": "assistant", "message": {"content": [{"type": "text", "text": "second"}]}},
                     {"type": "result", "result": "second"})

        proc, _ = self._make_proc(workspace, on_write)
        events = []
        turn = asyncio.create_task(proc.send_message("work", steerable=True, on_event=events.append))
        await asyncio.sleep(0)
        assert await proc.steer("one more thing", lambda accepted: events.append("taken"))
        assert (await asyncio.wait_for(turn, 1)).text == "first\n\nsecond"
        assert not proc.busy
        assert not proc._unconsumed_steers
        assert events == [ReplyPart("first"), "taken"]  # what was written first is closed off before the message

    @pytest.mark.asyncio
    async def test_an_answer_before_a_tool_call_stays_in_the_reply(self, workspace: Path) -> None:
        answer = "Set DNS 1 on the router. " * 40
        answer = answer.strip()

        def text(t):
            return {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}}

        def tool(i):
            return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": "Bash", "input": {}}]}}

        def on_write(message, feed):
            if "uuid" not in message:
                feed(text("Looking."), tool("t1"), text(answer), tool("t2"), text("Noted."))
            else:
                feed({"type": "result", "result": "Noted."}, self._replay(message), text("Second."),
                     {"type": "result", "result": "Second."})

        proc, _ = self._make_proc(workspace, on_write)
        events = []
        turn = asyncio.create_task(proc.send_message("work", steerable=True, on_event=events.append))
        await asyncio.sleep(0)
        assert await proc.steer("one more thing")
        result = await asyncio.wait_for(turn, 1)
        assert result.reply == f"{answer}\n\nNoted.\n\nSecond."
        assert result.narration == ("Looking.",)
        # Each piece is shown once while the turn runs.
        assert [e for e in events if isinstance(e, (Narration, ReplyPart))] == [
            Narration("Looking."), ReplyPart(answer), ReplyPart("Noted.")]

    @pytest.mark.asyncio
    async def test_turn_that_is_not_steerable_refuses(self, workspace: Path) -> None:
        proc, written = self._make_proc(workspace, lambda message, feed: None)
        turn = asyncio.create_task(proc.send_message("scheduled work"))
        await asyncio.sleep(0)
        assert proc.busy
        assert not await proc.steer("chat")
        proc._process.stdout.feed_data(json.dumps({"type": "result", "result": "done"}).encode() + b"\n")
        assert (await asyncio.wait_for(turn, 1)).text == "done"
        assert len(written) == 1

    def test_command_replays_user_messages(self, workspace: Path) -> None:
        assert "--replay-user-messages" in AgentProcess(workspace=workspace)._build_command(None)

    @pytest.mark.asyncio
    async def test_steer_backgrounds_blocking_foreground_task_after_grace(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import claude_assistant.claude_process as cp
        monkeypatch.setattr(cp, "STEER_BACKGROUND_GRACE_S", 0.05)
        bg_requested = asyncio.Event()
        steer_msg: list[dict] = []

        def on_write(message, feed):
            if "uuid" in message:
                steer_msg.append(message)
            elif message.get("type") == "control_request" and message.get("request", {}).get("subtype") == "background_tasks":
                bg_requested.set()
                feed(self._replay(steer_msg[0]), {"type": "result", "result": "steered after background"})

        proc, written = self._make_proc(workspace, on_write)
        turn = asyncio.create_task(proc.send_message("work", steerable=True))
        await asyncio.sleep(0)
        proc._track_task({"task_id": "t-fg", "subtype": "task_started", "description": "long build",
                          "task_type": "local_bash", "is_backgrounded": False, "tool_use_id": "tu-1"})
        assert await proc.steer("actually stop and check logs")
        await asyncio.wait_for(bg_requested.wait(), timeout=1.0)
        assert (await asyncio.wait_for(turn, 1.0)).text == "steered after background"
        assert any(m.get("type") == "control_request" and m.get("request", {}).get("subtype") == "background_tasks"
                   for m in written)

    @pytest.mark.asyncio
    async def test_steer_does_not_background_when_consumed_within_grace_or_no_foreground_task(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import claude_assistant.claude_process as cp
        monkeypatch.setattr(cp, "STEER_BACKGROUND_GRACE_S", 0.05)

        def on_write(message, feed):
            if "uuid" in message:
                feed(self._replay(message), {"type": "result", "result": "fast"})

        proc, written = self._make_proc(workspace, on_write)
        turn = asyncio.create_task(proc.send_message("work", steerable=True))
        await asyncio.sleep(0)
        proc._track_task({"task_id": "t-fg", "subtype": "task_started", "description": "quick",
                          "task_type": "local_bash", "is_backgrounded": False, "tool_use_id": "tu-1"})
        assert await proc.steer("fast steer")
        assert (await asyncio.wait_for(turn, 1.0)).text == "fast"
        await asyncio.sleep(0.1)
        assert not any(m.get("type") == "control_request" for m in written)

        # Without a foreground task, waiting past the grace still sends no background_tasks request.
        proc2, written2 = self._make_proc(workspace, lambda m, f: None)
        turn2 = asyncio.create_task(proc2.send_message("work", steerable=True))
        await asyncio.sleep(0)
        assert await proc2.steer("no fg")
        await asyncio.sleep(0.1)
        proc2._process.stdout.feed_data(json.dumps(self._replay(written2[-1])).encode() + b"\n")
        proc2._process.stdout.feed_data(json.dumps({"type": "result", "result": "done"}).encode() + b"\n")
        await asyncio.wait_for(turn2, 1.0)
        assert not any(m.get("type") == "control_request" for m in written2)

    @pytest.mark.asyncio
    async def test_context_overflow_raises_before_tools_and_not_after(self, workspace: Path) -> None:
        from claude_assistant.agent_process import ContextOverflow

        def overflow_write(message, feed):
            feed({"type": "result", "is_error": True, "result": "Prompt is too long"})

        proc, _ = self._make_proc(workspace, overflow_write)
        with pytest.raises(ContextOverflow):
            await proc.send_message("hi")

        def overflow_after_tool(message, feed):
            feed(
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}},
                {"type": "result", "is_error": True, "result": "Prompt is too long"},
            )

        proc2, _ = self._make_proc(workspace, overflow_after_tool)
        res = await proc2.send_message("hi")
        assert res.text == "Prompt is too long"


class TestSendMessageRaw:
    """send_message(raw=...) controls the first-message time prefix."""

    def _make_proc(self, workspace: Path) -> tuple[AgentProcess, list[str]]:
        proc = AgentProcess(workspace=workspace, agent_name="testagent")
        proc._process = MagicMock()
        proc._process.returncode = None  # is_alive: a bare MagicMock reads as exited
        proc._ready.set()
        proc._first_message = True
        written: list[str] = []

        def capture(data: bytes) -> None:
            written.append(data.decode())

        proc._process.stdin = MagicMock()
        proc._process.stdin.write = capture
        proc._process.stdin.drain = AsyncMock()
        proc._process.stdout = asyncio.StreamReader()
        proc._process.stdout.feed_data(
            json.dumps({"type": "result", "result": "done"}).encode() + b"\n"
        )
        proc._process.stdout.feed_eof()
        return proc, written

    @pytest.mark.asyncio
    async def test_raw_skips_prefix_and_preserves_first_message(self, workspace: Path) -> None:
        proc, written = self._make_proc(workspace)
        await proc.send_message("/compact", raw=True)
        payload = json.loads(written[0])
        assert payload["message"]["content"] == "/compact"
        # The prefix is reserved for the next real message.
        assert proc._first_message is True

    @pytest.mark.asyncio
    async def test_non_raw_adds_prefix_and_consumes_first_message(self, workspace: Path) -> None:
        proc, written = self._make_proc(workspace)
        await proc.send_message("hello", raw=False)
        payload = json.loads(written[0])
        assert payload["message"]["content"].endswith("hello")
        assert payload["message"]["content"].startswith("[current time:")
        assert proc._first_message is False

    @pytest.mark.asyncio
    async def test_changed_notes_are_named_by_absolute_path(self, workspace: Path, tmp_path: Path) -> None:
        import time as time_module
        from claude_assistant.instructions import ChainTopic
        repo = tmp_path / "repo"
        repo.mkdir()
        proc = AgentProcess(workspace=workspace, cwd=repo, agent_name="main")
        chain = [ChainTopic("Main", "main-000000"), ChainTopic("Trips", "trips-abc123")]
        proc._started_at = time_module.time() - 60
        for folder in ("main-000000", "trips-abc123"):
            (workspace / "topics" / folder / "memory").mkdir(parents=True)
            (workspace / "topics" / folder / "memory" / "note.md").write_text("new")
        assert proc._changed_notes(chain) == [
            str(workspace / "topics/main-000000/memory/note.md"), str(workspace / "topics/trips-abc123/memory/note.md"),
        ]

    @pytest.mark.asyncio
    async def test_every_message_carries_the_topic_header(self, workspace: Path) -> None:
        """Topic, folder, and the notes changed since the process started, on each non-raw message."""
        import time as time_module
        from claude_assistant.instructions import ChainTopic
        proc, written = self._make_proc(workspace)
        proc.topic_chain = [ChainTopic("Main"), ChainTopic("Trips", "trips-abc123")]
        proc._started_at = time_module.time() - 60
        old = workspace / "topics/trips-abc123/memory/old.md"
        old.parent.mkdir(parents=True)
        old.write_text("old")
        os.utime(old, (proc._started_at - 10, proc._started_at - 10))
        (workspace / "memory").mkdir()
        (workspace / "memory/new.md").write_text("new")
        await proc.send_message("hello", raw=False)
        content = json.loads(written[0])["message"]["content"]
        assert f"[topic: Main > Trips | folder: {workspace / 'topics/trips-abc123'}]" in content
        # By full path: the process's working directory need not be the workspace.
        assert f"[notes changed since this session began: {workspace / 'memory/new.md'}]" in content
        assert content.endswith("] hello")
        proc._process.stdout = asyncio.StreamReader()
        proc._lines = None  # a new process's output, as start() gives it
        proc._process.stdout.feed_data(json.dumps({"type": "result", "result": "done"}).encode() + b"\n")
        proc._process.stdout.feed_eof()
        await proc.send_message("again", raw=False)
        second = json.loads(written[1])["message"]["content"]
        assert second.startswith("[topic: Main > Trips") and "current time" not in second


class TestApplyReplySentinel:
    """Direct unit tests for the sentinel-stripping helper."""

    def test_no_sentinel(self) -> None:
        assert _apply_reply_sentinel("plain text") == "plain text"

    def test_sentinel_strips_prefix(self) -> None:
        assert _apply_reply_sentinel("scratch\n[REPLY]\nfinal") == "final"

    def test_last_occurrence_wins(self) -> None:
        assert _apply_reply_sentinel("[REPLY] draft\n[REPLY] real") == "real"

    def test_strips_surrounding_whitespace(self) -> None:
        assert _apply_reply_sentinel("x\n[REPLY]\n\n  hello  \n") == "hello"

    def test_empty_after_sentinel(self) -> None:
        assert _apply_reply_sentinel("scratch\n[REPLY]") == ""


class _SlowStdout:
    """readline() stalls `delay` seconds once, then yields queued lines."""

    def __init__(self, delay: float, lines: list[bytes]) -> None:
        self.delay = delay
        self.lines = list(lines)
        self._stalled = False

    async def readline(self) -> bytes:
        if not self._stalled:
            self._stalled = True
            await asyncio.sleep(self.delay)
        return self.lines.pop(0) if self.lines else b""


def _result_line(text: str) -> bytes:
    return json.dumps({"type": "result", "result": text}).encode() + b"\n"


@pytest.mark.asyncio
async def test_inactivity_timeout_raises_on_a_silent_stream(tmp_path):
    """No turn is exempt: agent messaging, which once blocked silently, is gone."""
    process = AgentProcess(workspace=tmp_path)
    process._process = SimpleNamespace(
        stdout=_SlowStdout(0.3, [_result_line("hi")]), stderr=None, returncode=None
    )
    with pytest.raises(RuntimeError, match="silent"):
        await process._read_until_result(inactivity_timeout=0.05)


@pytest.mark.asyncio
async def test_wait_until_idle_blocks_until_turn_finishes(tmp_path):
    """Draining must observe the FIFO stream lock, not poll `busy`."""
    process = AgentProcess(workspace=tmp_path)
    order: list[str] = []

    async def turn() -> None:
        async with process._lock:
            await asyncio.sleep(0.05)
            order.append("turn")

    async def drain() -> None:
        await process.wait_until_idle()
        order.append("idle")

    task = asyncio.create_task(turn())
    await asyncio.sleep(0)  # let the turn take the lock first
    await asyncio.gather(task, drain())
    assert order == ["turn", "idle"]


@pytest.mark.asyncio
async def test_wait_until_idle_returns_immediately_when_not_busy(tmp_path):
    process = AgentProcess(workspace=tmp_path)
    await asyncio.wait_for(process.wait_until_idle(), timeout=1)


@pytest.mark.asyncio
async def test_send_message_raises_runtime_error_if_process_died_while_queued(tmp_path):
    """A message queued behind a turn must fail retryably if the process dies.

    Regression: the liveness check happens before the lock wait, which is
    unbounded. A /compact sitting behind a full turn could wake up on a
    terminated subprocess and write to closed stdin — BrokenPipeError, which
    run_turn doesn't catch, so the message was dropped outright.
    """
    process = AgentProcess(workspace=tmp_path, agent_name="main")
    process._ready.set()
    process._process = SimpleNamespace(
        stdin=MagicMock(), stdout=MagicMock(), stderr=None, returncode=1
    )
    with pytest.raises(RuntimeError, match="exited while this message was queued"):
        await process.send_message("/compact", raw=True)


def _generated(tmp_path: Path) -> Path:
    """A home instance's generated config directory (the compiler's marker)."""
    config = tmp_path / "runtime"
    config.mkdir()
    (config / ".claub-generated").touch()
    return config


def test_env_sets_mcp_tool_timeout(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_TOOL_TIMEOUT", raising=False)
    process = AgentProcess(workspace=tmp_path, config_dir=_generated(tmp_path), host_config=False)
    env = process._env()
    from claude_assistant.claude_process import CLI_MCP_TOOL_TIMEOUT_MS
    assert env["MCP_TOOL_TIMEOUT"] == str(CLI_MCP_TOOL_TIMEOUT_MS)  # past a secret request's longest wait
    # On the user's own config the CLI's own timeout (or theirs) applies.
    assert "MCP_TOOL_TIMEOUT" not in AgentProcess(workspace=tmp_path)._env()


def test_env_respects_existing_mcp_tool_timeout(tmp_path):
    process = AgentProcess(workspace=tmp_path, config_dir=_generated(tmp_path), host_config=False)
    with patch.dict(os.environ, {"MCP_TOOL_TIMEOUT": "5000"}):
        assert process._env()["MCP_TOOL_TIMEOUT"] == "5000"


def test_the_idle_threshold_keeps_its_distribution() -> None:
    """Lognormal, median ~40 min, capped at 6 h, plus up to a minute (the reaper's old inline delay)."""
    import random
    import statistics
    from claude_assistant.claude_process import idle_threshold
    rng = random.Random(7)
    draws = [idle_threshold(rng) for _ in range(20_000)]
    assert 2300 < statistics.median(draws) < 2560
    assert min(draws) > 0 and max(draws) <= 21600 + 60
    quartiles = statistics.quantiles(draws, n=4)
    assert 1300 < quartiles[0] < 1700 and 3700 < quartiles[2] < 4400


def test_each_process_draws_its_idle_threshold_once(tmp_path) -> None:
    with patch("claude_assistant.claude_process.idle_threshold", side_effect=[100.0, 200.0]):
        first, second = AgentProcess(workspace=tmp_path), AgentProcess(workspace=tmp_path)
    assert (first.reap_threshold, second.reap_threshold) == (100.0, 200.0)



def test_a_process_carries_its_conversation(tmp_path) -> None:
    """Its env names the conversation, topic and browser profile; its harness MCP config is a private file."""
    harness = {"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp",
                                         "headers": {"X-Agent-Name": "main", "X-Claub-Conversation": "c_1"}}}}
    proc = AgentProcess(workspace=tmp_path, agent_name="main", conversation_id="c_1", topic_id="t_1",
                        harness_mcp=harness, mcp_configs=[Path("/claub/config/mcp.json")])
    env = proc._env()
    assert (env["CLAUB_CONVERSATION_ID"], env["CLAUB_TOPIC_ID"], env["CLAUB_BROWSER_PROFILE"]) == ("c_1", "t_1", "main")
    cmd = proc._build_command(session_id=None)
    at = cmd.index("--mcp-config")
    assert cmd[at + 1] == "/claub/config/mcp.json"
    assert json.loads(Path(cmd[at + 2]).read_text()) == harness
    asyncio.run(proc.stop(run_hooks=False))
    assert not Path(cmd[at + 2]).exists(), "removed at stop"


# --- A stale --resume: the CLI says the session is gone, before its init event ---

# What CLI 2.1.283, 2.1.326, 2.1.347 and 2.1.354 print for `--resume <missing id>`, about 340 ms after spawn and without reading
# stdin, before exiting 1 (stderr carries the same sentence).
NO_SESSION = {
    "type": "result", "subtype": "error_during_execution", "duration_ms": 0, "is_error": True, "num_turns": 0,
    "session_id": "59257097-1f05-46a9-81fd-c3b87e5e3785",
    "errors": ["No conversation found with session ID: 59257097-1f05-46a9-81fd-c3b87e5e3785"],
}
NO_SESSION_STDERR = b"No conversation found with session ID: 59257097-1f05-46a9-81fd-c3b87e5e3785\n"


async def _started(workspace: Path, session_id: str | None, lines: list[dict], *, stderr: bytes = b"",
                   dead: bool = False, broken: bool = False) -> AgentProcess:
    """A process started (on a fake CLI) with *session_id*, whose stdout is *lines* then EOF.

    *dead*: the CLI has exited before the message is written; *broken*: writing to it fails (BrokenPipeError).
    """
    proc = AgentProcess(workspace=workspace, agent_name="main")
    child = MagicMock()
    child.returncode = None
    child.stdin = MagicMock()
    child.stdin.drain = AsyncMock(side_effect=BrokenPipeError() if broken else None)
    child.stdout = asyncio.StreamReader()
    for line in lines:
        child.stdout.feed_data(json.dumps(line).encode() + b"\n")
    child.stdout.feed_eof()
    child.stderr = asyncio.StreamReader()
    child.stderr.feed_data(stderr)
    child.stderr.feed_eof()
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
        await proc.start(session_id, run_hooks=False)
    if dead:
        child.returncode = 1
    return proc


@pytest.mark.asyncio
async def test_the_clis_no_conversation_result_is_a_failed_resume(workspace: Path) -> None:
    from claude_assistant.claude_process import ResumeFailed
    proc = await _started(workspace, "s1", [NO_SESSION], stderr=NO_SESSION_STDERR)
    with pytest.raises(ResumeFailed):
        await proc.send_message("hello")


@pytest.mark.asyncio
async def test_a_resume_that_died_before_the_write_is_a_failed_resume(workspace: Path) -> None:
    from claude_assistant.claude_process import ResumeFailed
    proc = await _started(workspace, "s1", [NO_SESSION], stderr=NO_SESSION_STDERR, dead=True)
    with pytest.raises(ResumeFailed):
        await proc.send_message("hello")


@pytest.mark.asyncio
async def test_a_broken_pipe_on_a_missing_session_is_a_failed_resume(workspace: Path) -> None:
    from claude_assistant.claude_process import ResumeFailed
    proc = await _started(workspace, "s1", [NO_SESSION], stderr=NO_SESSION_STDERR, broken=True)
    with pytest.raises(ResumeFailed):
        await proc.send_message("hello")


@pytest.mark.asyncio
async def test_a_bare_eof_or_crash_before_init_is_not_a_failed_resume(workspace: Path) -> None:
    """Without the CLI's own words, a good session is never thrown away."""
    from claude_assistant.claude_process import ResumeFailed
    for kwargs in ({}, {"stderr": b"Segmentation fault\n"}, {"dead": True}, {"broken": True}):
        proc = await _started(workspace, "s1", [], **kwargs)
        with pytest.raises(RuntimeError) as caught:
            await proc.send_message("hello")
        assert not isinstance(caught.value, ResumeFailed), kwargs


@pytest.mark.asyncio
async def test_the_signature_after_init_or_without_a_resume_is_not_a_failed_resume(workspace: Path) -> None:
    from claude_assistant.claude_process import ResumeFailed
    init = {"type": "system", "subtype": "init", "session_id": "s1"}
    for session, lines in (("s1", [init, NO_SESSION]), (None, [NO_SESSION])):
        proc = await _started(workspace, session, lines, stderr=NO_SESSION_STDERR)
        try:
            await proc.send_message("hello")
        except ResumeFailed:
            raise AssertionError(f"{session}: not a failed resume")
        except RuntimeError:
            pass


class TestUnpromptedTurns:
    """Turns the CLI runs on its own (a message from another Claude Code session) are read when they come, apart
    from Claub's turns, and told to ``on_unprompted`` (2026-11-27: a peer turn's stale result was taken as the reply
    to the user's next message, and every reply after it was one behind)."""

    def _make_proc(self, workspace: Path, on_write=None) -> tuple[AgentProcess, asyncio.StreamReader, list[TurnResult]]:
        proc = AgentProcess(workspace=workspace, agent_name="main")
        proc._process = MagicMock()
        proc._process.returncode = None
        proc._process.stdout = stdout = asyncio.StreamReader()
        proc._process.stdin = MagicMock()
        proc._process.stdin.drain = AsyncMock()
        proc._ready.set()
        proc._echoes = True  # as start() sets it: Claub always passes --replay-user-messages
        proc._stream()
        unprompted: list[TurnResult] = []

        async def told(result: TurnResult) -> None:
            unprompted.append(result)
        proc.on_unprompted = told

        def capture(data: bytes) -> None:
            if on_write is not None:
                on_write(json.loads(data), feed)
        proc._process.stdin.write = capture

        def feed(*events: dict) -> None:
            for event in events:
                stdout.feed_data(json.dumps(event).encode() + b"\n")
        proc.feed = feed  # type: ignore[attr-defined]
        return proc, stdout, unprompted

    @staticmethod
    def _replay(message: dict) -> dict:
        return {"type": "user", "isReplay": True, "uuid": message["uuid"], "message": message["message"]}

    @staticmethod
    def _said(text: str) -> dict:
        return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    @staticmethod
    async def _settle() -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_a_turn_while_idle_is_read_at_once_and_told(self, workspace: Path) -> None:
        def on_write(message, feed):
            feed(self._replay(message), self._said("yours"), {"type": "result", "result": "yours"})

        proc, _, unprompted = self._make_proc(workspace, on_write)
        proc.feed({"type": "system", "subtype": "init", "session_id": "s"},
                  self._said("pong"))
        await self._settle()
        assert proc.busy  # the CLI is in a turn: a message now waits for it
        proc.feed({"type": "result", "result": "pong"})
        await self._settle()
        assert [r.text for r in unprompted] == ["pong"]
        assert not proc.busy
        # The next message gets its own reply, not the leftover.
        assert (await asyncio.wait_for(proc.send_message("hello"), 1)).text == "yours"

    @pytest.mark.asyncio
    async def test_a_message_sent_during_such_a_turn_waits_for_it(self, workspace: Path) -> None:
        written: list[dict] = []

        def on_write(message, feed):
            written.append(message)
            feed(self._replay(message), self._said("yours"), {"type": "result", "result": "yours"})

        proc, _, unprompted = self._make_proc(workspace, on_write)
        proc.feed(self._said("thinking about the peer"))
        await self._settle()
        turn = asyncio.create_task(proc.send_message("hello"))
        await self._settle()
        assert written == []  # not written while the CLI's own turn is read
        proc.feed({"type": "result", "result": "thinking about the peer"})
        assert (await asyncio.wait_for(turn, 1)).text == "yours"
        assert [r.text for r in unprompted] == ["thinking about the peer"]

    @pytest.mark.asyncio
    async def test_a_turn_already_running_when_the_message_is_sent_is_not_its_reply(self, workspace: Path) -> None:
        """A resumed session runs the peer message it had pending before Claub's first message (2026-11-27)."""
        def on_write(message, feed):
            feed({"type": "system", "subtype": "init", "session_id": "s"},
                 self._said("No response requested."), {"type": "result", "result": "No response requested."},
                 {"type": "system", "subtype": "init", "session_id": "s"},
                 self._replay(message), self._said("the real answer"), {"type": "result", "result": "the real answer"})

        proc, _, unprompted = self._make_proc(workspace, on_write)
        result = await asyncio.wait_for(proc.send_message("hello"), 1)
        assert result.text == "the real answer"
        await self._settle()
        assert [r.text for r in unprompted] == ["No response requested."]

    @pytest.mark.asyncio
    async def test_a_message_taken_into_such_a_turn_gets_the_rest_of_it(self, workspace: Path) -> None:
        def on_write(message, feed):
            feed(self._said("about the peer"),
                 {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]}},
                 self._replay(message), self._said("both answered"), {"type": "result", "result": "both answered"})

        proc, _, unprompted = self._make_proc(workspace, on_write)
        assert (await asyncio.wait_for(proc.send_message("hello"), 1)).text == "both answered"
        await self._settle()
        assert [r.text for r in unprompted] == ["about the peer"]

    @pytest.mark.asyncio
    async def test_lines_between_turns_start_nothing(self, workspace: Path) -> None:
        proc, _, unprompted = self._make_proc(workspace)
        proc.feed({"type": "command_lifecycle"}, {"type": "system", "subtype": "status"},
                  {"type": "system", "subtype": "hook_response"})
        await self._settle()
        assert not proc.busy and unprompted == []

    @pytest.mark.asyncio
    async def test_a_background_subagents_messages_between_turns_are_no_turn(self, workspace: Path) -> None:
        """Claude Code writes a background subagent's messages after the turn that started it ended, with no turn or
        ``result`` of its own (2026-12-25: taken for a turn, they held a conversation for 49 minutes, deaf to Send now
        and Stop, with the user's messages waiting behind). Nor are they in the next turn's text."""
        def on_write(message, feed):
            feed(self._replay(message), self._said("yours"), {"type": "result", "result": "yours"})

        proc, _, unprompted = self._make_proc(workspace, on_write)
        sub = {"parent_tool_use_id": "toolu_1"}
        call = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "looking"}, {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]}}
        done = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "a"}]}}
        proc.feed(call | sub, {"type": "system", "subtype": "task_progress"}, done | sub)
        await self._settle()
        assert not proc.busy and unprompted == []
        result = await asyncio.wait_for(proc.send_message("hello"), 1)
        assert (result.text, result.narration) == ("yours", ())
        # The turn the CLI runs once the subagent ends is still read.
        proc.feed(call | sub, {"type": "system", "subtype": "init", "session_id": "s"},
                  self._said("it finished") | {"parent_tool_use_id": None}, {"type": "result", "result": "it finished"})
        await self._settle()
        assert not proc.busy and [r.text for r in unprompted] == ["it finished"]

    @pytest.mark.asyncio
    async def test_a_slash_command_is_read_as_before(self, workspace: Path) -> None:
        """/compact is sent raw, without a uuid to wait for."""
        written: list[dict] = []

        def on_write(message, feed):
            written.append(message)
            feed({"type": "result", "result": "compacted"})

        proc, _, _ = self._make_proc(workspace, on_write)
        assert (await asyncio.wait_for(proc.send_message("/compact", raw=True), 1)).text == "compacted"
        assert "uuid" not in written[0]

    @pytest.mark.asyncio
    async def test_a_process_that_ends_during_such_a_turn_frees_the_lock(self, workspace: Path) -> None:
        """What it wrote before its process ended is still told (it used to be dropped)."""
        proc, stdout, unprompted = self._make_proc(workspace)
        proc.feed(self._said("half"))
        await self._settle()
        assert proc.busy
        stdout.feed_eof()
        await self._settle()
        assert not proc.busy and [r.text for r in unprompted] == ["half"]

    @pytest.mark.asyncio
    async def test_a_turn_cut_short_keeps_its_narration_apart(self, workspace: Path) -> None:
        proc, stdout, unprompted = self._make_proc(workspace)
        proc.feed(self._said("checking"),
                  {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]}},
                  self._said("half"))
        await self._settle()
        stdout.feed_eof()
        await self._settle()
        assert [(r.reply, r.narration, r.said) for r in unprompted] == [("half", ("checking",), "checking\n\nhalf")]

    @pytest.mark.asyncio
    async def test_an_owner_is_told_once_and_reads_the_turn_itself(self, workspace: Path) -> None:
        """With ``on_turn_begun`` the process only tells; its owner reads the turn, its events streamed."""
        proc, _, unprompted = self._make_proc(workspace)
        begun: list[int] = []
        proc.on_turn_begun = lambda: begun.append(1)
        proc.feed({"type": "system", "subtype": "init", "session_id": "s"}, self._said("pong"))
        await self._settle()
        assert begun == [1] and not proc.busy  # nobody reads until the owner does
        events = []
        reading = asyncio.create_task(proc.read_own_turn(on_event=events.append))
        await self._settle()
        assert proc.busy
        proc.feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash",
                                                                  "input": {}}]}},
                  {"type": "result", "result": "pong"})
        result = await asyncio.wait_for(reading, 1)
        assert result.text == "pong" and unprompted == []
        assert [type(e).__name__ for e in events] == ["Narration", "ToolUse"]  # streamed like a sent turn's
        assert await proc.read_own_turn() is None  # nothing left
        # The next turn it begins is told again.
        proc.feed(self._said("again"))
        await self._settle()
        assert begun == [1, 1]

    @pytest.mark.asyncio
    async def test_an_owner_can_interrupt_such_a_turn(self, workspace: Path) -> None:
        written: list[dict] = []

        def on_write(message, feed):
            written.append(message)
            if message.get("type") == "control_request":
                feed({"type": "result", "subtype": "error_during_execution", "is_error": True})

        proc, _, _ = self._make_proc(workspace, on_write)
        proc.on_turn_begun = lambda: None
        proc.feed(self._said("long work"))
        await self._settle()
        reading = asyncio.create_task(proc.read_own_turn())
        await self._settle()
        assert await proc.interrupt()
        assert (await asyncio.wait_for(reading, 1)).text == "long work"

    @pytest.mark.asyncio
    async def test_a_silent_turn_fails_with_its_partial_text_and_is_not_read_again(self, workspace: Path) -> None:
        from claude_assistant.claude_process import INACTIVITY_TIMEOUT, OwnTurnFailed
        proc, _, _ = self._make_proc(workspace)
        begun: list[int] = []
        proc.on_turn_begun = lambda: begun.append(1)
        proc.feed(self._said("half"))
        await self._settle()
        with patch("claude_assistant.claude_process.INACTIVITY_TIMEOUT", 0.05):
            with pytest.raises(OwnTurnFailed) as caught:
                await proc.read_own_turn()
        assert INACTIVITY_TIMEOUT == 300
        assert caught.value.timed_out and caught.value.partial.text == "half"
        # Its rest is left for whoever reads next (the owner stops the process), not taken for a new turn.
        proc.feed(self._said("rest"))
        await self._settle()
        assert begun == [1] and not proc.busy


class TestTimeouts:
    """A silent stream or an overlong turn is ``TurnTimedOut``; a running tool call may be silent much longer."""

    @staticmethod
    def _proc(workspace: Path) -> tuple[AgentProcess, asyncio.StreamReader]:
        proc = AgentProcess(workspace=workspace, agent_name="main")
        proc._process = MagicMock()
        proc._process.returncode = None
        proc._process.stdout = stdout = asyncio.StreamReader()
        return proc, stdout

    @staticmethod
    def _feed(stdout: asyncio.StreamReader, *events: dict) -> None:
        for event in events:
            stdout.feed_data(json.dumps(event).encode() + b"\n")

    @pytest.mark.asyncio
    async def test_silence_is_a_turn_timeout(self, workspace: Path) -> None:
        from claude_assistant.claude_process import TurnTimedOut
        proc, _ = self._proc(workspace)
        with pytest.raises(TurnTimedOut, match="silent"):
            await proc._read_until_result(inactivity_timeout=0.05)
        assert issubclass(TurnTimedOut, RuntimeError)

    @pytest.mark.asyncio
    async def test_a_running_tool_call_may_be_silent_up_to_the_tool_limit(self, workspace: Path) -> None:
        proc, stdout = self._proc(workspace)
        proc.tool_silence = 1.0
        self._feed(stdout, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__sandbox__run", "input": {}}]}})

        async def tool_returns() -> None:
            await asyncio.sleep(0.2)  # past the inactivity limit, within the tool's
            self._feed(stdout, {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
                {"type": "result", "result": "done"})

        feeder = asyncio.create_task(tool_returns())
        assert (await proc._read_until_result(inactivity_timeout=0.05)).text == "done"
        await feeder

    @pytest.mark.asyncio
    async def test_a_local_model_making_progress_is_not_a_stall(self, workspace: Path, monkeypatch) -> None:
        from claude_assistant import local_llm
        from claude_assistant.claude_process import TurnTimedOut
        proc, stdout = self._proc(workspace)
        proc.conversation_id = "c_local"
        monkeypatch.setattr(local_llm, "_PROGRESS", {})

        async def model_works_then_answers() -> None:
            for _ in range(10):  # 0.2 s of silence on the stream, the model advancing all along
                local_llm._progressed("c_local")
                await asyncio.sleep(0.02)
            self._feed(stdout, {"type": "result", "result": "done"})

        feeder = asyncio.create_task(model_works_then_answers())
        assert (await proc._read_until_result(inactivity_timeout=0.05)).text == "done"
        await feeder
        # Its request still open but stuck: a stall, named as the local model's.
        local_llm._PROGRESS["c_local"] = 0.0
        with pytest.raises(TurnTimedOut, match="local model request stopped making progress"):
            await proc._read_until_result(inactivity_timeout=0.05)

    @pytest.mark.asyncio
    async def test_after_the_tool_result_the_short_limit_applies_again(self, workspace: Path) -> None:
        from claude_assistant.claude_process import TurnTimedOut
        proc, stdout = self._proc(workspace)
        proc.tool_silence = 5.0
        self._feed(stdout,
                   {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash"}]}},
                   {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}})
        with pytest.raises(TurnTimedOut):
            await asyncio.wait_for(proc._read_until_result(inactivity_timeout=0.05), 1)

    @pytest.mark.asyncio
    async def test_the_whole_turn_cap_is_a_turn_timeout(self, workspace: Path, monkeypatch) -> None:
        from claude_assistant import claude_process
        monkeypatch.setattr(claude_process, "TURN_TIMEOUT", 0.05)
        proc, stdout = self._proc(workspace)
        proc._ready.set()
        proc._process.stdin = MagicMock()
        proc._process.stdin.drain = AsyncMock()

        async def chatter() -> None:
            while True:
                self._feed(stdout, {"type": "system", "subtype": "status"})
                await asyncio.sleep(0.01)

        feeder = asyncio.create_task(chatter())
        try:
            with pytest.raises(claude_process.TurnTimedOut, match="within"):
                await proc.send_message("hello", inactivity_timeout=1)
        finally:
            feeder.cancel()

    def test_the_tool_limit_is_past_the_longest_tool_timeout(self) -> None:
        from claude_assistant.claude_process import MCP_TOOL_TIMEOUT_MS, tool_silence
        assert tool_silence({}) > MCP_TOOL_TIMEOUT_MS / 1000
        assert tool_silence({"MCP_TOOL_TIMEOUT": "3000000"}) > 3000
        assert tool_silence({"MCP_TOOL_TIMEOUT": "5000"}) > 600  # Bash's own cap still counts
        assert tool_silence({"MCP_TOOL_TIMEOUT": "junk"}) == tool_silence({})

    @pytest.mark.asyncio
    async def test_a_started_process_takes_its_tool_limit_from_its_environment(self, workspace: Path) -> None:
        from claude_assistant.claude_process import tool_silence
        with patch.dict(os.environ, {"MCP_TOOL_TIMEOUT": "3000000"}):
            proc = await _started(workspace, None, [])
        assert proc.tool_silence == tool_silence({"MCP_TOOL_TIMEOUT": "3000000"})


def test_each_stdout_line_is_parsed_once_to_tell_a_turn(monkeypatch) -> None:
    """``holds_turn`` used to parse every queued line again on every pumped line while idle."""
    from claude_assistant import claude_process
    calls = 0
    real = claude_process._starts_turn

    def counting(line: bytes) -> bool:
        nonlocal calls
        calls += 1
        return real(line)

    monkeypatch.setattr(claude_process, "_starts_turn", counting)
    lines = claude_process._Lines()
    for _ in range(50):
        lines.put(b'{"type": "system", "subtype": "status"}\n')
        assert not lines.holds_turn()
    lines.put(b'{"type": "assistant", "message": {"content": []}}\n')
    assert lines.holds_turn()
    assert calls == 51
    # While a turn reads them, nobody asks: nothing is parsed for it.
    for _ in range(10):
        lines.put(b'{"type": "assistant", "message": {"content": []}}\n')
    assert calls == 51


@pytest.mark.asyncio
async def test_holds_turn_follows_the_lines_read() -> None:
    from claude_assistant.claude_process import _Lines
    lines = _Lines()
    lines.put(b'{"type": "assistant", "message": {"content": []}}\n')
    lines.put(b'{"type": "system", "subtype": "status"}\n')
    assert lines.holds_turn()
    await lines.get()
    assert not lines.holds_turn()


class _StubbornChild:
    """A child that ignores SIGTERM, and whose stdout stays open after it is killed (a grandchild holds it)."""

    def __init__(self) -> None:
        self.returncode = None
        self.stdin = MagicMock()
        self.stdout = asyncio.StreamReader()  # never fed EOF
        self.stderr = asyncio.StreamReader()
        self.killed = asyncio.Event()
        self.waited_after_kill = False

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        self.killed.set()

    async def wait(self) -> int:
        await self.killed.wait()
        self.returncode = -9
        self.waited_after_kill = True
        return -9


@pytest.mark.asyncio
async def test_stop_kills_waits_and_ends_the_old_readers(workspace: Path) -> None:
    child = _StubbornChild()
    proc = AgentProcess(workspace=workspace, agent_name="main")
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=child)):
        await proc.start(None, run_hooks=False)
    pump, stderr = proc._pump_task, proc._stderr_task
    proc.on_turn_begun = None
    child.stdout.feed_data(b'{"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}}\n')
    for _ in range(5):
        await asyncio.sleep(0)
    assert proc._own_tasks  # reading a turn it began on its own
    own = set(proc._own_tasks)

    real_wait_for = asyncio.wait_for

    async def quick(aw, timeout):
        return await real_wait_for(aw, 0.05 if timeout == 10 else timeout)

    with patch("claude_assistant.claude_process.asyncio.wait_for", quick):
        await asyncio.wait_for(proc.stop(run_hooks=False), 2)
    assert child.killed.is_set() and child.waited_after_kill
    assert pump.done() and stderr.done() and all(task.done() for task in own)
