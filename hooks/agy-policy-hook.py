#!/usr/bin/env python3
"""PreToolUse hook for Antigravity CLI (``agy``) enforcing Claub's generated policy.

Wired into ``~/.gemini/config/hooks.json`` inside the Claub container. When
``CLAUB_AGY_POLICY_FILE`` is unset (host-config or ordinary interactive ``agy`` use), it
exits 0 with ``{"decision": "allow"}`` immediately (``agy`` treats a missing ``decision``
on ``PreToolUse`` as a denial). When set, it loads that process's private policy JSON and
emits ``{"decision": "deny", "reason": "..."}`` for any disallowed tool call so the model
receives a clean policy error without aborting its turn.

Standard library only so it runs cleanly under system ``python3`` without the bot venv.
"""
from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

POLICY_ENV_VAR = "CLAUB_AGY_POLICY_FILE"
HARNESS_SERVERS = frozenset({"schedules", "memory", "voice", "reach", "topics", "pages", "passwords", "subagents"})
SHELL_TOOLS = frozenset({"run_command", "manage_task", "send_command_input", "command_status"})
READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item", "list_dir", "find_by_name", "grep_search"})
WRITE_TOOLS = frozenset({"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"})
WEB_SEARCH_TOOLS = frozenset({"search_web"})
WEB_FETCH_TOOLS = frozenset({"read_url", "read_url_content"})
DELEGATION_TOOLS = frozenset({"invoke_subagent", "define_subagent", "manage_subagents", "send_message", "run_workflow", "swarm"})
HARMLESS_TOOLS = frozenset({"update_steps", "list_resources", "read_resource"})
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".claub")
BLOCKED_NAMES = frozenset({"localhost", "host.docker.internal", "gateway.docker.internal", "mac-link", "exec-bridge"})
_TOOL_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")


def _tool_server(name: str) -> str:
    return _TOOL_UNSAFE.sub("_", name)


