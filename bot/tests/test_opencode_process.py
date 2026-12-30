"""``OpenCodeProcess`` (``opencode acp``, a private machine's local models) over a fake ACP stdio server: the provider
Claub defines for the local model proxy and the prompt file in ``OPENCODE_CONFIG_CONTENT``, directories, model,
effort, permissions, the session's title and steering, and the refusal on Claub's generated config."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from claude_assistant.agent_process import ConfigurationError
from claude_assistant.local_process import LocalEndpoint
from claude_assistant.opencode_process import OpenCodeProcess

ENDPOINT = LocalEndpoint(base_url="http://127.0.0.1:19400/llm/c_1", token="tok", model="qwen3-ab",
                         label="Qwen3 ab", context=110592, output=8192, vision=True)

FAKE_OPENCODE = r'''
import json, os, sys

mode = os.environ.get("FAKE_ACP_MODE", "ok")
state = {"model": "local/qwen4", "effort": "default", "params": None, "set": []}
LISTED = ["local/qwen4"]

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def options():
    return [
        {"id": "model", "category": "model", "currentValue": state["model"], "options": [
            {"value": v, "name": v} for v in LISTED]},
        {"id": "effort", "category": "thought_level", "currentValue": state["effort"], "options": [
            {"value": v, "name": v} for v in ("low", "medium", "high", "xhigh", "default")]},
        {"id": "mode", "category": "mode", "currentValue": "build", "options": [{"value": "build", "name": "Build"}]},
    ]

for line in sys.stdin:
    msg = json.loads(line)
    method, req_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        state["compaction"] = "compaction" in params["clientCapabilities"].get("session", {})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                         "_meta": {"steering": {"supported": True}}}})
    elif method == "session/new":
        state["params"] = params
        config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
        state["config"] = config
        LISTED += [f"local/{m}" for m in config["provider"]["local"]["models"]] if mode != "lacks" else []
        state["instructions"] = [open(p).read() for p in config.get("instructions", [])]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "ses-1", "configOptions": options()}})
    elif method == "session/set_config_option":
        state["set"].append([params["configId"], params["value"]])
        state["model" if params["configId"] == "model" else "effort"] = params["value"]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": options()}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        if params["prompt"][0]["text"] == "/compact":
            assert state["compaction"], "client must advertise session.compaction"
            def update(**fields):
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": fields}})
            if mode == "compact_missing":
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "other", "update": {
                    "sessionUpdate": "compaction_update", "compactionId": "other", "status": "completed"}}})
            elif mode == "compact_failed":
                update(sessionUpdate="compaction_update", compactionId="c", status="in_progress")
                update(sessionUpdate="compaction_update", compactionId="c", status="failed",
                       summary=None, error="Nothing to compact yet")
            elif mode == "compact_cancel":
                update(sessionUpdate="compaction_update", compactionId="c", status="cancelled", summary=None)
            else:
                update(sessionUpdate="compaction_update", compactionId="c", status="in_progress")
                if mode == "compact_pre_usage":
                    update(sessionUpdate="usage_update", used=27, size=100)
                update(sessionUpdate="compaction_summary_chunk", compactionId="c",
                       content={"type": "text", "text": "## Objective\n- Summary"})
                update(sessionUpdate="compaction_update", compactionId="c", status="completed",
                       summary=[{"type": "text", "text": "## Objective\n- Summary"}])
                if mode == "compact_metered":
                    update(sessionUpdate="usage_update", used=4, size=100)
            send({"jsonrpc": "2.0", "id": req_id,
                  "result": {"stopReason": "cancelled" if mode == "compact_cancel" else "end_turn"}})
            continue
        if mode == "permission":
            send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
                "sessionId": sid, "toolCall": {"toolCallId": "t1", "title": "rm -rf /tmp/x"},
                "options": [{"optionId": "yes", "kind": "allow_once", "name": "Allow"},
                            {"optionId": "no", "kind": "reject_once", "name": "Reject"}]}})
            state["permission"] = json.loads(sys.stdin.readline())["result"]["outcome"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "session_info_update", "title": "Fibonacci script"}}})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps(state)}}}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
'''


class _FakeOpenCode(OpenCodeProcess):
    def __init__(self, script: Path, *args: Any, fake_mode: str = "ok", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._script = script
        self._fake_mode = fake_mode

    def _acp_argv(self, extra_dirs):
        assert super()._acp_argv(extra_dirs) == ["opencode", "acp"]
        return [sys.executable, "-u", str(self._script)]

    def _extra_env(self) -> dict[str, str]:
        return {**super()._extra_env(), "FAKE_ACP_MODE": self._fake_mode}


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "fake_opencode.py"
    path.write_text(FAKE_OPENCODE)
    return path


def _process(tmp_path: Path, script: Path, **kwargs: Any) -> _FakeOpenCode:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    kwargs = {"workspace": ws, "agent_name": "local", "model": "local/qwen3-ab", "permission_mode": "auto",
              "config_dir": run, "host_config": True, "local": ENDPOINT, **kwargs}
    return _FakeOpenCode(script, **kwargs)


@pytest.mark.asyncio
async def test_a_turn_gets_the_prompt_file_directories_model_and_effort(tmp_path: Path, script: Path) -> None:
    extra = tmp_path / "extra"
    extra.mkdir()
    proc = _process(tmp_path, script, effort="high", add_dirs=[extra])
    await proc.start(None)
    try:
        state = json.loads((await proc.send_message("hello", raw=True)).text)
        # Claub's prompt is a file in the process's private files, named by OpenCode's inline config.
        assert "persistent Claub assistant" in state["instructions"][0]
        assert state["config"]["instructions"][0].startswith(str(tmp_path / "run"))
        config = state["config"]
        assert config["autoupdate"] is False and config["share"] == "disabled"
        assert config["enabled_providers"] == ["local"] and config["model"] == "local/qwen3-ab"
        provider = config["provider"]["local"]
        assert provider["options"]["baseURL"] == "http://127.0.0.1:19400/llm/c_1/v1"
        assert provider["options"]["apiKey"] == "tok"
        assert provider["models"]["qwen3-ab"]["limit"] == {"context": 110592, "output": 8192}
        assert str(extra) in state["params"]["additionalDirectories"]
        assert state["set"] == [["model", "local/qwen3-ab"], ["effort", "high"]]
        assert proc.turn_model == "local/qwen3-ab"
    finally:
        await proc.stop()
    assert not list((tmp_path / "run").glob("opencode-prompt-*")), "the prompt file goes with the process"


@pytest.mark.asyncio
async def test_a_model_opencode_does_not_offer_fails_the_turn_naming_its_models(tmp_path: Path, script: Path) -> None:
    proc = _process(tmp_path, script, fake_mode="lacks")
    await proc.start(None)
    try:
        with pytest.raises(ConfigurationError, match="offers no local/qwen3-ab.*local/qwen4"):
            await proc.send_message("hello", raw=True)
    finally:
        await proc.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("permission_mode", "outcome"), [
    ("auto", {"outcome": "selected", "optionId": "yes"}),
    ("acceptEdits", {"outcome": "selected", "optionId": "no"}),
])
async def test_permissions_are_allowed_only_unattended(
    tmp_path: Path, script: Path, permission_mode: str, outcome: dict,
) -> None:
    proc = _process(tmp_path, script, permission_mode=permission_mode, fake_mode="permission")
    await proc.start(None)
    try:
        state = json.loads((await proc.send_message("hello", raw=True)).text)
        assert state["permission"] == outcome
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_the_session_title_reaches_on_title(tmp_path: Path, script: Path) -> None:
    proc = _process(tmp_path, script)
    titles: list[str] = []
    proc.on_title = titles.append
    await proc.start(None)
    try:
        await proc.send_message("hello", raw=True)
    finally:
        await proc.stop()
    assert titles == ["Fibonacci script"]


@pytest.mark.asyncio
async def test_steering_is_offered_like_codex(tmp_path: Path, script: Path) -> None:
    proc = _process(tmp_path, script)
    await proc.start(None)
    try:
        assert proc._steering_supported
        assert await proc.steer("more") is False  # no turn runs: the runtime queues it
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_generated_config_refuses_opencode(tmp_path: Path, script: Path) -> None:
    proc = _process(tmp_path, script, host_config=False)
    with pytest.raises(ConfigurationError, match="machine topics"):
        await proc.start(None)


def test_a_tool_call_announced_before_its_input_is_shown_with_it() -> None:
    """OpenCode announces a call ``pending`` with no arguments (a shell call only its working directory) and sends
    them in the ``in_progress`` update: the step shows the command, not the bare tool."""
    from claude_assistant.acp_client import AcpUpdate
    from claude_assistant.acp_process import _AcpTurn
    from claude_assistant.turn_events import ToolDone, ToolUse

    events: list = []
    turn = _AcpTurn(object(), events.append)  # type: ignore[arg-type]

    def update(**u) -> AcpUpdate:
        return AcpUpdate("session/update", {"sessionId": "s", "update": u})

    turn.feed(update(sessionUpdate="tool_call", toolCallId="t1", name="bash", title="bash", kind="execute",
                     status="pending", rawInput={"cwd": "/root"}))
    turn.feed(update(sessionUpdate="tool_call", toolCallId="t2", name="execute", title="execute", kind="other",
                     status="pending", rawInput={}))
    assert events == [] and turn.running_tools == {"t1", "t2"}
    turn.feed(update(sessionUpdate="tool_call_update", toolCallId="t1", status="in_progress", title="ls -la",
                     rawInput={"command": "ls -la", "cwd": "/root"}))
    turn.feed(update(sessionUpdate="tool_call_update", toolCallId="t1", status="completed"))
    turn.feed(update(sessionUpdate="tool_call_update", toolCallId="t2", status="in_progress",
                     rawInput={"code": "await tools.read({path: 'x'})"}))
    turn.feed(update(sessionUpdate="tool_call", toolCallId="t3", name="read", status="pending", rawInput={}))
    turn.finish()
    assert events == [ToolUse("bash", {"command": "ls -la", "cwd": "/root"}),
                      ToolDone("t1"),
                      ToolUse("execute", {"code": "await tools.read({path: 'x'})"}),
                      ToolUse("read", {})]  # never got its input: shown at the end anyway
    assert turn.running_tools == {"t2", "t3"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "expected_pct", "expected_error"), [
    ("compact_unmetered", None, ""),
    ("compact_pre_usage", None, ""),
    ("compact_metered", 4.0, ""),
    ("compact_failed", 27.0, "Nothing to compact yet"),
    ("compact_cancel", 27.0, "Compaction was not confirmed."),
    ("compact_missing", 27.0, "Compaction was not confirmed."),
])
async def test_compact_confirms_via_acp_and_clears_stale_context(
    tmp_path: Path, script: Path, mode: str, expected_pct: float | None, expected_error: str,
) -> None:
    """OpenCode advertises and confirms ``/compact`` via ACP ``compaction_update`` (while staying out of idle
    compaction): an unmetered completion clears stale pre-compaction context instead of repeating it, and a
    failed compaction surfaces OpenCode's error without touching the reading."""
    proc = _process(tmp_path, script, fake_mode=mode)
    await proc.start(None)
    try:
        assert proc.supports_compaction
        assert not proc.supports_idle_compaction
        proc._context_pct = 27.0
        result = await proc.send_message("/compact", raw=True)
        assert result.text == expected_error
        assert proc.context_pct == expected_pct
    finally:
        await proc.stop()
