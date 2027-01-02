"""Generic ACP-backed agent process (``AgentProcessProtocol`` over ``AcpClient``).

Any CLI that speaks the Agent Client Protocol over stdio can be plugged into Claub by
subclassing ``AcpAgentProcess`` and overriding a handful of small hooks (command argv,
per-session ``_meta``, model/effort selection, permission policy, error classification,
and post-turn quota observation).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from . import browser
from .acp_client import AcpClient, AcpClosed, AcpError, AcpUpdate
from .agent_process import (
    INACTIVITY_TIMEOUT,
    TURN_TIMEOUT,
    AuthenticationError,
    BackgroundTask,
    ContextOverflow,
    ResumeFailed,
    SessionBusy,
    TurnTimedOut,
    _apply_reply_sentinel,
    _capped,
    _emit,
    base_instructions,
    idle_threshold,
    is_context_overflow,
    tool_limits,
    tool_silence,
)
from .grants import process_env, tool_server
from .instructions import ChainTopic
from .remote import Remote, redact_secrets, remote_command, ssh_env
from .local_llm import progressing as local_progressing
from .local_llm import stall_cause
from .secret_requests import waiting as secret_waiting
from .turn_events import (
    Compaction, Narration, OnEvent, ReplyPart, TextDelta, Thinking, ToolDone, ToolUse, TurnResult, is_answer,
)

log = logging.getLogger(__name__)

# The mid-turn input extension ``codex-acp`` and OpenCode offer (``initialize`` ``_meta.steering.supported``): the
# prompt joins the running turn (``{"outcome": "injected"}``). ``promptRequired`` makes it answer
# ``{"outcome": "promptRequired"}`` instead of starting a turn of its own when none runs, so the runtime queues the
# message as usual. A backend without it gets False from ``steer``: plain ACP turns are sequential.
STEERING_METHOD = "_session/steering"
_STEER_TIMEOUT_S = 30.0


def acp_mcp_servers(
    granted_mcp: Mapping[str, Any] | None,
    harness_mcp: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Translate Claub's ``mcpServers`` dicts into ACP ``session/new`` ``mcpServers`` entries.

    Supports both ``stdio`` (``command``, ``args``, ``env`` as ``[{name, value}]``) and
    Streamable HTTP (``type: "http"``, ``url``, ``headers`` as ``[{name, value}]``).
    """
    combined: dict[str, dict[str, Any]] = {}
    for source in (granted_mcp, harness_mcp):
        servers = (source or {}).get("mcpServers")
        if isinstance(servers, Mapping):
            for name, spec in servers.items():
                if isinstance(name, str) and isinstance(spec, Mapping):
                    combined[name] = dict(spec)

    out: list[dict[str, Any]] = []
    for name, spec in combined.items():
        transport = str(spec.get("type") or ("http" if "url" in spec else "stdio"))
        if transport == "http":
            url = spec.get("url")
            if not isinstance(url, str) or not url:
                continue
            headers = [
                {"name": str(k), "value": str(v)}
                for k, v in (spec.get("headers") or {}).items()
            ]
            entry: dict[str, Any] = {"type": "http", "name": name, "url": url}
            if headers:
                entry["headers"] = headers
            out.append(entry)
        else:
            command = spec.get("command")
            if not isinstance(command, str) or not command:
                continue
            env = [
                {"name": str(k), "value": str(v)}
                for k, v in (spec.get("env") or {}).items()
            ]
            entry = {
                "name": name,
                "command": command,
                "args": [str(a) for a in (spec.get("args") or ())],
            }
            if env:
                entry["env"] = env
            out.append(entry)
    return out


