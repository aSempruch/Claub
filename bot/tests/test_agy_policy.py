"""Tests for Antigravity CLI generated-config policy (``agy_policy`` and ``hooks/agy-policy-hook.py``)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from claude_assistant.agy_policy import POLICY_ENV_VAR, build_policy, evaluate_tool_call
from claude_assistant.claub_config import compile_config

REPO = Path(__file__).resolve().parents[2]
HOOK_SCRIPT = REPO / "hooks" / "agy-policy-hook.py"


def _make_policy(tmp_path: Path, *, web_fetch: bool = False, delegation: bool = False, webfetch_hook: bool = False):
    src = tmp_path / "src"
    src.mkdir()
    cfg = [
        "version: 1",
        "model: gemini-4-neon",
        "tools:",
        f"  web_fetch: {'true' if web_fetch else 'false'}",
        f"  delegation: {'true' if delegation else 'false'}",
        "  mcp:",
        "    allow:",
        "      memory: ['*']",
        "      git: ['status']",
        "files:",
        "  read: true",
        "  write: true",
        "  deny: ['.env', 'secrets/*']",
    ]
    if webfetch_hook:
        cfg += [
            "hooks:",
            "  pre_tool_use:",
            "    - tools: [WebFetch]",
            f"      command: {REPO / 'hooks' / 'webfetch-block-internal.py'}",
        ]
    (src / "claub.yaml").write_text("\n".join(cfg) + "\n")
    out = tmp_path / "compiled"
    compile_config(src, out)
    ws = tmp_path / "workspace"
    (ws / "topics" / "main").mkdir(parents=True)
    (tmp_path / "machines" / "box" / "topics" / "box").mkdir(parents=True)
    return ws, build_policy(
        workspace=ws,
        config_dir=out,
        granted_mcp={"mcpServers": {"git": {"type": "stdio", "command": "git-mcp"}}},
        harness_mcp={"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp"}}},
        allowed_tools_additional=["mcp__git__status"],
        disallowed_tools=["mcp__git__push"],
        mcp_servers_allowed=frozenset({"memory"}),
    )


def test_policy_blocks_shell_git_machines_deny_and_ungranted_mcp(tmp_path: Path) -> None:
    ws, policy = _make_policy(tmp_path, web_fetch=True, webfetch_hook=True)

    # Shell always denied
    ok, reason = evaluate_tool_call(policy, "run_command", {"CommandLine": "ls"})
    assert not ok and "Shell" in reason

    # Native delegation denied when tools.delegation is false
    ok, _ = evaluate_tool_call(policy, "invoke_subagent", {"Role": "helper"})
    assert not ok

    # Workspace file reads & writes allowed
    assert evaluate_tool_call(policy, "read_file", {"Path": str(ws / "topics" / "main" / "note.md")})[0]
    assert evaluate_tool_call(policy, "write_file", {"Path": str(ws / "topics" / "main" / "note.md")})[0]

    # files.deny enforced inside topic folders
    assert not evaluate_tool_call(policy, "read_file", {"Path": str(ws / "topics" / "main" / ".env")})[0]
    assert not evaluate_tool_call(policy, "write_file", {"Path": str(ws / "topics" / "main" / "secrets" / "key.txt")})[0]

    # .git and .claude writes denied
    assert not evaluate_tool_call(policy, "write_file", {"Path": str(ws / ".git" / "config")})[0]
    assert not evaluate_tool_call(policy, "edit_file", {"Path": str(ws / "topics" / "main" / ".claude" / "settings.json")})[0]

    # machines/ readable, never writable
    machine_file = tmp_path / "machines" / "box" / "topics" / "box" / "TOPIC.md"
    assert evaluate_tool_call(policy, "read_file", {"Path": str(machine_file)})[0]
    assert not evaluate_tool_call(policy, "write_file", {"Path": str(machine_file)})[0]

    # Outside workspace denied
    assert not evaluate_tool_call(policy, "read_file", {"Path": "/etc/passwd"})[0]
    assert not evaluate_tool_call(policy, "write_file", {"Path": "/tmp/evil.txt"})[0]

    # MCP grants enforced
    assert evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "memory", "ToolName": "search"})[0]
    assert evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "git", "ToolName": "status"})[0]
    assert not evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "git", "ToolName": "push"})[0]
    assert not evaluate_tool_call(policy, "call_mcp_tool", {"ServerName": "hass", "ToolName": "call_service"})[0]

    # WebFetch guard blocks localhost / internal IPs
    assert not evaluate_tool_call(policy, "read_url", {"Url": "http://127.0.0.1:9400/status"})[0]
    assert not evaluate_tool_call(policy, "read_url", {"Url": "http://localhost/admin"})[0]
    assert not evaluate_tool_call(policy, "read_url", {"Url": "http://mac-link:9500/"})[0]


def test_hook_script_passthrough_without_env_and_enforces_with_env(tmp_path: Path) -> None:
    # Without CLAUB_AGY_POLICY_FILE: explicit allow so host-config / interactive agy is untouched
    env = {k: v for k, v in os.environ.items() if k != POLICY_ENV_VAR}
    res = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "id"}}}),
        capture_output=True, text=True, env=env, check=True,
    )
    assert json.loads(res.stdout) == {"decision": "allow"}

    # With CLAUB_AGY_POLICY_FILE: enforces deny/allow cleanly
    ws, policy = _make_policy(tmp_path)
    pfile = tmp_path / "policy.json"
    pfile.write_text(json.dumps(policy))
    env[POLICY_ENV_VAR] = str(pfile)

    denied = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "id"}}}),
        capture_output=True, text=True, env=env, check=True,
    )
    body = json.loads(denied.stdout)
    assert body["decision"] == "deny" and "Shell" in body["reason"]

    allowed = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(ws / "topics" / "main" / "ok.md")}}}),
        capture_output=True, text=True, env=env, check=True,
    )
    assert json.loads(allowed.stdout) == {"decision": "allow"}
