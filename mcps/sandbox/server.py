"""MCP server exposing a throwaway execution sandbox to a Claub agent.

`run` POSTs to /exec; `install` POSTs package NAMES to /install.
Both use internet access through a host-managed LAN-blocking firewall. Follows the pdf-render /
file-download shape: agent name comes from the environment (never a tool
parameter), so an agent cannot address another agent's sandbox.

Every job is a fresh container, so the shell state that should outlive a call
lives here: the working directory the last command ended in, plus the env and
PATH entries set with `configure`. It is kept in a small JSON file in the
workspace so it survives the agent's idle reaper and is shared by the agent's
text and voice copies. The bridge re-validates everything it is sent.

The sandbox sees the instance's one workspace (``CLAUB_WORKSPACE``), starts
in the conversation's top-level topic folder (``CLAUB_TOP_DIR``), and keeps
its shell state per conversation in ``<top>/.claub-sandbox/<conversation>.json``,
starting from the topic's own ``<top>/.claub-sandbox.json`` (whose ``cwd`` is
relative to the top folder). State files unused for 30 days are removed when
one is loaded.
"""
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

import httpx

# Resolve helpers.py next to this file regardless of cwd — running the server
# directly puts its dir on sys.path, but loading it by path (as the tests do)
# does not. Same pattern as scripts/exec-bridge/bridge.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import (
    absolute_dir,
    format_result,
    relative_dir,
    resolve_cwd,
    validate_env,
    validate_packages,
    validate_path_prepend,
)

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

from mcp.server.fastmcp import FastMCP

AGENT_NAME = os.environ.get("CLAUB_AGENT_NAME")
if not AGENT_NAME:
    raise RuntimeError("CLAUB_AGENT_NAME environment variable is required but not set")

# No default address: the deployment names the exec bridge.
BRIDGE_URL = (os.environ.get("EXEC_BRIDGE_URL") or "").strip().rstrip("/")
if not BRIDGE_URL:
    raise RuntimeError("EXEC_BRIDGE_URL environment variable is required but not set")
BRIDGE_SECRET = os.environ.get("EXEC_BRIDGE_SECRET", "")
# The instance's one workspace, the top-level topic's folder, the conversation.
WORKSPACE_DIR = (os.environ.get("CLAUB_WORKSPACE") or "").rstrip("/")
TOP_DIR = (os.environ.get("CLAUB_TOP_DIR") or "").rstrip("/")
CONVERSATION = os.environ.get("CLAUB_CONVERSATION_ID") or ""
if not WORKSPACE_DIR or not TOP_DIR or not CONVERSATION:
    raise RuntimeError("CLAUB_WORKSPACE, CLAUB_TOP_DIR and CLAUB_CONVERSATION_ID environment variables are required")
TOP = relative_dir(TOP_DIR, WORKSPACE_DIR)
if not TOP:
    raise RuntimeError(f"CLAUB_TOP_DIR {TOP_DIR} is not a folder inside {WORKSPACE_DIR}")
STATE_DIR = Path(TOP_DIR) / ".claub-sandbox"
STATE_FILE = STATE_DIR / (CONVERSATION.replace("/", "_") + ".json")
START_FILE = Path(TOP_DIR) / ".claub-sandbox.json"
STATE_MAX_AGE_S = 30 * 86400
HTTP_TIMEOUT = 600  # < MCP_TOOL_TIMEOUT, > bridge total

mcp = FastMCP("sandbox")
_state_lock = threading.Lock()


class BridgeError(Exception):
    pass


def _prune_states() -> None:
    """Remove per-conversation state files unused for 30 days."""
    cutoff = time.time() - STATE_MAX_AGE_S
    try:
        entries = list(os.scandir(STATE_DIR))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False) and entry.name.endswith(".json") \
                    and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                os.unlink(entry.path)
        except OSError:
            pass


