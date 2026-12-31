"""Unit tests for ``acp_client``, ``acp_process``, and ``agy_process`` over a fake ACP stdio server."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import sys
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from claude_assistant.acp_process import acp_mcp_servers, normalize_acp_tool_call
from claude_assistant.agent_process import AuthenticationError, ContextOverflow, ResumeFailed, TurnTimedOut
from claude_assistant.remote import Remote
from claude_assistant.agy_process import AgyProcess, _parse_agy_version
from claude_assistant.turn_events import Narration, TextDelta, ToolUse, tool_info

FAKE_ACP_SERVER = r'''
import json, os, sys

mode = os.environ.get("FAKE_ACP_MODE", "ok")
version = os.environ.get("FAKE_ACP_VERSION", "0.1")
state = {"session_id": "acp-sess-1", "meta": None, "mcp": None, "model": "gemini-4-neon", "effort": "high"}

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True, "mcpCapabilities": {"http": True}},
            "agentInfo": {"name": "Fake ACP", "version": version},
        }})
    elif method in ("session/new", "session/load"):
        if mode == "auth_error":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Unauthenticated: login required"}})
            continue
        if method == "session/load" and mode == "resume_missing":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": "Session not found"}})
            continue
        state["meta"] = params.get("_meta")
        state["mcp"] = params.get("mcpServers")
        sid = params.get("sessionId") or state["session_id"]
        send({"jsonrpc": "2.0", "id": req_id, "result": {
            "sessionId": sid,
            "models": {
                "currentModelId": "gemini-4-neon-high",
                "availableModels": [
                    {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                    {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                ],
            },
            "configOptions": [
                {"id": "model", "currentValue": "gemini-4-neon", "options": [
                    {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                    {"value": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen"},
                    {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                ]},
                {"id": "thought_level", "currentValue": "high", "options": [
                    {"value": "low", "name": "Low"},
                    {"value": "medium", "name": "Medium"},
                    {"value": "high", "name": "High"},
                    {"value": "xhigh", "name": "Extra"},
                ]},
            ],
        }})
    elif method == "session/set_config_option":
        if params.get("configId") == "model":
            state["model"] = params.get("value")
        elif params.get("configId") == "thought_level":
            state["effort"] = params.get("value")
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}})
    elif method == "session/set_model":
        state["model"] = params.get("modelId")
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/cancel":
        state["cancelled"] = True
    elif method == "session/prompt":
        sid = params.get("sessionId")
        prompt = params.get("prompt") or []
        if mode == "quota":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32029, "message": "RESOURCE_EXHAUSTED: quota exceeded"}})
            continue
        if mode == "overflow":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "Invalid argument: prompt is too long for context window"}})
            continue
        if mode == "overflow_after_tool":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "tool_call", "toolCallId": "tc-side", "name": "run_command", "status": "completed",
            }}})
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "prompt is too long"}})
            continue
        if mode == "prompt_steer":
            # Emit partial text while working, then wait for steered session/prompt(s) until "finish" arrives.
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "starting work"},
            }}})
            active_id = req_id
            steered = []
            for extra in sys.stdin:
                m2 = json.loads(extra)
                if m2.get("method") == "session/prompt":
                    # Mirror agy acp >= 1.5.0: answer the superseded prompt end_turn and continue under the new one.
                    send({"jsonrpc": "2.0", "id": active_id, "result": {"stopReason": "end_turn"}})
                    active_id = m2["id"]
                    text = m2["params"]["prompt"][0]["text"]
                    steered.append(text)
                    if "finish" in text:
                        break
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "steered: " + " | ".join(steered)},
            }}})
            send({"jsonrpc": "2.0", "id": active_id, "result": {"stopReason": "end_turn"}})
            continue
        if mode == "eager_meta":
            eager = (state["meta"] or {}).get("antigravity", {}).get("eagerMcpServers")
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps(eager)},
            }}})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue
        if mode == "cancel_wait":
            # Read stdin until session/cancel arrives
            for extra in sys.stdin:
                m2 = json.loads(extra)
                if m2.get("method") == "session/cancel":
                    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                    break
            continue
        if mode == "silent":
            import time
            time.sleep(5)
            continue
        if mode == "slow_reply":
            import time
            time.sleep(1.2)
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "finally ready"},
            }}})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue
        # Emit narration, MCP tool call, usage update, and final text.
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checking MCP now."},
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc1", "name": "call_mcp_tool", "status": "in_progress",
            "args": {"ServerName": "memory", "ToolName": "search", "Arguments": {"query": "zebra"}},
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "tc1", "name": "call_mcp_tool", "status": "completed",
        }}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "usage_update", "used": 250000, "size": 1000000,
        }}})
        has_img = any(b.get("type") == "image" for b in prompt)
        has_meta = bool((state["meta"] or {}).get("antigravity", {}).get("systemPrompt", {}).get("append"))
        reply = f"model={state['model']} effort={state['effort']} img={has_img} meta={has_meta} mcp={len(state['mcp'] or [])}"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "scratch [REPLY] " + reply},
        }}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
'''


class _FakeAgyProcess(AgyProcess):
    def __init__(self, script: Path, *args: Any, fake_mode: str = "ok", fake_version: str = "0.1", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._script = script
        self._fake_mode = fake_mode
        self._fake_version = fake_version

    def _acp_argv(self, extra_dirs):
        return [sys.executable, "-u", str(self._script)]

    def _extra_env(self) -> dict[str, str]:
        return {**super()._extra_env(), "FAKE_ACP_MODE": self._fake_mode, "FAKE_ACP_VERSION": self._fake_version}


def _tiny_png() -> bytes:
    w, h = 4, 4
    raw = b"".join(b"\x00" + bytes([255, 0, 0]) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_acp_mcp_servers_translates_http_and_stdio() -> None:
    servers = acp_mcp_servers(
        {"mcpServers": {"git": {"type": "stdio", "command": "uv", "args": ["run", "git-mcp"], "env": {"FOO": "bar"}}}},
        {"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp",
                                   "headers": {"X-Agent-Name": "main", "Authorization": "Bearer tok"}}}},
    )
    by_name = {s["name"]: s for s in servers}
    assert by_name["git"] == {"name": "git", "command": "uv", "args": ["run", "git-mcp"],
                              "env": [{"name": "FOO", "value": "bar"}]}
    assert by_name["memory"]["type"] == "http"
    assert by_name["memory"]["url"] == "http://127.0.0.1:9400/memory/mcp"
    assert {"name": "X-Agent-Name", "value": "main"} in by_name["memory"]["headers"]
    assert {"name": "Authorization", "value": "Bearer tok"} in by_name["memory"]["headers"]


def test_normalize_acp_tool_call_maps_mcp_and_builtins() -> None:
    name, args = normalize_acp_tool_call({
        "name": "call_mcp_tool",
        "args": {"ServerName": "memory", "ToolName": "search", "Arguments": {"query": "test"}},
    })
    assert name == "mcp__memory__search" and args == {"query": "test"}
    info = tool_info(name, args)
    assert info.server == "memory" and info.tool == "search" and info.label == "memory.search" and info.detail == "test"

    edit_info = tool_info("edit_file", {"Path": "/ws/foo.py"}, workspace=Path("/ws"))
    assert edit_info.changing and edit_info.detail == "foo.py"


@pytest.mark.asyncio
async def test_agy_process_turn_events_images_context_and_meta(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()
    img = ws / "red.png"
    img.write_bytes(_tiny_png())

    proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-hydrogen", effort="low",
        harness_mcp={"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp",
                                               "headers": {"X-Agent-Name": "main"}}}},
    )
    events = []
    await proc.start(None)
    try:
        res = await proc.send_message("hello", images=[img], on_event=events.append)
        assert proc.session_id == "acp-sess-1"
        assert proc.turn_model == "gemini-4-hydrogen"
        assert proc.context_pct == pytest.approx(25.0)
        assert res.reply == "model=gemini-4-hydrogen effort=low img=True meta=True mcp=1"
        assert res.narration == ("Checking MCP now.",)
        assert any(isinstance(e, TextDelta) for e in events)
        assert any(isinstance(e, Narration) and e.text == "Checking MCP now." for e in events)
        assert any(isinstance(e, ToolUse) and e.name == "mcp__memory__search" for e in events)
        assert await proc.steer("ignored") is False
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_agy_process_interrupt_resume_failed_auth_and_quota(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()

    # Auth error carries backend='agy'
    auth_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="auth_error")
    await auth_proc.start(None)
    try:
        with pytest.raises(AuthenticationError) as exc_info:
            await auth_proc.send_message("hi")
        assert exc_info.value.backend == "agy"
    finally:
        await auth_proc.stop()

    # Resume failure raises ResumeFailed
    res_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="resume_missing")
    await res_proc.start("old-missing-id")
    try:
        with pytest.raises(ResumeFailed):
            await res_proc.send_message("hi")
    finally:
        await res_proc.stop()

    # Quota error returns TurnResult(limited=True, limit_resets=...)
    quota_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="quota")
    quota_proc._query_agy_usage = AsyncMock(return_value={
        "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0.0, "reset_time": "2026-12-10T01:35:27Z"},
        ]}]}}
    })
    await quota_proc.start(None)
    try:
        limited = await quota_proc.send_message("hi")
        assert limited.limited and limited.limit_resets is not None
    finally:
        await quota_proc.stop()

    # Cancel interrupts cleanly
    cancel_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="cancel_wait")
    await cancel_proc.start(None)
    try:
        task = asyncio.create_task(cancel_proc.send_message("long task"))
        await asyncio.sleep(0.2)
        assert await cancel_proc.interrupt() is True
        res = await asyncio.wait_for(task, timeout=5.0)
        assert res.text == ""
    finally:
        await cancel_proc.stop()

    # Inactivity timeout raises TurnTimedOut
    silent_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="silent")
    await silent_proc.start(None)
    try:
        with pytest.raises(TurnTimedOut):
            await silent_proc.send_message("hi", inactivity_timeout=0.5)
    finally:
        await silent_proc.stop()


def test_agy_process_builds_remote_ssh_command(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ssh_cfg = tmp_path / "ssh_config"
    ssh_cfg.write_text("Host box\n")
    proc = AgyProcess(
        workspace=ws,
        agent_name="playground",
        model="gemini-4-neon",
        host_config=True,
        permission_mode="auto",
        remote=Remote("box", ssh_cfg, 19400, 9400),
    )
    cmd, cwd, _env = proc._spawn()
    assert cmd[0] == "ssh" and "19400:127.0.0.1:9400" in cmd and cwd == ws
    assert "agy acp --dangerously-skip-permissions" in cmd[-1]


@pytest.mark.asyncio
async def test_the_remote_usage_probe_forwards_no_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The probe runs beside the live ``agy acp`` session, whose ssh already holds the remote forward port; with
    ``ExitOnForwardFailure`` a second ``-R`` on it makes the probe's ssh exit 255 and no Gemini usage is ever seen."""
    ws = tmp_path / "ws"
    ws.mkdir()
    ssh_cfg = tmp_path / "ssh_config"
    ssh_cfg.write_text("Host box\n")
    proc = AgyProcess(workspace=ws, agent_name="playground", model="gemini-4-neon", host_config=True,
                      remote=Remote("box", ssh_cfg, 19400, 9400))
    seen: list[tuple[str, ...]] = []

    class _Done:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b'{"command": {"data": {"groups": []}}}', b""

    async def fake_exec(*argv: str, **_kw: Any) -> _Done:
        seen.append(argv)
        return _Done()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert await proc._query_agy_usage() == {"command": {"data": {"groups": []}}}
    (argv,) = seen
    assert argv[0] == "ssh" and "-R" not in argv and "ExitOnForwardFailure=yes" not in argv
    assert argv[-1].endswith("agy usage --json")


