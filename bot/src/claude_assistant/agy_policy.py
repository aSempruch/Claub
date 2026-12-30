"""Generated-config tool & file policy for Antigravity CLI (``agy``) processes.

Claub's generated config (``runtime.claude_config: generated``) enforces strict boundaries:
no shell execution, no writes to ``.git`` or ``machines/``, ``files.deny`` patterns inside
topic folders, read roots limited to workspace / allowed global skills / attachments /
machines, and MCP tools restricted to the topic's grants + harness servers.

This module builds a serializable JSON policy dict per process (written to a private 0600
file named by ``CLAUB_AGY_POLICY_FILE``) and provides the pure evaluation function
``evaluate_tool_call(policy, tool_name, tool_args)`` used by both:

1. ``hooks/agy-policy-hook.py`` (``PreToolUse`` hook — cleanly blocks disallowed calls
   with a reason so the model continues its turn without aborting), and
2. ``AgyProcess._decide_permission()`` (defense-in-depth ACP permission backstop).
"""
from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import re
import socket
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .embedded_mcp import HARNESS_SERVERS
from .grants import tool_server

# Environment variable pointing ``hooks/agy-policy-hook.py`` to this process's policy JSON.
POLICY_ENV_VAR = "CLAUB_AGY_POLICY_FILE"

# Antigravity built-in tool categories.
SHELL_TOOLS = frozenset({"run_command", "manage_task", "send_command_input", "command_status"})
READ_TOOLS = frozenset({"read_file", "view_file", "view_file_outline", "view_code_item", "list_dir", "find_by_name", "grep_search"})
WRITE_TOOLS = frozenset({"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"})
_SUBAGENT_READ_MAP = {
    "Read": ("read_file", "view_file", "view_file_outline", "view_code_item"),
    "Glob": ("list_dir", "find_by_name"),
    "Grep": ("grep_search",),
}
_SUBAGENT_WRITE_MAP = {
    "Write": ("write_file", "write_to_file"),
    "Edit": ("edit_file", "replace_file_content", "multi_replace_file_content"),
}
WEB_SEARCH_TOOLS = frozenset({"search_web"})
WEB_FETCH_TOOLS = frozenset({"read_url", "read_url_content"})
DELEGATION_TOOLS = frozenset({"invoke_subagent", "define_subagent", "manage_subagents", "send_message", "run_workflow", "swarm"})
HARMLESS_TOOLS = frozenset({"update_steps", "list_resources", "read_resource"})

_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".claub")
_BLOCKED_HOST_NAMES = frozenset({"localhost", "host.docker.internal", "gateway.docker.internal", "mac-link", "exec-bridge"})