def normalize_acp_tool_call(update: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Map an ACP ``tool_call`` update to ``(tool_name, tool_input)`` for ``TurnEvent`` display.

    ACP MCP proxy calls (e.g. ``call_mcp_tool`` with ``ServerName``/``ToolName``/``Arguments``)
    are normalized to ``mcp__<server>__<tool>`` so Claub's activity formatters render them
    uniformly across backends.
    """
    name = str(update.get("name") or update.get("title") or "tool")
    raw_args = update.get("args") if isinstance(update.get("args"), Mapping) else update.get("rawInput")
    args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    if not update.get("name") and update.get("kind") == "execute" and "command" in args:
        name = "Bash"
    if name == "call_mcp_tool":
        server = args.get("ServerName")
        tool = args.get("ToolName")
        inner = args.get("Arguments")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            return f"mcp__{tool_server(server)}__{tool}", dict(inner) if isinstance(inner, Mapping) else {}
    return name, args


def _has_input(update: Mapping[str, Any]) -> bool:
    """Whether a tool call update carries the call's arguments (a working directory alone is not one)."""
    raw = update.get("args") if isinstance(update.get("args"), Mapping) else update.get("rawInput")
    return isinstance(raw, Mapping) and any(k not in ("cwd", "workdir") for k in raw)


class _AcpTurn:
    """Accumulates one ACP turn's ``session/update`` notifications into ``TurnEvent``s and a ``TurnResult``."""

    def __init__(self, process: AcpAgentProcess, on_event: OnEvent | None = None, steerable: bool = False) -> None:
        self.process = process
        self.on_event = on_event
        # Whether a message may be added to this turn while it runs (a chat or voice-request turn).
        self.steerable = steerable
        self.narrations: list[str] = []
        self.answers: list[str] = []  # pieces of the reply written before a tool call (``is_answer``)
        self.compaction_status: str | None = None
        self.compaction_error: str | None = None
        self.context_pct: float | None = None
        self.pieces: list[str] = []
        self._current_chunks: list[str] = []
        self._seen_tools: set[str] = set()
        self.running_tools: set[str] = set()
        # Calls announced before their arguments (OpenCode sends ``pending`` with an empty input and the input in
        # the ``in_progress`` update): shown when the input comes, or when the call ends.
        self._unshown: dict[str, Mapping[str, Any]] = {}
        # Prompt-based steering state (``_steers_with_prompt``): tracks the latest in-flight ``session/prompt``.
        self.prompt_dispatched: asyncio.Event = asyncio.Event()
        self.prompt_replaced: asyncio.Event = asyncio.Event()
        self.steer_lock: asyncio.Lock = asyncio.Lock()
        self.prompt_task: asyncio.Task[dict[str, Any]] | None = None
        self.superseded_tasks: list[asyncio.Task[dict[str, Any]]] = []
        self.ending: bool = False

    def _flush_as_narration(self) -> None:
        raw = "".join(self._current_chunks).strip()
        self._current_chunks.clear()
        if not raw:
            return
        self.pieces.append(raw)
        narration = _apply_reply_sentinel(raw)
        if is_answer(narration):
            self.answers.append(narration)
            _emit(self.on_event, ReplyPart(narration))
        elif narration:
            self.narrations.append(narration)
            _emit(self.on_event, Narration(narration))

    def feed(self, msg: AcpUpdate) -> None:
        upd = msg.update
        kind = msg.kind
        if kind == "agent_thought_chunk":
            _emit(self.on_event, Thinking())
            return
        if kind == "agent_message_chunk":
            content = upd.get("content")
            if isinstance(content, Mapping) and content.get("type") == "text":
                text = content.get("text")
                if isinstance(text, str) and text:
                    self._current_chunks.append(text)
                    _emit(self.on_event, TextDelta(text))
        elif kind in ("tool_call", "tool_call_update"):
            call_id = str(upd.get("toolCallId") or "")
            status = str(upd.get("status") or "")
            if call_id and call_id not in self._seen_tools:
                self._seen_tools.add(call_id)
                self._flush_as_narration()
                if status not in ("completed", "failed"):
                    self.running_tools.add(call_id)
                if status == "pending" and not _has_input(upd):
                    self._unshown[call_id] = upd
                else:
                    self._show_tool(upd)
                    if status in ("completed", "failed"):
                        _emit(self.on_event, ToolDone(call_id))
            elif call_id:
                first = self._unshown.get(call_id)
                if first is not None and (_has_input(upd) or status in ("completed", "failed")):
                    del self._unshown[call_id]
                    self._show_tool({**first, **{k: v for k, v in upd.items() if v is not None}})
                if status in ("completed", "failed") and call_id in self.running_tools:
                    self.running_tools.discard(call_id)
                    _emit(self.on_event, ToolDone(call_id))
        elif kind == "compaction_update":
            status = upd.get("status")
            if status != self.compaction_status and isinstance(status, str):
                _emit(self.on_event, Compaction(status))
            self.compaction_status = status if isinstance(status, str) else None
            err = upd.get("error")
            self.compaction_error = err.strip() if isinstance(err, str) and err.strip() else None
            if self.compaction_status == "completed":
                # Discard any usage_update emitted before compaction completed; only a later one is the new size.
                self.context_pct = None
        elif kind == "usage_update":
            used = upd.get("used")
            size = upd.get("size")
            if (isinstance(used, (int, float)) and not isinstance(used, bool)
                    and isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0):
                self.context_pct = 100.0 * float(used) / float(size)
                self.process._context_pct = self.context_pct

    def _show_tool(self, upd: Mapping[str, Any]) -> None:
        tool_name, tool_input = normalize_acp_tool_call(upd)
        _emit(self.on_event, ToolUse(tool_name, tool_input, id=str(upd.get("toolCallId") or ""),
                                     title=upd.get("description") or upd.get("title")))

    def finish(self, *, limited: bool = False, limit_resets: float | None = None) -> TurnResult:
        for upd in list(self._unshown.values()):  # calls whose arguments never came: shown as they were
            self._show_tool(upd)
        self._unshown.clear()
        tail = "".join(self._current_chunks).strip()
        self._current_chunks.clear()
        all_pieces = [*self.pieces, *([tail] if tail else [])]
        full_text = _apply_reply_sentinel("\n\n".join(all_pieces)) if all_pieces else ""
        reply = "\n\n".join(piece for piece in (*self.answers, _apply_reply_sentinel(tail)) if piece)
        return TurnResult(
            full_text,
            reply,
            tuple(self.narrations),
            limited=limited,
            limit_resets=limit_resets,
        )


class AcpAgentProcess:
    """Base class for persistent ACP-speaking agent processes."""

    backend: str = "acp"
    supports_compaction: bool = False
    supports_idle_compaction: bool = False

    def __init__(
        self,
        workspace: Path,
        mcp_configs: list[Path] | None = None,
        agent_name: str | None = None,
        allowed_tools_additional: list[str] | None = None,
        disallowed_tools: list[str] | None = None,
        model: str | None = None,
        disallowed_skills: list[str] | None = None,
        effort: str | None = None,
        compact_pct: int | None = None,
        debug: bool = False,
        on_start_hooks: list[str] | None = None,
        on_stop_hooks: list[str] | None = None,
        hook_timeout: float = 15.0,
        config_dir: Path | None = None,
        conversation_id: str | None = None,
        topic_id: str | None = None,
        harness_mcp: dict | None = None,
        granted_mcp: dict | None = None,
        mcp_servers_allowed: frozenset[str] | None = None,
        mcp_servers_narrowed: frozenset[str] = frozenset(),
        pass_env: list[str] | None = None,
        browser_profile: str | None = None,
        topic_chain: list | None = None,
        layout_env: dict[str, str] | None = None,
        keep_whole: bool = False,
        call_context: str = "",
        on_tools: Callable[[dict[str, list[str]], frozenset[str], dict[str, list[str]]], None] | None = None,
        read_roots: Iterable[Path] = (),
        cwd: Path | None = None,
        add_dirs: Sequence[Path] = (),
        hidden_roots: Sequence[Path] = (),
        permission_mode: str = "acceptEdits",
        host_config: bool = True,
        remote: Remote | None = None,
        on_rate_limit: Callable[[dict], None] | None = None,
        include_subagents: bool = True,
        subagent_tools: Sequence[str] | None = None,
    ) -> None:
        self.workspace = workspace
        self.on_rate_limit = on_rate_limit
        self.include_subagents = include_subagents
        self.subagent_tools = tuple(subagent_tools) if subagent_tools is not None else None
        self.host_config = host_config
        self.remote = remote
        self.cwd = cwd or workspace
        self.add_dirs = list(add_dirs)
        self.permission_mode = permission_mode
        self.read_roots = list(read_roots)
        # The private machines' folders (``machines.is_private``), inside the machines' folder but never read.
        self.hidden_roots = list(hidden_roots)
        self.mcp_configs = mcp_configs or []
        self.agent_name = agent_name
        self.allowed_tools_additional = allowed_tools_additional or []
        self.disallowed_tools = disallowed_tools or []
        self.model = model
        self.disallowed_skills = disallowed_skills or []
        self.effort = effort
        self.compact_pct = compact_pct
        self.debug = debug
        self.on_start_hooks = on_start_hooks or []
        self.on_stop_hooks = on_stop_hooks or []
        self.hook_timeout = hook_timeout
        self.config_dir = config_dir
        self.conversation_id = conversation_id
        self.topic_id = topic_id
        self.harness_mcp = harness_mcp
        self.granted_mcp = granted_mcp
        self.mcp_servers_allowed = mcp_servers_allowed
        self.mcp_servers_narrowed = mcp_servers_narrowed
        self.pass_env = list(pass_env or [])
        self.browser_profile = browser_profile
        self.topic_chain = topic_chain
        self.layout_env = dict(layout_env or {})
        self.keep_whole = keep_whole
        self.call_context = call_context
        self.on_tools = on_tools

        self._started_at: float | None = None
        self._client: AcpClient | None = None
        self._private_files: dict[str, Path] = {}
        self._discarded = False
        self._session_id: str | None = None
        self._pending_resume: str | None = None
        self._instructions: str = ""
        self._skill_roots: list[Path] = []
        self._context_pct: float | None = None
        self._turn_model: str | None = None
        self._lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._first_message = False
        self._active_turn: _AcpTurn | None = None
        # The backend's ``initialize`` result (its capabilities), once started.
        self._initialized: dict[str, Any] = {}
        self.tool_silence = tool_silence({})
        self.reap_threshold = idle_threshold()
        self.on_unprompted: Callable[[TurnResult], Awaitable[None]] | None = None
        self.on_turn_begun: Callable[[], None] | None = None
        self.on_background: Callable[[list[BackgroundTask]], None] | None = None
        # A steer an ACP backend accepts is in its turn already (``steer``), so none ever wait in the process.
        self.on_steers: Callable[[], None] | None = None
        # Told the title a backend gives the session (``session_info_update``), each time it does.
        self.on_title: Callable[[str], None] | None = None

    # --- Subclass hooks ---

    def _acp_argv(self, extra_dirs: Sequence[Path]) -> list[str]:
        raise NotImplementedError

    def _session_meta(self, instructions: str) -> dict[str, Any] | None:
        return None

    def _session_params(self, instructions: str) -> dict[str, Any]:
        """Top-level ``session/new`` and ``session/load`` parameters besides ``cwd``, ``mcpServers`` and ``_meta``
        (Codex takes its system prompt and extra directories this way)."""
        return {}

    async def _apply_model_and_effort(
        self, client: AcpClient, session_id: str, session_resp: dict[str, Any],
    ) -> None:
        """Configure model and effort on the ACP session after ``session/new`` or ``session/load``."""

    def _decide_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        """Default ACP permission handler: cancel (fail closed). Subclasses override with policy."""
        return {"outcome": "cancelled"}

    def _extra_env(self) -> dict[str, str]:
        """Backend-specific environment variables added to local/remote child processes."""
        return {}

    def _prepare_private_assets(self, skill_roots: list[Path]) -> None:
        """Write any backend-specific private files (e.g. per-process policy JSON) before spawn."""

    def _is_auth_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return any(tok in text for tok in ("unauthenticated", "authentication", "not logged in", "unauthorized", "login required"))

    def _is_resume_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return any(tok in text for tok in ("not found", "no conversation", "unknown session", "does not exist"))

    def _is_quota_error(self, exc: Exception) -> bool:
        text = str(exc).lower()
        return any(tok in text for tok in ("resource_exhausted", "quota", "rate limit", "rate_limit", "429", "limit exceeded"))

    async def _quota_reset_after_limit(self) -> float | None:
        return None

    def _after_turn_success(self, resp: dict[str, Any], result: TurnResult) -> None:
        """Hook called after a turn completes normally (e.g., schedule async usage refresh)."""

    # --- Shared helpers ---

    def _chain(self) -> list[ChainTopic]:
        return list(self.topic_chain or [ChainTopic(self.agent_name or self.workspace.name)])

    def _turn_header(self) -> str:
        chain = self._chain()
        folder = chain[-1].dir(self.workspace)
        header = f"[topic: {' > '.join(t.title for t in chain)} | folder: {folder}]"
        changed = self._changed_notes(chain)
        if changed:
            header += f" [notes changed since this session began: {', '.join(changed)}]"
        return header

    def _changed_notes(self, chain: list[ChainTopic], limit: int = 10) -> list[str]:
        if self._started_at is None:
            return []
        changed: list[str] = []
        for topic in chain:
            root = topic.dir(self.workspace)
            try:
                paths = sorted((root / "memory").rglob("*.md"))
            except OSError:
                continue
            for path in paths:
                try:
                    if path.is_file() and path.stat().st_mtime > self._started_at:
                        changed.append(str(path))
                except OSError:
                    continue
        if len(changed) > limit:
            changed = changed[:limit] + [f"and {len(changed) - limit} more"]
        return changed

    def _write_private(self, kind: str, suffix: str, text: str) -> Path:
        path = self._private_files.get(kind)
        if path is None:
            fd, name = tempfile.mkstemp(
                prefix=f"{kind}-{self.agent_name or 'agent'}-", suffix=suffix, dir=self.config_dir,
            )
            os.close(fd)
            os.chmod(name, 0o600)
            path = self._private_files[kind] = Path(name)
        path.write_text(text)
        return path

    def _delegation_enabled(self) -> bool:
        if self.host_config or self.config_dir is None:
            return True
        settings_path = self.config_dir / "settings.json"
        if not settings_path.is_file():
            return False
        permissions = json.loads(settings_path.read_text()).get("permissions") or {}
        return "Agent" in permissions.get("allow", [])

    def _build_instructions(self) -> tuple[str, list[Path]]:
        from .instructions import load_instructions  # noqa: PLC0415

        limits = None if self.host_config else tool_limits(self._delegation_enabled())
        label = f"{self.agent_name or 'agent'} ({self.conversation_id or '-'})"
        instructions, skill_roots = load_instructions(
            self.workspace, self._chain(), self.config_dir, self.disallowed_skills,
            base_instructions=base_instructions(
                self.workspace, self.cwd, tools=limits, keep_whole=self.keep_whole,
                machine=self._chain()[-1].machine, hidden=self.hidden_roots,
                secrets="CLAUB_SECRET_URL" in self.layout_env,
            ),
            keep_whole=self.keep_whole, label=label, include_subagents=self.include_subagents,
        )
        if self.call_context:
            instructions += "\n\n" + self.call_context
        return instructions, skill_roots

    def _claub_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.agent_name:
            env["CLAUB_AGENT_NAME"] = self.agent_name
        env.update(browser.env(self.agent_name, self.browser_profile))
        if self.conversation_id:
            env["CLAUB_CONVERSATION_ID"] = self.conversation_id
        if self.topic_id:
            env["CLAUB_TOPIC_ID"] = self.topic_id
        env.update(self.layout_env)
        env.update(self._extra_env())
        return env

    def _env(self) -> dict[str, str]:
        env = process_env(os.environ, self.pass_env)
        env.update(self._claub_env())
        if not self.host_config:
            env["GIT_EDITOR"] = "true"
        return env

    def _extra_dirs(self) -> list[Path]:
        seen: set[Path] = set()
        dirs: list[Path] = []
        candidates: list[Path] = [*self.add_dirs, *self._skill_roots]
        for root in self.read_roots:
            if root.is_dir():
                candidates.append(root)
        machines = self.workspace.parent / "machines"
        if not self.host_config and machines.is_dir():
            candidates.append(machines)
        for d in candidates:
            if d not in seen:
                seen.add(d)
                dirs.append(d)
        return dirs

    def _spawn(self) -> tuple[list[str], Path, dict[str, str]]:
        argv = self._acp_argv(self._extra_dirs())
        if self.remote is None:
            return argv, self.cwd, self._env()
        return remote_command(self.remote, self.cwd, self._claub_env(), argv), self.workspace, ssh_env(os.environ)

    async def _run_hooks(self, hooks: list[str], phase: str) -> None:
        for hook in hooks:
            log.info("Running %s hook for %s: %s", phase, self.agent_name, hook)
            try:
                hp = await asyncio.create_subprocess_shell(
                    hook,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self._env(),
                )
                try:
                    _, stderr = await asyncio.wait_for(hp.communicate(), timeout=self.hook_timeout)
                except asyncio.TimeoutError:
                    hp.kill()
                    await hp.wait()
                    log.warning("%s hook timed out after %.1fs (agent=%s): %s",
                                phase, self.hook_timeout, self.agent_name, hook)
                    continue
                if hp.returncode != 0:
                    log.warning("%s hook failed (rc=%d, agent=%s): %s\nstderr: %s",
                                phase, hp.returncode, self.agent_name, hook,
                                stderr.decode(errors="replace").strip())
            except Exception:
                log.exception("%s hook raised (agent=%s): %s", phase, self.agent_name, hook)

    # --- Properties ---

    @property
    def background(self) -> list[BackgroundTask]:
        return []

    async def task_view(self, task_id: str) -> dict | None:
        return None

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def own_turn_waiting(self) -> bool:
        return False

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def context_pct(self) -> float | None:
        return self._context_pct

    @property
    def turn_model(self) -> str | None:
        return self._turn_model

    @property
    def is_alive(self) -> bool:
        return self._client is not None and self._client.is_alive

    @property
    def holds_remote_port(self) -> bool:
        return (self.remote is not None and not self._discarded
                and (self._client is None or self._client.is_alive))

    async def wait_until_idle(self) -> None:
        async with self._lock:
            pass

    async def read_own_turn(self, on_event: OnEvent | None = None) -> TurnResult | None:
        return None

    # --- Lifecycle ---

    def _on_update(self, msg: AcpUpdate) -> None:
        update = msg.params.get("update") if msg.method == "session/update" else None
        if (isinstance(update, dict) and update.get("sessionUpdate") == "session_info_update"
                and isinstance(update.get("title"), str) and update["title"].strip() and self.on_title is not None):
            try:
                self.on_title(update["title"].strip())
            except Exception:
                log.exception("Could not take the title %s gave %s", self.backend, self.agent_name)
        turn = self._active_turn
        if turn is not None and msg.params.get("sessionId", self._session_id) == self._session_id:
            turn.feed(msg)

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        async with self._lifecycle_lock:
            self._ready.clear()
            self._context_pct = None
            self._session_id = None
            self._pending_resume = None if self.debug else session_id
            if run_hooks:
                await self._run_hooks(self.on_start_hooks, phase="on_start")
            self._instructions, self._skill_roots = self._build_instructions()
            self._prepare_private_assets(self._skill_roots)
            cmd, cwd, env = self._spawn()
            self.tool_silence = tool_silence(env if self.remote is None else {})
            log.info("Starting %s agent %s: %s", self.backend, self.agent_name or "unnamed",
                     redact_secrets(" ".join(cmd)))
            client = AcpClient(
                cmd,
                cwd=cwd,
                env=env,
                label=f"{self.backend}:{self.agent_name or 'unnamed'}",
                on_update=self._on_update,
                on_permission=self._decide_permission,
            )
            await client.start()
            self._client = client
            try:
                self._initialized = await client.initialize(timeout=30.0, compaction=self.supports_compaction)
            except BaseException:
                await client.stop()
                self._client = None
                raise
            self._started_at = time.time()
            self._first_message = True
            self._ready.set()

    async def _ended_error(self, what: str) -> RuntimeError:
        if self.remote is None or self._client is None:
            tail = " | ".join(line for line in (self._client.stderr_tail[-5:] if self._client else []) if line)
            return RuntimeError(f"{what}{': ' + tail if tail else ''}")
        code = await self._client.wait_exit(timeout=2.0)
        tail = " | ".join(line for line in self._client.stderr_tail[-5:] if line)
        return RuntimeError(f"{what} (ssh to {self.remote.host} exited {code}{': ' + tail if tail else ''})")

    async def prepare(self) -> None:
        """Open the session now for a prepared agent (``AgentRuntime.prepare``): ``session/new`` connects its MCP
        servers and calls no model. A failure here is the prepare's; the first turn opens it again."""
        async with self._lock:
            await self._ensure_session()

    async def _ensure_session(self) -> str:
        """Open or resume the ACP session on the first turn so ``ResumeFailed`` / auth errors surface cleanly."""
        if self._session_id is not None:
            return self._session_id
        assert self._client is not None
        servers = acp_mcp_servers(self.granted_mcp, self.harness_mcp)
        meta = self._session_meta(self._instructions)
        extra = self._session_params(self._instructions)
        resuming = self._pending_resume
        try:
            if resuming:
                resp = await self._client.session_load(
                    session_id=resuming, cwd=str(self.cwd), mcp_servers=servers, meta=meta, extra=extra, timeout=60.0,
                )
            else:
                resp = await self._client.session_new(
                    cwd=str(self.cwd), mcp_servers=servers, meta=meta, extra=extra, timeout=60.0,
                )
        except AcpError as exc:
            if self._is_auth_error(exc):
                raise AuthenticationError(
                    f"{self.backend} authentication failed: {exc.error_message}", backend=self.backend,
                ) from exc
            if resuming and isinstance(exc.data, dict) and exc.data.get("reason") == "thread_active_writer":
                raise SessionBusy(exc.error_message) from exc
            if resuming and self._is_resume_error(exc):
                raise ResumeFailed(f"{self.backend} could not resume session {resuming}: {exc.error_message}") from exc
            raise RuntimeError(f"{self.backend} session start failed: {exc.error_message}") from exc
        except AcpClosed as exc:
            raise await self._ended_error(f"{self.backend} process ended during session start") from exc

        sid = str(resp.get("sessionId") or resuming or "")
        if not sid:
            raise RuntimeError(f"{self.backend} returned no sessionId")
        # A model the backend refuses fails this turn and leaves the session unset, so the next turn asks again.
        await self._apply_model_and_effort(self._client, sid, resp)
        self._session_id = sid
        self._pending_resume = None
        return sid

    def _build_prompt_blocks(self, content: str, images: list[Path] | None = None) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [{"type": "text", "text": content}]
        if not images:
            return blocks
        from .workspace_files import read_workspace_image  # noqa: PLC0415

        total = 0
        for image in images[:8]:
            try:
                mime, data = read_workspace_image(self.workspace, str(image), read_roots=self.read_roots)
                total += len(data)
                if total > 32 * 1024 * 1024:
                    raise ValueError("Image attachment batch limit exceeded")
                blocks.append({
                    "type": "image",
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode(),
                })
            except (ValueError, OSError) as exc:
                blocks[0]["text"] += f"\n[Image not loaded: {image}: {exc}]"
        return blocks

    async def _run_prompt_with_watchdog(
        self,
        session_id: str,
        prompt_blocks: list[dict[str, Any]],
        turn: _AcpTurn,
        inactivity_timeout: float,
    ) -> dict[str, Any]:
        assert self._client is not None
        # Idle time before this turn started does not count as silence during it.
        turn_started = time.monotonic()
        turn.prompt_task = asyncio.create_task(
            self._client.session_prompt(session_id, prompt_blocks, on_sent=turn.prompt_dispatched)
        )
        try:
            while True:
                current = turn.prompt_task
                assert current is not None
                turn.prompt_replaced.clear()
                if current.done():
                    if turn.prompt_task is not current:
                        continue
                    turn.ending = True
                    return current.result()
                replace_wait = asyncio.create_task(turn.prompt_replaced.wait())
                try:
                    done, _ = await asyncio.wait(
                        {current, replace_wait}, timeout=1.0, return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not replace_wait.done():
                        replace_wait.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await replace_wait
                if turn.prompt_task is not current:
                    continue  # a steer replaced the active prompt; wait on the new one
                if current in done:
                    turn.ending = True
                    return current.result()
                running = bool(turn.running_tools)
                limit = max(inactivity_timeout, self.tool_silence) if running else inactivity_timeout
                silent_for = time.monotonic() - max(self._client.last_activity, turn_started)
                if silent_for >= limit:
                    if running and secret_waiting(self.conversation_id):
                        continue
                    if local_progressing(self.conversation_id, limit):
                        continue  # a local model still working (waking, loading, reading, generating)
                    waiting = f" with {len(turn.running_tools)} tool call(s) unanswered" if running else ""
                    raise TurnTimedOut(
                        f"Agent {self.agent_name} stream silent for {limit:.0f}s{waiting} — "
                        f"{stall_cause(self.conversation_id)}"
                    )
        finally:
            turn.ending = True
            tasks = [*turn.superseded_tasks, *([turn.prompt_task] if turn.prompt_task is not None else [])]
            for task in tasks:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def send_message(
        self,
        content: str,
        inactivity_timeout: float = INACTIVITY_TIMEOUT,
        raw: bool = False,
        images: list[Path] | None = None,
        steerable: bool = False,
        on_event: OnEvent | None = None,
    ) -> TurnResult:
        try:
            async with asyncio.timeout(30):
                await self._ready.wait()
        except TimeoutError:
            raise RuntimeError(f"Agent {self.agent_name} not ready within 30s") from None
        if self._client is None:
            raise RuntimeError(f"Agent {self.agent_name} process not started")
        async with self._lock:
            if not self.is_alive:
                raise await self._ended_error(f"Agent {self.agent_name} process exited while this message was queued")
            session_id = await self._ensure_session()
            if not raw:
                prefix = self._turn_header()
                if self._first_message:
                    now = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
                    prefix = f"[current time: {now}] {prefix}"
                    self._first_message = False
                content = f"{prefix} {content}"
            prompt_blocks = self._build_prompt_blocks(content, images=images)
            turn = _AcpTurn(self, on_event=on_event, steerable=steerable)
            self._active_turn = turn
            started = asyncio.get_running_loop().time()
            timeout = None if self.remote is not None else TURN_TIMEOUT
            log.info("send_message start (backend=%s, agent=%s, prompt_len=%d)",
                     self.backend, self.agent_name, len(content))
            try:
                resp = await _capped(
                    self._run_prompt_with_watchdog(session_id, prompt_blocks, turn, inactivity_timeout),
                    timeout,
                    lambda: secret_waiting(self.conversation_id),
                )
            except asyncio.TimeoutError:
                elapsed = asyncio.get_running_loop().time() - started
                log.warning("send_message overall timeout (backend=%s, agent=%s, elapsed=%.1fs, cap=%.0fs)",
                            self.backend, self.agent_name, elapsed, timeout)
                raise TurnTimedOut(f"Agent {self.agent_name} did not finish its turn within {timeout}s") from None
            except AcpError as exc:
                if self._is_auth_error(exc):
                    raise AuthenticationError(
                        f"{self.backend} authentication failed: {exc.error_message}", backend=self.backend,
                    ) from exc
                if self._is_quota_error(exc):
                    resets = await self._quota_reset_after_limit()
                    partial = turn.finish(limited=True, limit_resets=resets)
                    msg = partial.text or exc.error_message
                    return TurnResult(msg, partial.reply or exc.error_message, partial.narration,
                                      limited=True, limit_resets=resets)
                if not turn._seen_tools and is_context_overflow(exc.error_message):
                    raise ContextOverflow(f"{self.backend} context overflow: {exc.error_message}") from exc
                raise RuntimeError(f"{self.backend} error: {exc.error_message}") from exc
            except AcpClosed as exc:
                raise await self._ended_error(f"{self.backend} process ended unexpectedly") from exc
            finally:
                self._active_turn = None

            result = turn.finish()
            self._after_turn_success(resp, result)
            if raw and content == "/compact" and self.supports_compaction:
                # History replay happens before this turn. Only accept a fresh terminal event.
                if resp.get("stopReason") != "end_turn" or turn.compaction_status != "completed":
                    return TurnResult(turn.compaction_error or result.text or "Compaction was not confirmed.")
                self._context_pct = turn.context_pct
                return TurnResult("")
            elapsed = asyncio.get_running_loop().time() - started
            log.info("send_message done (backend=%s, agent=%s, elapsed=%.1fs, result_len=%d)",
                     self.backend, self.agent_name, elapsed, len(result.text))
            return result

    async def set_effort(self, effort: str) -> bool:
        """False: a new effort restarts it at the next turn."""
        return False

    async def interrupt(self) -> bool:
        """Send ACP ``session/cancel`` to abort the in-flight turn while keeping the process alive."""
        if not self._lock.locked() or not self.is_alive or self._client is None or self._session_id is None:
            return False
        try:
            await self._client.session_cancel(self._session_id)
        except (BrokenPipeError, ConnectionResetError, OSError, AcpClosed):
            return False
        log.info("Interrupt requested (backend=%s, agent=%s)", self.backend, self.agent_name)
        return True

    @property
    def steers_waiting(self) -> int:
        return 0

    @property
    def _steering_supported(self) -> bool:
        meta = self._initialized.get("_meta")
        steering = meta.get("steering") if isinstance(meta, dict) else None
        return isinstance(steering, dict) and steering.get("supported") is True

    @property
    def _steers_with_prompt(self) -> bool:
        """Whether this backend steers a running turn by accepting another ``session/prompt`` mid-turn."""
        return False

    async def _steer_with_prompt(
        self,
        turn: _AcpTurn,
        client: AcpClient,
        session_id: str,
        content: str,
        on_taken: Callable[[bool], None] | None,
    ) -> bool:
        """Steer by sending a new ``session/prompt`` while one is open (e.g. ``agy acp >= 1.5.0``).

        The agent answers the superseded prompt with ``end_turn`` and carries the turn on under the new one,
        leaving running tools and subagents intact. Waits for the prior prompt to be written to stdin first so
        a steer can never overtake it.
        """
        async with turn.steer_lock:
            if turn.ending or self._active_turn is not turn or not client.is_alive:
                return False
            if not turn.prompt_dispatched.is_set():
                try:
                    await asyncio.wait_for(turn.prompt_dispatched.wait(), timeout=5.0)
                except (TimeoutError, asyncio.TimeoutError):
                    return False
            if turn.ending or self._active_turn is not turn or not client.is_alive:
                return False
            turn._flush_as_narration()
            dispatched = asyncio.Event()
            new_task = asyncio.create_task(
                client.session_prompt(session_id, [{"type": "text", "text": content}], on_sent=dispatched)
            )
            previous = turn.prompt_task
            if previous is not None:
                # Consume any superseded prompt result/error so asyncio never warns on an unretrieved exception.
                previous.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                turn.superseded_tasks.append(previous)
            turn.prompt_task = new_task
            turn.prompt_dispatched = dispatched
            turn.prompt_replaced.set()
            wait_sent = asyncio.create_task(dispatched.wait())
            try:
                await asyncio.wait({wait_sent, new_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not wait_sent.done():
                    wait_sent.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await wait_sent
            if not dispatched.is_set():
                return False
            log.info("Steered message into running turn via session/prompt (backend=%s, agent=%s, len=%d)",
                     self.backend, self.agent_name, len(content))
            if on_taken is not None:
                on_taken(True)
            return True

    async def steer(self, content: str, on_taken: Callable[[bool], None] | None = None) -> bool:
        """Add a message to the running chat turn through ``_session/steering`` or mid-turn ``session/prompt``.

        The backend takes it in at its next step (after the running tool call), in the same turn, so the turn's reply
        answers both. Returns False when no steerable turn runs, the backend does not offer steering, or the turn
        ended before the backend took the message (``promptRequired``); the runtime then queues it as a turn.
        """
        turn = self._active_turn
        client = self._client
        session_id = self._session_id
        if turn is None or not turn.steerable or client is None or not client.is_alive or not session_id:
            return False
        if self._steers_with_prompt:
            return await self._steer_with_prompt(turn, client, session_id, content, on_taken)
        if not self._steering_supported:
            return False
        params = {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": content}],
            "_meta": {"steering": {"idleBehavior": "promptRequired"}},
        }
        try:
            resp = await client.call(STEERING_METHOD, params, timeout=_STEER_TIMEOUT_S)
        except (AcpError, AcpClosed, TimeoutError, OSError) as exc:
            log.warning("%s steering failed for %s; queueing the message: %r", self.backend, self.agent_name, exc)
            return False
        if resp.get("outcome") != "injected":
            log.info("%s took no steer for %s (%s); queueing the message", self.backend, self.agent_name, resp)
            return False
        log.info("Steered message into running turn (backend=%s, agent=%s, len=%d)",
                 self.backend, self.agent_name, len(content))
        if on_taken is not None:  # ACP confirms acceptance only
            on_taken(True)
        return True

    def discard_private_files(self) -> None:
        for path in self._private_files.values():
            path.unlink(missing_ok=True)
        self._private_files.clear()
        self._discarded = True

    async def stop(self, run_hooks: bool = True) -> None:
        async with self._lifecycle_lock:
            if self._client is not None:
                await self._client.stop()
                self._client = None
            self._ready.clear()
            self.discard_private_files()
            if run_hooks:
                await self._run_hooks(self.on_stop_hooks, phase="on_stop")