def test_parse_agy_version() -> None:
    assert _parse_agy_version("1.6.6") == (1, 6, 6)
    assert _parse_agy_version("1.5.27-6126849739325440") == (1, 5, 27)
    assert _parse_agy_version("agy_acp_server_1.5.22") == (1, 5, 22)
    assert _parse_agy_version("0.1") is None
    assert _parse_agy_version(None) is None


@pytest.mark.asyncio
async def test_agy_eager_mcp_servers_sent_from_1_5_26(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()
    harness = {"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp"}}}
    granted = {"mcpServers": {"sandbox": {"type": "stdio", "command": "uv", "args": ["run", "sb"]}}}

    new_proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-neon",
        fake_mode="eager_meta", fake_version="1.5.27-6126849739325440",
        harness_mcp=harness, granted_mcp=granted,
    )
    await new_proc.start(None)
    try:
        res = await new_proc.send_message("hi")
        assert set(json.loads(res.reply)) == {"memory", "sandbox"}
    finally:
        await new_proc.stop()

    old_proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-neon",
        fake_mode="eager_meta", fake_version="1.5.22",
        harness_mcp=harness, granted_mcp=granted,
    )
    await old_proc.start(None)
    try:
        res = await old_proc.send_message("hi")
        assert json.loads(res.reply) is None
    finally:
        await old_proc.stop()