def _extract_path(args: dict[str, Any]) -> str | None:
    for key in ("Path", "AbsolutePath", "TargetFile", "DirectoryPath", "SearchPath", "SearchDirectory", "path", "file_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _resolve_path(raw: str, workspace: str) -> Path:
    p = Path(raw)
    if not p.is_absolute():
        p = Path(workspace) / p
    return Path(os.path.realpath(p))


def _inside_any(path: Path, roots: list[str]) -> bool:
    for root in roots:
        try:
            path.relative_to(Path(os.path.realpath(root)))
            return True
        except ValueError:
            continue
    return False


def _matches_topic_deny(path: Path, workspace: Path, machines: Path, patterns: list[str]) -> str | None:
    rel: Path | None = None
    for base, depth in ((workspace / "topics", 1), (machines, 3)):
        try:
            sub = path.relative_to(Path(os.path.realpath(base)))
        except ValueError:
            continue
        if len(sub.parts) > depth:
            rel = Path(*sub.parts[depth:])
            break
    if rel is None:
        return None
    rel_posix = rel.as_posix()
    for pat in patterns:
        if fnmatch.fnmatch(rel_posix, pat) or any(fnmatch.fnmatch(part, pat) for part in rel.parts):
            return pat
    return None


def _check_public_url(url: str) -> str | None:
    cleaned = re.sub(r"[\t\r\n]", "", url).strip("".join(chr(c) for c in range(0x21))).replace("\\", "/")
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", cleaned):
        cleaned = "https://" + cleaned.lstrip("/")
    try:
        parts = urlsplit(cleaned)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError as exc:
        return f"unparseable URL ({exc})"
    if parts.scheme.lower() not in ("http", "https"):
        return f"{parts.scheme}: URLs are not allowed"
    if not host:
        return f"URL has no host: {url!r}"
    if host in BLOCKED_NAMES or host.endswith(BLOCKED_SUFFIXES):
        return f"{host} is an internal hostname"
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as exc:
        return f"cannot resolve {host!r} ({exc})"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return f"{host} resolves to non-public address {ip}"
    return None


def _check_mcp(policy: dict[str, Any], server_raw: str, tool_raw: str) -> tuple[bool, str]:
    server = _tool_server(server_raw)
    full = f"mcp__{server}__{tool_raw}"
    denied = set(policy.get("denied_mcp") or ())
    if f"mcp__{server}" in denied or f"mcp__{server}__*" in denied or full in denied:
        return False, f"MCP tool {server}.{tool_raw} is denied by topic grants."
    configured = set(policy.get("configured_mcp_servers") or ())
    if server not in configured and server not in HARNESS_SERVERS:
        return False, f"MCP server {server!r} is not granted to this topic."
    allowed = set(policy.get("allowed_mcp") or ())
    if f"mcp__{server}__*" in allowed or full in allowed:
        return True, ""
    return False, f"MCP tool {server}.{tool_raw} is not in this topic's allow list."


def evaluate(policy: dict[str, Any], name: str, args: dict[str, Any]) -> tuple[bool, str]:
    if name in HARMLESS_TOOLS:
        return True, ""
    if name in SHELL_TOOLS:
        return (True, "") if policy.get("allow_shell") else (False, "Shell execution is disabled in Claub; use the sandbox MCP tool if granted.")
    if name in DELEGATION_TOOLS:
        return (True, "") if policy.get("allow_delegation") else (False, "Native delegation is disabled for this Claub instance.")
    if name in WEB_SEARCH_TOOLS:
        return (True, "") if policy.get("allow_web_search") else (False, "Web search is disabled for this Claub instance.")
    if name in WEB_FETCH_TOOLS:
        if not policy.get("allow_web_fetch"):
            return False, "Web fetch is disabled for this Claub instance."
        if policy.get("webfetch_guard"):
            url = args.get("Url") or args.get("url")
            if not isinstance(url, str):
                return False, "Web fetch URL must be a string."
            blocked = _check_public_url(url)
            if blocked:
                return False, f"Blocked URL: {blocked}"
        return True, ""
    if name == "call_mcp_tool":
        server, tool = args.get("ServerName"), args.get("ToolName")
        if not isinstance(server, str) or not isinstance(tool, str):
            return False, "Malformed MCP tool call."
        return _check_mcp(policy, server, tool)
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return _check_mcp(policy, parts[1], parts[2])
        return False, f"Malformed MCP tool name {name!r}."

    workspace = str(policy.get("workspace") or "")
    machines = str(policy.get("machines_dir") or "")
    deny_patterns = list(policy.get("deny_file_patterns") or ())

    if name in READ_TOOLS:
        if not policy.get("allow_read"):
            return False, "File reading is disabled for this Claub instance."
        raw_path = _extract_path(args)
        if raw_path:
            resolved = _resolve_path(raw_path, workspace)
            if not _inside_any(resolved, list(policy.get("read_roots") or ())):
                return False, f"Reading outside allowed directories is denied: {raw_path}"
            if pat := _matches_topic_deny(resolved, Path(workspace), Path(machines), deny_patterns):
                return False, f"Path {raw_path} matches files.deny ({pat})."
        return True, ""

    if name in WRITE_TOOLS:
        if not policy.get("allow_write"):
            return False, "File writing is disabled for this Claub instance."
        raw_path = _extract_path(args)
        if not raw_path:
            return False, "Write tool call missing target path."
        resolved = _resolve_path(raw_path, workspace)
        if machines and _inside_any(resolved, [machines]):
            return False, f"Writing to machines' topic folders is denied: {raw_path}"
        if ".git" in resolved.parts or ".claude" in resolved.parts:
            return False, f"Writing inside .git or .claude is denied: {raw_path}"
        if not _inside_any(resolved, list(policy.get("write_roots") or ())):
            return False, f"Writing outside the workspace is denied: {raw_path}"
        if pat := _matches_topic_deny(resolved, Path(workspace), Path(machines), deny_patterns):
            return False, f"Path {raw_path} matches files.deny ({pat})."
        return True, ""

    return False, f"Tool {name!r} is not allowed by Claub's generated policy."


def main() -> None:
    policy_file = os.environ.get(POLICY_ENV_VAR)
    if not policy_file:
        print(json.dumps({"decision": "allow"}))
        return
    try:
        policy = json.loads(Path(policy_file).read_text())
        payload = json.load(sys.stdin)
        tool_call = payload.get("toolCall") if isinstance(payload, dict) else None
        if not isinstance(tool_call, dict) or not isinstance(tool_call.get("name"), str):
            print(json.dumps({"decision": "deny", "reason": "Malformed PreToolUse hook payload."}))
            return
        args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        allowed, reason = evaluate(policy, tool_call["name"], args)
        if allowed:
            print(json.dumps({"decision": "allow"}))
        else:
            print(json.dumps({"decision": "deny", "reason": reason}))
    except Exception as exc:
        print(json.dumps({"decision": "deny", "reason": f"Claub policy hook failed closed ({type(exc).__name__}: {exc})"}))


if __name__ == "__main__":
    main()
