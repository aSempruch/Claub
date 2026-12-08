"""MCP server exposing local git operations scoped to an agent's workspace.

Sidesteps Claude Code's hardcoded `cd`/`git -C` "bare repository attack"
heuristics by exposing git as MCP tool calls instead of bash commands.

All operations are scoped to the instance's one workspace
(``CLAUB_WORKSPACE``), with relative paths resolved from the top-level
topic's folder (``CLAUB_TOP_DIR``). Git runs as root in
the bot container, on repositories the agent can write, so a repository's own
.git/config (which beats /etc/gitconfig) must not make it run a program:
every command goes through helpers.run_git (``-c`` overrides, no pager, a
clean environment) and helpers.check_repo first refuses a repository whose
local config sets any key that names a program (fsmonitor, filters, textconv,
aliases, includes, ...) or whose git dir lies outside the workspace, except
the instance repository /claub/.git (an agent with no repo of its own commits
there). See helpers.py for the full list and why that one is allowed.

A caller's ref, branch or tag name is never parsed as an option: a value
starting with '-' is refused (``show(ref="--output=/x")`` would write any file
as root), and ``--end-of-options`` goes before it where the subcommand takes
one (show, tag; git's checkout and reset reject it, so they rely on the
refusal). Paths go after ``--``, where a leading '-' is just a name.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

# Running server.py puts its dir on sys.path; loading it by path does not.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import check_repo, run_git  # noqa: E402

AGENT_NAME = os.environ.get("CLAUB_AGENT_NAME")
if not AGENT_NAME:
    raise RuntimeError("CLAUB_AGENT_NAME environment variable is required")

WORKSPACE_DIR = (os.environ.get("CLAUB_WORKSPACE") or "").rstrip("/")
BASE_DIR = (os.environ.get("CLAUB_TOP_DIR") or "").rstrip("/")
if not WORKSPACE_DIR or not BASE_DIR:
    raise RuntimeError("CLAUB_WORKSPACE and CLAUB_TOP_DIR environment variables are required")
MAX_OUTPUT_CHARS = 8000

mcp = FastMCP("git")


def _resolve_repo(repo_path: str) -> str:
    """Resolve repo_path relative to the top-level topic's folder, inside the workspace."""
    if not repo_path:
        repo_path = "."
    resolved = os.path.realpath(os.path.join(BASE_DIR, repo_path))
    if resolved != WORKSPACE_DIR and not resolved.startswith(WORKSPACE_DIR + "/"):
        raise ValueError(f"Path escapes workspace: {repo_path}")
    if not os.path.isdir(resolved):
        raise ValueError(f"Directory not found: {resolved}")
    return resolved


def _run(repo: str, args: list[str]) -> dict:
    """Run a hardened `git -C repo <args>` and return a result dict."""
    try:
        refusal = check_repo(repo, WORKSPACE_DIR)
        if refusal:
            return {"success": False, "error": refusal, "stdout": "", "stderr": ""}
        result = run_git(repo, WORKSPACE_DIR, args)
    except subprocess.TimeoutExpired:
        return {"success": False, "error": f"git {' '.join(args)} timed out", "stdout": "", "stderr": ""}
    output = (result.stdout or "")[-MAX_OUTPUT_CHARS:]
    err = (result.stderr or "")[-MAX_OUTPUT_CHARS:]
    return {
        "success": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": output,
        "stderr": err,
    }


def _option_like(**values: str | None) -> str | None:
    """A JSON error when any caller value would be parsed as a git option, else None."""
    for name, value in values.items():
        if value and value.startswith("-"):
            return json.dumps({"success": False, "error": f"{name} must not start with '-': {value!r}"})
    return None


def _call(repo_path: str, args: list[str]) -> str:
    try:
        repo = _resolve_repo(repo_path)
    except ValueError as e:
        return json.dumps({"success": False, "error": str(e)})
    return json.dumps(_run(repo, args))


@mcp.tool()
def init(repo_path: str = ".") -> str:
    """Initialize a new git repo at repo_path (relative to workspace)."""
    return _call(repo_path, ["init"])


@mcp.tool()
def status(repo_path: str = ".") -> str:
    """Show working tree status (porcelain + branch)."""
    return _call(repo_path, ["status"])