@pytest.mark.asyncio
async def test_agy_prompt_steering_replaces_in_flight_prompt(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()

    proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-neon",
        fake_mode="prompt_steer", fake_version="1.6.6",
    )
    await proc.start(None)
    try:
        got_delta = asyncio.Event()
        events = []

        def on_event(ev):
            events.append(ev)
            if isinstance(ev, TextDelta):
                got_delta.set()

        turn = asyncio.create_task(proc.send_message("initial", steerable=True, on_event=on_event))
        await asyncio.wait_for(got_delta.wait(), timeout=5.0)
        taken: list[str] = []
        assert await proc.steer("adjust first", on_taken=lambda accepted: taken.append("1")) is True
        assert await proc.steer("now finish", on_taken=lambda accepted: taken.append("2")) is True
        res = await asyncio.wait_for(turn, timeout=5.0)
        assert taken == ["1", "2"]
        assert res.narration == ("starting work",)
        assert res.reply == "steered: adjust first | now finish"
        # After the turn finishes, steering is declined.
        assert await proc.steer("too late") is False
    finally:
        await proc.stop()

    # Older agy (< 1.5.0) declines steering so the runtime queues it instead.
    old_proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-neon",
        fake_mode="cancel_wait", fake_version="1.4.5",
    )
    await old_proc.start(None)
    try:
        turn = asyncio.create_task(old_proc.send_message("initial", steerable=True))
        await asyncio.sleep(0.2)
        assert await old_proc.steer("nope") is False
        assert await old_proc.interrupt() is True
        await asyncio.wait_for(turn, timeout=5.0)
    finally:
        await old_proc.stop()