def build_policy(
    *,
    workspace: Path,
    config_dir: Path | None,
    read_roots: Iterable[Path] = (),
    add_dirs: Iterable[Path] = (),
    granted_mcp: Mapping[str, Any] | None = None,
    harness_mcp: Mapping[str, Any] | None = None,
    allowed_tools_additional: Iterable[str] = (),
    disallowed_tools: Iterable[str] = (),
    mcp_servers_allowed: frozenset[str] | None = None,
    hidden_roots: Iterable[Path] = (),
    subagent_tools: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compile a per-process generated-config policy JSON object from Claub's compiled settings. *hidden_roots*
    (the private machines' folders) are never read, though they are inside the machines' folder."""
    ws = workspace.resolve()
    machines = ws.parent / "machines"
    allow_set: set[str] = set()
    deny_patterns: list[str] = []
    extra_dirs: list[str] = []
    webfetch_guard = False

    if config_dir is not None:
        settings_path = config_dir / "settings.json"
        if settings_path.is_file():
            settings = json.loads(settings_path.read_text())
            perms = settings.get("permissions") or {}
            allow_set = set(perms.get("allow") or ())
            extra_dirs = [str(Path(p).resolve()) for p in (perms.get("additionalDirectories") or ())]
            for entry in (settings.get("hooks") or {}).get("PreToolUse") or ():
                if isinstance(entry, dict) and "WebFetch" in str(entry.get("matcher") or ""):
                    webfetch_guard = True
        policy_path = config_dir / "workspace-policy.json"
        if policy_path.is_file():
            deny_patterns = list(json.loads(policy_path.read_text()).get("deny") or ())

    # Normalize allowed roots for read vs write.
    write_roots = [str(ws)]
    for d in add_dirs:
        p = Path(d).resolve()
        if not p.is_relative_to(machines) and str(p) not in write_roots:
            write_roots.append(str(p))

    all_read_roots = list(write_roots)
    for root in (*read_roots, machines, *(Path(p) for p in extra_dirs)):
        resolved = str(Path(root).resolve())
        if resolved not in all_read_roots:
            all_read_roots.append(resolved)

    # Allowed MCP servers & tool-level allow/deny rules.
    configured_servers: set[str] = set()
    for src in (granted_mcp, harness_mcp):
        for name in (src or {}).get("mcpServers") or {}:
            configured_servers.add(tool_server(name))

    allowed_mcp: list[str] = []
    for rule in (*allow_set, *allowed_tools_additional):
        if rule.startswith("mcp__"):
            server = rule.split("__")[1]
            if mcp_servers_allowed is None or server in mcp_servers_allowed or rule in allowed_tools_additional:
                allowed_mcp.append(rule)
    for harness_name in (harness_mcp or {}).get("mcpServers") or {}:
        rule = f"mcp__{tool_server(harness_name)}__*"
        if (mcp_servers_allowed is None or tool_server(harness_name) in mcp_servers_allowed) and rule not in allowed_mcp:
            allowed_mcp.append(rule)

    denied_mcp = [r for r in disallowed_tools if r.startswith("mcp__")]

    allow_read = "Read" in allow_set
    allow_write = "Write" in allow_set or "Edit" in allow_set
    allow_web_search = "WebSearch" in allow_set
    allow_web_fetch = "WebFetch" in allow_set
    allow_delegation = "Agent" in allow_set
    allowed_read_tools: list[str] | None = None
    allowed_write_tools: list[str] | None = None

    if subagent_tools is not None:
        sub = set(subagent_tools)
        allow_web_search = allow_web_search and "WebSearch" in sub
        allow_web_fetch = allow_web_fetch and "WebFetch" in sub
        allow_delegation = allow_delegation and "Agent" in sub
        allowed_read_tools = (
            sorted({t for key, tools in _SUBAGENT_READ_MAP.items() if key in sub for t in tools})
            if allow_read else []
        )
        allowed_write_tools = (
            sorted({t for key, tools in _SUBAGENT_WRITE_MAP.items() if key in sub for t in tools})
            if allow_write else []
        )
        allow_read = bool(allowed_read_tools)
        allow_write = bool(allowed_write_tools)
        sub_whole = {r.split("__", 2)[1] for r in sub if r.startswith("mcp__") and (len(r.split("__", 2)) == 2 or r.split("__", 2)[2] in ("", "*"))}
        sub_exact = {r for r in sub if r.startswith("mcp__") and len(r.split("__", 2)) == 3 and r.split("__", 2)[2] not in ("", "*")}
        narrowed_mcp: list[str] = []
        for rule in allowed_mcp:
            parts = rule.split("__", 2)
            srv = parts[1]
            if srv in sub_whole or rule in sub_exact:
                narrowed_mcp.append(rule)
            elif len(parts) == 3 and parts[2] == "*":
                narrowed_mcp.extend(r for r in sub_exact if r.split("__", 2)[1] == srv)
        allowed_mcp = narrowed_mcp

    policy: dict[str, Any] = {
        "workspace": str(ws),
        "machines_dir": str(machines),
        "read_roots": all_read_roots,
        "write_roots": write_roots,
        "allow_shell": False,
        "allow_read": allow_read,
        "allow_write": allow_write,
        "allow_web_search": allow_web_search,
        "allow_web_fetch": allow_web_fetch,
        "allow_delegation": allow_delegation,
        "webfetch_guard": webfetch_guard,
        "deny_file_patterns": deny_patterns,
        "hidden_roots": [str(Path(p).resolve()) for p in hidden_roots],
        "configured_mcp_servers": sorted(configured_servers),
        "allowed_mcp": sorted(set(allowed_mcp)),
        "denied_mcp": sorted(set(denied_mcp)),
    }
    if allowed_read_tools is not None:
        policy["allowed_read_tools"] = allowed_read_tools
    if allowed_write_tools is not None:
        policy["allowed_write_tools"] = allowed_write_tools
    return policy


def _extract_path(args: Mapping[str, Any]) -> str | None:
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


def _inside_any(path: Path, roots: Iterable[str]) -> bool:
    for root in roots:
        try:
            path.relative_to(Path(os.path.realpath(root)))
            return True
        except ValueError:
            continue
    return False


def _matches_topic_deny(path: Path, workspace: Path, machines: Path, patterns: Iterable[str]) -> str | None:
    """Check whether *path* matches any ``files.deny`` pattern inside a topic folder."""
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
    """Return a denial reason if *url* targets an internal/private host, else None."""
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
    if host in _BLOCKED_HOST_NAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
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


def _check_mcp(policy: Mapping[str, Any], server_raw: str, tool_raw: str) -> tuple[bool, str]:
    server = tool_server(server_raw)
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


def evaluate_tool_call(
    policy: Mapping[str, Any], tool_name: str, tool_args: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, reason)`` for one Antigravity tool call under *policy*."""
    args = tool_args if isinstance(tool_args, Mapping) else {}
    name = tool_name.strip()

    if name in HARMLESS_TOOLS:
        return True, ""
    if name in SHELL_TOOLS:
        if policy.get("allow_shell"):
            return True, ""
        return False, "Shell execution is disabled in Claub; use the sandbox MCP tool if granted."
    if name in DELEGATION_TOOLS:
        if policy.get("allow_delegation"):
            return True, ""
        return False, "Native delegation is disabled for this Claub instance."
    if name in WEB_SEARCH_TOOLS:
        if policy.get("allow_web_search"):
            return True, ""
        return False, "Web search is disabled for this Claub instance."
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
        server = args.get("ServerName")
        tool = args.get("ToolName")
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
        allowed_read = policy.get("allowed_read_tools")
        if allowed_read is not None and name not in allowed_read:
            return False, f"Tool {name!r} is not in this subagent's allowed tools."
        raw_path = _extract_path(args)
        if raw_path:
            resolved = _resolve_path(raw_path, workspace)
            if not _inside_any(resolved, policy.get("read_roots") or ()):
                return False, f"Reading outside allowed directories is denied: {raw_path}"
            if _inside_any(resolved, policy.get("hidden_roots") or ()):
                return False, f"A private machine's folder is never read: {raw_path}"
            if pat := _matches_topic_deny(resolved, Path(workspace), Path(machines), deny_patterns):
                return False, f"Path {raw_path} matches files.deny ({pat})."
        return True, ""

    if name in WRITE_TOOLS:
        if not policy.get("allow_write"):
            return False, "File writing is disabled for this Claub instance."
        allowed_write = policy.get("allowed_write_tools")
        if allowed_write is not None and name not in allowed_write:
            return False, f"Tool {name!r} is not in this subagent's allowed tools."
        raw_path = _extract_path(args)
        if not raw_path:
            return False, "Write tool call missing target path."
        resolved = _resolve_path(raw_path, workspace)
        if machines and _inside_any(resolved, (machines,)):
            return False, f"Writing to machines' topic folders is denied: {raw_path}"
        if ".git" in resolved.parts or ".claude" in resolved.parts:
            return False, f"Writing inside .git or .claude is denied: {raw_path}"
        if not _inside_any(resolved, policy.get("write_roots") or ()):
            return False, f"Writing outside the workspace is denied: {raw_path}"
        if pat := _matches_topic_deny(resolved, Path(workspace), Path(machines), deny_patterns):
            return False, f"Path {raw_path} matches files.deny ({pat})."
        return True, ""

    return False, f"Tool {name!r} is not allowed by Claub's generated policy."