def _load_state() -> dict:
    """Read the persisted shell state, dropping anything malformed.

    A conversation without its own file starts from its topic's
    ``.claub-sandbox.json``, whose ``cwd`` is relative to the top folder.
    """
    state = {"cwd": TOP, "env": {}, "path_prepend": []}
    _prune_states()
    source = STATE_FILE if STATE_FILE.exists() else START_FILE
    try:
        raw = json.loads(source.read_text())
    except (OSError, ValueError):
        return state
    if not isinstance(raw, dict):
        return state
    cwd = raw.get("cwd") or "."
    if source is START_FILE and isinstance(cwd, str) and not cwd.startswith("/"):
        cwd = os.path.normpath(os.path.join(TOP, cwd))
    try:
        state["cwd"] = resolve_cwd(cwd, WORKSPACE_DIR)
    except (TypeError, ValueError):
        pass
    try:
        state["env"] = validate_env(raw.get("env") or {})
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        state["path_prepend"] = validate_path_prepend(raw.get("path_prepend") or [])
    except (TypeError, ValueError):
        pass
    return state


def _save_state(state: dict) -> None:
    tmp = STATE_FILE.with_name(f".{STATE_FILE.name}.{os.getpid()}.tmp")
    try:
        STATE_FILE.parent.mkdir(exist_ok=True)
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        logger.warning("could not save sandbox state: %s", e)