@pytest.mark.asyncio
async def test_agy_context_overflow_only_before_tools_run(tmp_path: Path) -> None:
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()

    overflow_proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="overflow")
    await overflow_proc.start(None)
    try:
        with pytest.raises(ContextOverflow):
            await overflow_proc.send_message("hi")
    finally:
        await overflow_proc.stop()

    after_tool_proc = _FakeAgyProcess(
        script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="overflow_after_tool",
    )
    await after_tool_proc.start(None)
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await after_tool_proc.send_message("hi")
        assert not isinstance(exc_info.value, ContextOverflow)
    finally:
        await after_tool_proc.stop()


@pytest.mark.asyncio
async def test_acp_idle_time_between_turns_does_not_trip_inactivity_watchdog(tmp_path: Path) -> None:
    """An ACP process idle for longer than ``inactivity_timeout`` between turns must not time out on its next turn."""
    script = tmp_path / "fake_acp.py"
    script.write_text(FAKE_ACP_SERVER)
    ws = tmp_path / "ws"
    ws.mkdir()

    proc = _FakeAgyProcess(script, workspace=ws, agent_name="main", model="gemini-4-neon", fake_mode="slow_reply")
    await proc.start(None)
    try:
        # Open the session first, then simulate sitting idle for 10 minutes before the next turn starts.
        await proc.prepare()
        assert proc._client is not None
        proc._client._last_activity -= 600.0
        res = await proc.send_message("after idle", inactivity_timeout=3.0)
        assert res.reply == "finally ready"
    finally:
        await proc.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("AGY_INTEGRATION_TEST"), reason="set AGY_INTEGRATION_TEST=1 to run live agy")
async def test_live_agy_acp_roundtrip(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    proc = AgyProcess(workspace=ws, agent_name="main", model="gemini-4-hydrogen", effort="low", host_config=True)
    await proc.start(None)
    try:
        res = await proc.send_message("Reply with only the word QUARTZ.")
        assert "QUARTZ" in res.reply
        assert proc.session_id is not None
        assert proc.turn_model == "gemini-4-hydrogen"
    finally:
        await proc.stop()
