"""``CodexProcess`` (``codex-acp``) over a fake ACP stdio server: prompt, directories, model, effort, permissions,
quota, and the refusal on Claub's generated config."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from claude_assistant.agent_process import ConfigurationError
from claude_assistant.remote import Remote
from claude_assistant.codex_process import CodexProcess
from claude_assistant.providers.codex import codex_quota_reset, from_codex_quota
from claude_assistant.subscription_usage import UsageTracker

FAKE_CODEX = r'''
import json, os, sys

mode = os.environ.get("FAKE_ACP_MODE", "ok")
state = {"model": "gpt-6.3-astra", "effort": "medium", "params": None, "set": []}
quota = {"pools": [{"poolId": "codex", "label": "Codex", "meters": [
    {"meterId": "primary", "usedPercent": 100 if mode == "quota" else 42, "window": "PT5H",
     "resetsAt": "2026-12-13T18:00:00Z"},
    {"meterId": "secondary", "usedPercent": 10, "window": "P7D", "resetsAt": "2026-12-18T00:00:00Z"},
]}]}

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def options():
    return [
        {"id": "model", "category": "model", "currentValue": state["model"], "options": [
            {"value": "gpt-6.3-astra", "name": "6.3 Astra"}, {"value": "gpt-6-luna", "name": "6 Luna"}]},
        {"id": "reasoning_effort", "category": "thought_level", "currentValue": state["effort"], "options": [
            {"value": v, "name": v} for v in ("low", "medium", "high", "xhigh", "max")]},
    ]

for line in sys.stdin:
    msg = json.loads(line)
    method, req_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method == "initialize":
        compact = "compaction" in params["clientCapabilities"].get("session", {})
        meta = {} if mode == "nosteer" else {"_meta": {"steering": {"supported": True}}}
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentCapabilities": {}, **meta}})
    elif method == "_session/steering":  # with no turn running
        send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": "promptRequired", "reason": "noRunningTurn"}})
    elif method == "session/load":
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "busy",
              "data": {"reason": "thread_active_writer"}}})
    elif method == "session/new":
        state["params"] = params
        state["env"] = {k: os.environ.get(k) for k in ("NO_BROWSER", "INITIAL_AGENT_MODE")}
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "thr-1", "configOptions": options()}})
    elif method == "session/set_config_option":
        state["set"].append([params["configId"], params["value"]])
        if params["configId"] == "model":
            state["model"] = params["value"]
        else:
            state["effort"] = params["value"]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": options()}})
    elif method == "quota/status":
        send({"jsonrpc": "2.0", "id": req_id, "result": quota})
    elif method == "session/prompt":
        sid = params["sessionId"]
        if params["prompt"][0]["text"] == "/compact":
            assert compact
            def update(**fields):
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": fields}})
            if mode == "missing":
                send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "other", "update": {
                    "sessionUpdate": "compaction_update", "compactionId": "other", "status": "completed"}}})
            else:
                update(sessionUpdate="compaction_update", compactionId="c", status="completed" if mode != "failed" else "failed")
            if mode == "ok":
                update(sessionUpdate="usage_update", used=4, size=100)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled" if mode == "cancel" else "end_turn"}})
            continue
        if mode == "quota":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32003, "message": "Usage limit reached"}})
            continue
        if mode == "permission":
            send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
                "sessionId": sid, "toolCall": {"toolCallId": "t1", "title": "rm -rf /"},
                "options": [{"optionId": "yes", "kind": "allow_once", "name": "Allow"},
                            {"optionId": "no", "kind": "reject_once", "name": "Reject"}]}})
            answer = json.loads(sys.stdin.readline())
            state["permission"] = answer["result"]["outcome"]
        if mode in ("steer", "late", "nosteer"):
            # The turn runs until it is told to end; a steer meanwhile joins it (or, "late", comes too late).
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working"}}}})
            steered = []
            for turn_line in sys.stdin:
                inner = json.loads(turn_line)
                if inner.get("method") == "_session/steering":
                    assert inner["params"]["sessionId"] == sid
                    assert inner["params"]["_meta"] == {"steering": {"idleBehavior": "promptRequired"}}
                    outcome = "promptRequired" if mode == "late" else "injected"
                    if outcome == "injected":
                        steered.append(inner["params"]["prompt"][0]["text"])
                    send({"jsonrpc": "2.0", "id": inner["id"], "result": {"outcome": outcome}})
                elif inner.get("method") == "end_turn_now":
                    break
            send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": " answered: " + " | ".join(steered)}}}})
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue
        send({"jsonrpc": "2.0", "method": "quota/status_update", "params": quota})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": json.dumps({k: state[k] for k in state if k != "env"} | state["env"])}}}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
'''


class _FakeCodex(CodexProcess):
    def __init__(self, script: Path, *args: Any, fake_mode: str = "ok", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._script = script
        self._fake_mode = fake_mode

    def _acp_argv(self, extra_dirs):
        super()._acp_argv(extra_dirs)
        return [sys.executable, "-u", str(self._script)]

    def _extra_env(self) -> dict[str, str]:
        return {**super()._extra_env(), "FAKE_ACP_MODE": self._fake_mode}


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "fake_codex.py"
    path.write_text(FAKE_CODEX)
    return path


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.mark.asyncio
async def test_a_turn_sends_the_prompt_directories_model_and_effort(tmp_path: Path, script: Path) -> None:
    import json

    ws = _workspace(tmp_path)
    extra = tmp_path / "extra"
    extra.mkdir()
    seen: list[dict] = []
    proc = _FakeCodex(script, workspace=ws, agent_name="main", model="codex/gpt-6-luna", effort="max",
                      add_dirs=[extra], permission_mode="auto", on_rate_limit=seen.append)
    await proc.start(None)
    try:
        result = await proc.send_message("hello", raw=True)
        state = json.loads(result.text)
        assert state["params"]["systemPrompt"]["mode"] == "append"
        assert state["params"]["systemPrompt"]["content"][0]["text"]
        assert str(extra) in state["params"]["additionalDirectories"]
        assert state["set"] == [["model", "gpt-6-luna"], ["reasoning_effort", "max"]]
        assert state["NO_BROWSER"] == "1" and state["INITIAL_AGENT_MODE"] == "agent-full-access"
        assert proc.turn_model == "gpt-6-luna"
        assert seen and seen[0]["type"] == "codex_quota"
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_prepare_opens_the_session_and_prompts_nothing(tmp_path: Path, script: Path) -> None:
    """A prepared agent (``AgentRuntime.prepare``) opens its session (MCP connect, model-free) before the first turn,
    which then reuses it."""
    import json

    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", model="codex/gpt-6-luna",
                      permission_mode="auto")
    await proc.start(None)
    try:
        await proc.prepare()
        assert proc.session_id == "thr-1"
        state = json.loads((await proc.send_message("hello", raw=True)).text)
        assert state["set"] == [["model", "gpt-6-luna"]]  # the session/new of the prepare, not a second one
    finally:
        await proc.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("permission_mode", "outcome"), [
    ("auto", {"outcome": "selected", "optionId": "yes"}),
    ("acceptEdits", {"outcome": "selected", "optionId": "no"}),
])
async def test_leaving_the_sandbox_is_allowed_only_on_full_access(
    tmp_path: Path, script: Path, permission_mode: str, outcome: dict,
) -> None:
    import json

    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", model="gpt-6.3-astra",
                      permission_mode=permission_mode, fake_mode="permission")
    await proc.start(None)
    try:
        state = json.loads((await proc.send_message("go", raw=True)).text)
        assert state["permission"] == outcome
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_a_used_up_plan_ends_the_turn_limited_until_its_reset(tmp_path: Path, script: Path) -> None:
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", model="gpt-6.3-astra",
                      permission_mode="auto", fake_mode="quota")
    await proc.start(None)
    try:
        result = await proc.send_message("hi", raw=True)
        assert result.limited
        assert result.limit_resets == pytest.approx(1797184800.0)  # 2026-12-13T18:00:00Z
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_a_model_the_plan_lacks_fails_the_turn_naming_the_offered_ones(tmp_path: Path, script: Path) -> None:
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", model="gpt-6.2-sol",
                      permission_mode="auto")
    await proc.start(None)
    try:
        for _ in range(2):  # and again on the next turn, never falling back to another model
            with pytest.raises(ConfigurationError, match="offers no gpt-6.2-sol.*gpt-6-luna, gpt-6.3-astra"):
                await proc.send_message("hi", raw=True)
        assert proc.session_id is None
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_claubs_generated_config_refuses_codex(tmp_path: Path, script: Path) -> None:
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", model="gpt-6.3-astra",
                      host_config=False)
    with pytest.raises(ConfigurationError, match="machine topics"):
        await proc.start(None)


def test_a_machine_topic_runs_codex_acp_over_ssh_with_its_mode(tmp_path: Path) -> None:
    ssh_cfg = tmp_path / "ssh_config"
    ssh_cfg.write_text("Host box\n")
    proc = CodexProcess(workspace=_workspace(tmp_path), agent_name="playground", model="gpt-6.3-astra",
                        host_config=True, permission_mode="auto", remote=Remote("box", ssh_cfg, 19400, 9400))
    cmd, _cwd, _env = proc._spawn()
    assert cmd[0] == "ssh" and "19400:127.0.0.1:9400" in cmd
    assert cmd[-1].endswith("codex-acp")
    assert "INITIAL_AGENT_MODE=agent-full-access" in cmd[-1] and "NO_BROWSER=1" in cmd[-1]


SNAPSHOT = {"pools": [
    {"poolId": "codex", "meters": [
        {"meterId": "primary", "usedPercent": 42, "window": "PT5H", "resetsAt": "2026-12-13T18:00:00Z"},
        {"meterId": "secondary", "usedPercent": 100, "window": "P7D", "resetsAt": "2026-12-18T00:00:00Z"},
    ]},
    {"poolId": "credits", "meters": [{"meterId": "balance", "usedPercent": 100}]},
]}


def test_codex_quota_becomes_the_codex_provider(tmp_path: Path) -> None:
    usage = from_codex_quota(SNAPSHOT, now=1.0)
    assert usage is not None and usage.label == "Codex"
    assert usage.windows["five_hour"].utilization == pytest.approx(0.42)
    assert usage.windows["seven_day"].utilization == pytest.approx(1.0)
    assert codex_quota_reset(SNAPSHOT) == pytest.approx(1797552000.0)  # 2026-12-18T00:00:00Z
    assert from_codex_quota({"pools": []}, now=1.0) is None

    tracker = UsageTracker(tmp_path / "usage.json", clock=lambda: 5.0)
    tracker.observe({"type": "codex_quota", "payload": SNAPSHOT})
    assert tracker.latest is not None and "codex" in tracker.latest.providers


async def _turn_running(proc: CodexProcess) -> None:
    import asyncio

    for _ in range(200):
        if proc._active_turn is not None and proc._active_turn.pieces + proc._active_turn._current_chunks:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the fake turn never started")


async def _steer_into_turn(proc: CodexProcess, *, steerable: bool, message: str) -> tuple[bool, str]:
    import asyncio

    turn = asyncio.create_task(proc.send_message("go", raw=True, steerable=steerable))
    await _turn_running(proc)
    receipts = []
    took = await proc.steer(message, receipts.append)
    assert receipts == ([True] if took else [])
    await proc._client.notify("end_turn_now", {})
    return took, (await turn).text


@pytest.mark.asyncio
async def test_a_message_steers_into_the_running_chat_turn(tmp_path: Path, script: Path) -> None:
    """``_session/steering`` adds the message to the running Codex turn, whose one reply answers both."""
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", permission_mode="auto",
                      fake_mode="steer")
    await proc.start(None)
    try:
        assert not await proc.steer("before any turn")
        took, text = await _steer_into_turn(proc, steerable=True, message="also this")
        assert took
        assert text == "working answered: also this"
        assert proc.steers_waiting == 0
    finally:
        await proc.stop()


@pytest.mark.parametrize(("mode", "steerable"), [
    ("steer", False),   # a scheduled, heartbeat or /compact turn takes no steers
    ("late", True),     # the turn ended before Codex took it in: promptRequired
    ("nosteer", True),  # an adapter without the extension
])
@pytest.mark.asyncio
async def test_a_message_codex_cannot_take_mid_turn_is_left_to_queue(
    tmp_path: Path, script: Path, mode: str, steerable: bool,
) -> None:
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", permission_mode="auto",
                      fake_mode=mode)
    await proc.start(None)
    try:
        took, text = await _steer_into_turn(proc, steerable=steerable, message="also this")
        assert not took
        assert text == "working answered:"
    finally:
        await proc.stop()


@pytest.mark.asyncio
async def test_busy_codex_resume_preserves_session(tmp_path: Path, script: Path) -> None:
    from claude_assistant.agent_process import SessionBusy

    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main")
    await proc.start("saved")
    try:
        with pytest.raises(SessionBusy):
            await proc.send_message("/compact", raw=True)
        assert proc._pending_resume == "saved"
    finally:
        await proc.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "unmetered", "failed", "missing", "cancel"])
async def test_codex_compact_requires_confirmation(tmp_path: Path, script: Path, mode: str) -> None:
    proc = _FakeCodex(script, workspace=_workspace(tmp_path), agent_name="main", fake_mode=mode)
    await proc.start(None)
    try:
        assert proc.supports_idle_compaction
        proc._context_pct = 65
        result = await proc.send_message("/compact", raw=True)
        if mode in ("ok", "unmetered"):
            assert not result.text
            assert proc.context_pct == (4 if mode == "ok" else None)
        else:
            assert result.text
            assert proc.context_pct == 65
    finally:
        await proc.stop()