def _post(path: str, payload: dict) -> dict:
    # Every job mounts {workspace}/.git read-only, and Docker resolves a
    # symlinked bind source on the host: a link there would mount whatever it
    # names into the job. Jobs cannot make one (.git is a mount point in each),
    # but refuse it anyway, before the bridge sees the request.
    # Every topic folder's .git (and .claude) is such a mount.
    try:
        gits = [os.path.join(e.path, name) for e in os.scandir(os.path.join(WORKSPACE_DIR, "topics"))
                for name in (".git", ".claude")]
    except OSError:
        gits = []
    for git in gits:
        if os.path.islink(git):
            raise BridgeError(f"{git} is a symlink; ask the operator to remove it "
                              "before running sandbox jobs.")
    payload = {**payload, "top": TOP}
    try:
        resp = httpx.post(
            f"{BRIDGE_URL}/{path}/{AGENT_NAME}",
            json=payload,
            headers={"X-Exec-Secret": BRIDGE_SECRET},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()
    except httpx.ConnectError:
        raise BridgeError("sandbox bridge is not running on the host (connection refused). "
                          "Ask the operator to start the exec bridge.")
    except httpx.HTTPStatusError as e:
        detail = ""
        try:
            detail = ": " + str(e.response.json().get("error", ""))
        except Exception:
            pass
        raise BridgeError(f"sandbox bridge returned HTTP {e.response.status_code}{detail}")
    except httpx.HTTPError as e:
        raise BridgeError(f"sandbox bridge request failed: {e}")


def _describe(state: dict) -> str:
    env = state["env"]
    return "\n".join([
        f"Working directory: {absolute_dir(state['cwd'], WORKSPACE_DIR)}",
        "Environment: " + (", ".join(f"{k}={v}" for k, v in env.items()) if env else "(none)"),
        "PATH prepend: " + (", ".join(state["path_prepend"]) or "(none)"),
    ])


@mcp.tool()
def run(command: str, cwd: str | None = None, timeout: int = 180) -> str:
    """Run a shell command in your sandbox, like a terminal that remembers where you are.

    The working directory carries over between calls: after `cd myproject`, the
    next command starts in myproject. Pass `cwd` to start somewhere else
    (absolute, or relative to your workspace root); that carries over too.
    Shell variables and background processes do not survive a call; set
    lasting environment variables and PATH entries with `configure`.

    Each call runs in a fresh container that mounts ONLY your workspace (at
    the same path as in your file tools) and, read-only, the Discord attachments you were
    sent (at the /claub/attachments/<you>/... paths you were given), and
    holds no secrets, no Claude credentials, and no other agent's data. Convert
    attachments Read cannot open (.docx, .xlsx, archives) here, and cp the ones
    worth keeping into your workspace. Files you write to your workspace
    persist; everything else is discarded. Internet access is enabled;
    host/private networks are blocked; localhost works within one call. Prefer
    uv run / uv sync for Python projects. Emit a rendered file to Discord with
    [FILE:<absolute path of the output>].

    Args:
        command: Shell command line (e.g. "uv run pytest -q").
        cwd: Directory to start in instead of the current one.
        timeout: Seconds before the container is killed (default 180, max 600).

    Returns:
        stdout then stderr (long output keeps its start and end), then the exit
        code when nonzero and the new working directory when it changed.
    """
    with _state_lock:
        state = _load_state()
    previous = state["cwd"]
    notes = []
    if cwd is not None:
        try:
            start = resolve_cwd(cwd, WORKSPACE_DIR)
        except ValueError as e:
            return f"Error: {e}"
        if not os.path.isdir(absolute_dir(start, WORKSPACE_DIR)):
            return f"Error: directory {absolute_dir(start, WORKSPACE_DIR)} does not exist"
    else:
        start = previous
        if not os.path.isdir(absolute_dir(start, WORKSPACE_DIR)):
            notes.append(f"{absolute_dir(start, WORKSPACE_DIR)} no longer exists; "
                         f"started in {absolute_dir(TOP, WORKSPACE_DIR)}.")
            start = TOP
    try:
        data = _post("exec", {"command": command, "timeout": timeout, "cwd": start,
                              "env": state["env"], "path_prepend": state["path_prepend"]})
    except BridgeError as e:
        return f"Error: {e}"

    # No pwd (timeout, `exec`, overflowed stderr): stay where the call started.
    final = start
    announce = True
    pwd = data.get("pwd")
    if pwd:
        final = relative_dir(pwd, WORKSPACE_DIR)
        if final is None:
            notes.append(f"{pwd} is outside your workspace and does not persist; "
                         f"the next command starts in {absolute_dir(TOP, WORKSPACE_DIR)}.")
            final, announce = TOP, False
    if final != previous:
        with _state_lock:
            current = _load_state()
            current["cwd"] = final
            _save_state(current)
        if announce:
            notes.append(f"Working directory is now {absolute_dir(final, WORKSPACE_DIR)}")
    return format_result(data, notes)


@mcp.tool()
def configure(env: dict[str, str] | None = None,
              path_prepend: list[str] | None = None) -> str:
    """Set environment variables and PATH entries for every later `run`.

    Like exporting in a shell profile: settings persist until changed. Each
    argument you pass REPLACES its previous value; pass {} or [] to clear it,
    or leave it out to keep it. Call with no arguments to see the current
    settings and working directory.

    Args:
        env: Variables such as {"PYTHONPATH": "src", "DJANGO_SETTINGS_MODULE": "app.settings"}.
            PATH, HOME, MPLCONFIGDIR, UV_CACHE_DIR and UV_PYTHON_DOWNLOADS are set by the sandbox.
        path_prepend: Directories put before the default PATH, absolute or
            relative to your workspace root (e.g. ["tools/bin"]).
    """
    with _state_lock:
        state = _load_state()
        try:
            if env is not None:
                state["env"] = validate_env(env)
            if path_prepend is not None:
                state["path_prepend"] = validate_path_prepend(path_prepend)
        except ValueError as e:
            return f"Error: {e}"
        if env is not None or path_prepend is not None:
            _save_state(state)
    return _describe(state)


@mcp.tool()
def install(packages: list[str]) -> str:
    """Install Python packages into your workspace venv (persists across runs).

    Use this when a package isn't already baked into the sandbox. Names only —
    no flags, no URLs. The venv is created on first use with
    --system-site-packages so the baked manim/numpy/etc. stay visible.

    Args:
        packages: Distribution names, optionally pinned (e.g. ["rich", "networkx==3.3"]).
    """
    # Local validation is a fast, clear error for the agent — NOT the control.
    # The bridge re-validates and is the enforcing party.
    try:
        names = validate_packages(packages)
    except ValueError as e:
        return f"Error: {e}"
    # Names only. The bridge owns the whole command (venv bootstrap included),
    # so the networked endpoint cannot be handed anything to execute.
    try:
        return format_result(_post("install", {"packages": names}))
    except BridgeError as e:
        return f"Error: {e}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
