"""Pure helpers for the sandbox MCP server — no I/O, unit-testable."""
from __future__ import annotations

import posixpath
import re

# Must start AND end with an alphanumeric so option flags (`-e`, `--pre`) and a
# bare `.` are rejected. Kept in lockstep with the bridge's copy, but that copy
# is the enforcing control — see validate_packages below.
PACKAGE_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(==[A-Za-z0-9][A-Za-z0-9._+!-]*)?$"
)


def validate_packages(packages: list[str]) -> list[str]:
    """Return *packages* unchanged if every name is a bare (optionally pinned)
    distribution name.

    CONVENIENCE ONLY — it saves the agent a round trip and gives a clearer
    error. The enforcing copy lives in the bridge (scripts/exec-bridge/
    helpers.py), because the bridge is the only component a compromised bot
    container cannot tamper with. Never treat this copy as the control, and
    never build an install command here — the MCP forwards names, the bridge
    builds the argv.
    """
    if not packages:
        raise ValueError("no packages given")
    for name in packages:
        if not PACKAGE_RE.match(name):
            raise ValueError(f"invalid package name: {name!r}")
    return packages


# Convenience copies of the bridge's checks, so `configure` rejects a bad
# setting at once instead of persisting it and failing every later run.
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
RESERVED_ENV = frozenset({"PATH", "HOME", "MPLCONFIGDIR", "UV_CACHE_DIR",
                          "UV_PYTHON_DOWNLOADS"})
OUTPUT_LIMIT = 30000


def validate_env(env: dict) -> dict[str, str]:
    if not isinstance(env, dict) or len(env) > 64:
        raise ValueError("env must be an object with at most 64 variables")
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            raise ValueError(f"invalid environment variable name: {key!r}")
        if key in RESERVED_ENV:
            raise ValueError(f"{key} is set by the sandbox"
                             + ("; use path_prepend instead" if key == "PATH" else ""))
        if not isinstance(value, str) or "\0" in value or len(value) > 8192:
            raise ValueError(f"invalid value for {key}")
    return dict(env)


def validate_path_prepend(entries: list[str]) -> list[str]:
    if not isinstance(entries, list) or len(entries) > 16:
        raise ValueError("path_prepend must be a list of at most 16 entries")
    for entry in entries:
        if (not isinstance(entry, str) or not entry or len(entry) > 1024
                or any(c in entry for c in ":\0\n")):
            raise ValueError(f"invalid path_prepend entry: {entry!r}")
    return [posixpath.normpath(e) for e in entries]


def relative_dir(path: str, workspace: str) -> str | None:
    """Map an absolute container path to workspace-relative ("" for the root).
    None when it lies outside the workspace."""
    path = posixpath.normpath(path)
    if path == workspace:
        return ""
    if path.startswith(workspace + "/"):
        return path[len(workspace) + 1:]
    return None


def resolve_cwd(cwd: str, workspace: str) -> str:
    """Resolve a `cwd` argument (absolute inside the workspace, or relative to
    its root) to a workspace-relative path. Raises ValueError outside it."""
    if "\0" in cwd or "\n" in cwd:
        raise ValueError("invalid cwd")
    absolute = cwd if cwd.startswith("/") else f"{workspace}/{cwd}"
    rel = relative_dir(absolute, workspace)
    if rel is None:
        raise ValueError(f"cwd {cwd!r} is outside your workspace {workspace}")
    return rel


def absolute_dir(rel: str, workspace: str) -> str:
    return f"{workspace}/{rel}" if rel else workspace


def truncate_middle(text: str, limit: int = OUTPUT_LIMIT) -> str:
    """Keep the start and the end of long output, marking what was dropped."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 5
    tail = limit - head
    return (text[:head] + f"\n[... {len(text) - limit} characters truncated ...]\n"
            + text[-tail:])


def format_result(data: dict, notes: list[str] = ()) -> str:
    """Render a bridge result as terminal-style text: output, then status."""
    stdout = data.get("stdout", "").rstrip("\n")
    stderr = data.get("stderr", "").rstrip("\n")
    body = truncate_middle("\n".join(s for s in (stdout, stderr) if s))
    lines = [body] if body else []
    if data.get("stdout_truncated") or data.get("stderr_truncated"):
        lines.append("[Output past 1 MiB was cut off by the sandbox.]")
    if data.get("timed_out"):
        lines.append(f"Timed out after {data.get('duration_s', '?')}s; the container was killed.")
    elif data.get("exit_code"):
        lines.append(f"Exit code {data['exit_code']}")
    if not lines:
        lines.append("(no output)")
    lines.extend(notes)
    return "\n".join(lines)