@mcp.tool()
def add(repo_path: str, paths: list[str]) -> str:
    """Stage one or more paths. Use ['.'] to stage everything."""
    if not paths:
        return json.dumps({"success": False, "error": "paths must be non-empty"})
    return _call(repo_path, ["add", "--", *paths])


@mcp.tool()
def commit(repo_path: str, message: str) -> str:
    """Create a commit with the given message. Stages nothing — call add first."""
    if not message.strip():
        return json.dumps({"success": False, "error": "message must be non-empty"})
    return _call(repo_path, ["commit", "-m", message])


@mcp.tool()
def log(repo_path: str = ".", limit: int = 20) -> str:
    """Show commit history (oneline format)."""
    return _call(repo_path, ["log", f"-n{int(limit)}", "--oneline", "--decorate"])


@mcp.tool()
def diff(repo_path: str = ".", staged: bool = False, path: str | None = None) -> str:
    """Show diff. Set staged=True for staged changes; optional path to limit scope."""
    args = ["diff", "--no-ext-diff"]  # the forced empty diff.external would otherwise run ''
    if staged:
        args.append("--staged")
    if path:
        args.extend(["--", path])
    return _call(repo_path, args)


@mcp.tool()
def show(repo_path: str = ".", ref: str = "HEAD", path: str | None = None) -> str:
    """Show a commit (default HEAD), or a single file at that ref when path is given."""
    if refusal := _option_like(ref=ref):
        return refusal
    target = f"{ref}:{path}" if path else ref
    return _call(repo_path, ["show", "--end-of-options", target])


@mcp.tool()
def branch(repo_path: str = ".", list_all: bool = True) -> str:
    """List branches."""
    args = ["branch"]
    if list_all:
        args.append("-a")
    return _call(repo_path, args)


@mcp.tool()
def checkout(repo_path: str, ref: str, create: bool = False) -> str:
    """Checkout a branch or commit. Set create=True to create a new branch."""
    if refusal := _option_like(ref=ref):
        return refusal
    args = ["checkout"]
    if create:
        args.append("-b")
    args.append(ref)
    return _call(repo_path, args)


@mcp.tool()
def reset(repo_path: str, ref: str = "HEAD", hard: bool = False) -> str:
    """Reset to ref. Set hard=True for --hard (discards working tree changes)."""
    if refusal := _option_like(ref=ref):
        return refusal
    args = ["reset"]
    if hard:
        args.append("--hard")
    args.extend([ref, "--"])
    return _call(repo_path, args)


@mcp.tool()
def restore(repo_path: str, paths: list[str], staged: bool = False) -> str:
    """Restore files from index or HEAD. staged=True unstages."""
    if not paths:
        return json.dumps({"success": False, "error": "paths must be non-empty"})
    args = ["restore"]
    if staged:
        args.append("--staged")
    args.extend(["--", *paths])
    return _call(repo_path, args)


@mcp.tool()
def rm(repo_path: str, paths: list[str]) -> str:
    """Remove files from the working tree and index."""
    if not paths:
        return json.dumps({"success": False, "error": "paths must be non-empty"})
    return _call(repo_path, ["rm", "--", *paths])


@mcp.tool()
def mv(repo_path: str, source: str, dest: str) -> str:
    """Move/rename a file."""
    return _call(repo_path, ["mv", "--", source, dest])


@mcp.tool()
def tag(repo_path: str = ".", name: str | None = None, ref: str | None = None, message: str | None = None) -> str:
    """Create or list tags. Omit name to list all tags. Provide message for an annotated tag."""
    if not name:
        return _call(repo_path, ["tag", "--list"])
    if not name.strip():
        return json.dumps({"success": False, "error": "tag name must be non-empty"})
    if refusal := _option_like(name=name, ref=ref):
        return refusal
    args = ["tag"]
    if message:
        args.extend(["-a", "-m", message])
    args.extend(["--end-of-options", name])
    if ref:
        args.append(ref)
    return _call(repo_path, args)


@mcp.tool()
def tag_delete(repo_path: str, name: str) -> str:
    """Delete a local tag."""
    if not name.strip():
        return json.dumps({"success": False, "error": "tag name must be non-empty"})
    if refusal := _option_like(name=name):
        return refusal
    return _call(repo_path, ["tag", "-d", "--end-of-options", name])


if __name__ == "__main__":
    mcp.run(transport="stdio")
