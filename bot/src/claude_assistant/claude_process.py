from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import os
import random
import re
import shlex
import sys
import tempfile
import time
from collections import deque
from collections.abc import Awaitable, Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import yaml

from .agent_process import (
    BASH_TIMEOUT_S,
    CLI_MCP_TOOL_TIMEOUT_MS,
    GENERATED_MARKER,
    INACTIVITY_TIMEOUT,
    MCP_TOOL_TIMEOUT_MS,
    REPLY_SENTINEL,
    SECRET_INSTRUCTIONS,
    SUMMARY_INSTRUCTIONS,
    TOOL_SILENCE_MARGIN_S,
    TURN_TIMEOUT,
    AuthenticationError,
    BackgroundTask,
    ConfigurationError,
    ContextOverflow,
    OwnTurnFailed,
    ResumeFailed,
    TurnTimedOut,
    _apply_reply_sentinel,
    _capped,
    _emit,
    base_instructions,
    generated_config,
    idle_threshold,
    is_context_overflow,
    tool_limits,
    tool_silence,
)
from . import browser
from .embedded_mcp import HARNESS_SERVERS
from .grants import process_env, tool_server
from .instructions import ChainTopic
from .providers.claude import NAME
from .remote import (
    Remote,
    redact_secrets,
    remote_command,
    ssh_env,
)
from .local_llm import progressing as local_progressing
from .local_llm import stall_cause
from .steps import KEEP, Steps
from .task_output import TaskOutput
from .secret_requests import waiting as secret_waiting
from .turn_events import Narration, OnEvent, ReplyPart, TextDelta, ToolDone, ToolUse, TurnEvent, TurnResult
from .usage_limit import LimitWatch

log = logging.getLogger(__name__)


# What the CLI (2.1.283, 2.1.326, 2.1.347, 2.1.354) says for ``--resume <missing id>``: an ``is_error`` result whose ``errors``
# hold this, and the same on stderr, about 340 ms after spawn and without reading stdin; then it exits 1.
NO_SESSION = "No conversation found"
# How long a steered message waits before asking Claude to move blocking foreground tasks to the background
# (gives short commands time to finish on their own and gives the CLI time to register a foreground task).
STEER_BACKGROUND_GRACE_S = 3.0


def _check_auth_error(text: str) -> None:
    """Raise AuthenticationError if the text looks like an auth failure."""
    if "authentication_error" in text or "Invalid authentication credentials" in text:
        raise AuthenticationError(f"Claude authentication failed: {text[:200]}")


# With ``tools.delegation``: start a subagent, message it (only its own: ``own_subagents_hook``) and stop it.
_DELEGATION_TOOLS = ('Agent', 'SendMessage', 'TaskStop')
_FILE_TOOLS = {'Read', 'Glob', 'Grep', 'Write', 'Edit'}
_GLOB_CHARS = '*?[]{}()\\\n\r'
# Workspace-relative (gitignore-style) patterns the file tools never write:
# the workspace's own .git and every nested repository's.
_GIT_DENY_PATTERNS = ('.git', '.git/**', '**/.git', '**/.git/**')


def _written(collected: list[str], result_text: str, narrated: set[str]) -> str:
    """What a turn wrote: its *collected* text blocks reconciled with the CLI's ``result`` text.

    The ``result`` holds only the last text, which the blocks may already
    have; *narrated* is the text left out of *collected* as narration, so a
    ``result`` repeating it adds nothing.
    """
    if not collected:
        final = "" if result_text.strip() in narrated else result_text
    elif result_text and result_text.strip() == collected[-1]:
        final = "\n\n".join(collected) if len(collected) > 1 else result_text
    elif not result_text.strip():
        final = "\n\n".join(collected)
    elif collected[0] in result_text:
        final = result_text
    else:
        final = "\n\n".join(collected + [result_text])
    return _apply_reply_sentinel(final)


# Events that only a turn writes: the CLI writes one of these outside a turn Claub started only when it runs a turn
# of its own (a message from another Claude Code session, ``SendMessage``). Between turns it writes only lifecycle
# and status lines (``command_lifecycle``, ``system/status``, hooks), and the messages of a background subagent, which
# carry its ``parent_tool_use_id`` (``_from_subagent``) and are no turn: no ``result`` ends them.
_TURN_EVENTS = ("assistant", "stream_event", "user")


def _starts_turn(line: bytes) -> bool:
    """Whether stdout *line* belongs to a turn: a turn event, or the ``system/init`` the CLI opens each turn with."""
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(event, dict) or event.get("parent_tool_use_id"):
        return False
    return event.get("type") in _TURN_EVENTS or (event.get("type") == "system" and event.get("subtype") == "init")


def _from_subagent(line: bytes) -> bool:
    """Whether stdout *line* is a subagent's message, not the main chain's."""
    if b'"parent_tool_use_id"' not in line:
        return False
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(event, dict) and bool(event.get("parent_tool_use_id"))


# A task the CLI runs on after the turn that started it (a backgrounded Bash, a background subagent, a Monitor), from
# its ``system`` events: ``task_started`` (``is_backgrounded``; a foreground one may be backgrounded later by a
# ``task_updated`` patch), then a ``task_updated`` patch with a terminal ``status`` and a ``task_notification``. When
# one finishes, the CLI runs a turn of its own on its notification (``on_turn_begun``, ``read_own_turn``).
_TASK_SUBTYPES = ("task_started", "task_updated", "task_notification")
# The task types that are agents, whose own messages carry the ``parent_tool_use_id`` of the call that started them.
_AGENT_TASKS = ("local_agent", "remote_agent", "in_process_teammate")
_TASK_ENDED = ("completed", "failed", "killed", "stopped")


def _tool_calls(event: dict) -> tuple[list[str], list[str]]:
    """The tool use ids *event* starts (an ``assistant`` event's ``tool_use`` blocks) and ends (a ``user`` event's
    ``tool_result`` blocks), on the main chain or a subagent's."""
    content = (event.get("message") or {}).get("content") if event.get("type") in ("assistant", "user") else None
    if not isinstance(content, list):
        return [], []
    started, ended = [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        if event["type"] == "assistant" and block.get("type") == "tool_use" and isinstance(block.get("id"), str):
            started.append(block["id"])
        elif event["type"] == "user" and block.get("type") == "tool_result":
            ended.append(str(block.get("tool_use_id")))
    return started, ended


def _json_object(line: bytes) -> dict:
    """*line*'s JSON object; an empty one when it is none."""
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return {}
    return event if isinstance(event, dict) else {}


def _message_events(event: dict) -> Iterator[TurnEvent]:
    """The turn events of a background agent's whole message *event*: its text, its calls, their results."""
    content = (event.get("message") or {}).get("content")
    for block in content if event.get("type") == "assistant" and isinstance(content, list) else ():
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            yield Narration(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            yield ToolUse(block.get("name") or "tool", block.get("input") or {}, id=str(block.get("id") or ""))
    for call in _tool_calls(event)[1]:
        yield ToolDone(call)


# Where the CLI says a backgrounded command's output goes, in the result of the call that started it.
_OUTPUT_FILE = re.compile(r"(/\S+/tasks/([\w-]+)\.output)\b")


def _task_outputs(event: dict) -> Iterator[tuple[str, TaskOutput]]:
    """The tasks whose output files a main-chain ``user`` *event*'s tool results name."""
    content = (event.get("message") or {}).get("content")
    if event.get("type") != "user" or event.get("parent_tool_use_id") or not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            text = block.get("content")
            if isinstance(text, list):
                text = " ".join(str(part.get("text") or "") for part in text if isinstance(part, dict))
            if found := _OUTPUT_FILE.search(text if isinstance(text, str) else ""):
                yield found[2], TaskOutput(found[1], str(block.get("tool_use_id")))


def _task_event(line: bytes) -> dict | None:
    """*line*'s event when it is one of the CLI's ``task_*`` events, else None (cheaply: most lines are not)."""
    if b'"task_' not in line:
        return None
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    if (isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") in _TASK_SUBTYPES
            and isinstance(event.get("task_id"), str)):
        return event
    return None


def _tool_descriptions(line: bytes) -> dict[str, tuple[str | None, str | None]]:
    """What *line*'s main-chain tool calls say they run, by tool use id, when it is an ``assistant`` event: the
    ``description`` input the model gave the call (Bash's, Monitor's, Agent's) and its whole ``command`` (Bash,
    Monitor) or ``prompt`` (Agent), each None when absent.

    A backgrounded Bash's ``task_started`` describes it by its whole command; the summary is what the app lists, and
    the command or prompt is what it shows when the user opens the task (``BackgroundTask.detail``)."""
    if b'"tool_use"' not in line:
        return {}
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(event, dict) or event.get("type") != "assistant" or event.get("parent_tool_use_id"):
        return {}
    found = {}
    for block in (event.get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "tool_use" and isinstance(block.get("id"), str):
            tool_input = block.get("input") or {}
            description = tool_input.get("description")
            description = description.strip() if isinstance(description, str) and description.strip() else None
            detail = next((v for k in ("command", "prompt") if isinstance(v := tool_input.get(k), str) and v.strip()),
                          None)
            if description or detail:
                found[block["id"]] = (description, _task_detail(detail))
    return found


# The most of a task's whole command or prompt (``BackgroundTask.detail``) Claub keeps: a subagent's prompt can run to
# pages, and it is stored on the conversation and sent with it on every change.
TASK_DETAIL_CHARS = 4000


def _task_detail(text: str | None) -> str | None:
    """*text* trimmed to at most ``TASK_DETAIL_CHARS``, an ellipsis at the end when cut; None for nothing."""
    if not text or not text.strip():
        return None
    text = text.strip()
    return text if len(text) <= TASK_DETAIL_CHARS else text[:TASK_DETAIL_CHARS - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


# The longest a task's own description (a backgrounded Bash's whole command, when its call had no ``description``)
# is shown: the app lists it under a conversation's title.
TASK_LABEL_CHARS = 48


def _short_label(text: str) -> str:
    """*text* on one line of at most ``TASK_LABEL_CHARS``, cut at a word with an ellipsis when longer."""
    text = " ".join(text.split())
    if len(text) <= TASK_LABEL_CHARS:
        return text
    cut = text[:TASK_LABEL_CHARS - 1]
    if " " in cut[TASK_LABEL_CHARS // 2:]:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ;|&") + "\N{HORIZONTAL ELLIPSIS}"


class _Lines:
    """A process's stdout lines, read as they come by one task (``AgentProcess._pump``) for whoever reads a turn.

    Reading all the time keeps output Claub did not ask for (the CLI's own turns) out of the next turn's reply
    and lets the process see it at once. After the end, every read is ``b""``.
    """

    def __init__(self) -> None:
        # Each line, with whether it belongs to a turn (``_starts_turn``) once ``holds_turn`` has looked at it: only the
        # newest ``_unchecked`` lines are not looked at yet, so each line is parsed for it at most once, and not at all
        # while a turn reads them (nobody asks then).
        self._items: deque[list] = deque()
        self._unchecked = 0
        self._turn_lines = 0
        self._arrived = asyncio.Event()
        self.ended = False

    def put(self, line: bytes) -> None:
        self._items.append([line, False])
        self._unchecked += 1
        self._arrived.set()

    def end(self) -> None:
        self.ended = True
        self._arrived.set()

    async def get(self, timeout: float | None = None) -> bytes:
        """The next line, ``b""`` once stdout ended; ``TimeoutError`` after *timeout* seconds without one."""
        async with asyncio.timeout(timeout):
            while not self._items:
                if self.ended:
                    return b""
                self._arrived.clear()
                await self._arrived.wait()
        if self._unchecked == len(self._items):
            self._unchecked -= 1
            return self._items.popleft()[0]
        line, turn = self._items.popleft()
        self._turn_lines -= turn
        return line

    def holds_turn(self) -> bool:
        """Whether a line waiting to be read belongs to a turn."""
        if self._unchecked:
            for item in itertools.islice(reversed(self._items), self._unchecked):
                item[1] = _starts_turn(item[0])
                self._turn_lines += item[1]
            self._unchecked = 0
        return self._turn_lines > 0


class _Turn:
    """What one turn wrote, from its stream-json events in order (``feed``), until its ``result``.

    Claude Code emits each content block as its own ``assistant`` event, in
    order. Main-chain text is held until the next block shows what it was:
    before a tool call it is narration, reported as such and left out of
    the result's ``reply``; at the ``result`` it is the reply. With partial
    messages the tool call shows at its ``content_block_start``, before its
    input has streamed, which for a large Write is many seconds earlier.

    Text is collected across the turn's API calls, since the ``result``
    holds only the last one's. With *steers* (the process's uuids of
    steered messages not consumed yet), a ``result`` that comes before all
    of them are echoed ends one part, and the next part's reply is joined
    to it: the CLI runs a steer it takes in after its last tool call as a
    follow-up turn.
    """

    def __init__(self, process: AgentProcess, on_event: OnEvent | None = None,
                 steers: dict[str, Callable[[], None] | None] | None = None) -> None:
        self.process = process
        self.on_event = on_event
        self.steers = steers if steers is not None else {}
        self.texts: list[str] = []
        self.replies: list[str] = []
        self.narrations: list[str] = []
        self.collected: list[str] = []
        self.last_usage: dict | None = None
        self.last_model: str | None = None
        # Context size a compaction left, until a later call reports one.
        self.compacted: int | None = None
        self.streamed = self.new_block = False
        self.seen_tools: set[str] = set()
        # Indexes into collected: held main-chain text, and text narrated.
        self.held: list[int] = []
        self.narrated: set[int] = set()
        # Whether the subscription's usage limit stopped the turn.
        self.limit = LimitWatch()

    def _narrate(self) -> None:
        """A tool call follows the held text, so it is narration."""
        narration = _apply_reply_sentinel("\n\n".join(self.collected[i] for i in self.held))
        self.narrated.update(self.held)
        self.held = []
        if narration:
            self.narrations.append(narration)
            _emit(self.on_event, Narration(narration))

    def so_far(self) -> TurnResult:
        """What the turn wrote before its ``result``: a turn cut short."""
        text = _written(self.collected, "", set())
        reply = _written([t for i, t in enumerate(self.collected) if i not in self.narrated], "", set())
        return TurnResult(text, reply, tuple(self.narrations))

    def feed(self, event: dict) -> TurnResult | None:
        """Take in the turn's next *event*; the turn's result once it ended, else None."""
        if event.get("type") == "user" and event.get("isReplay") and event.get("uuid") in self.steers:
            on_taken = self.steers.pop(event.get("uuid"))
            if on_taken is not None:
                try:
                    on_taken()
                except Exception:
                    log.exception("Reporting a steered message as taken in failed")
            self.process._steers_changed()
        self.limit.feed(event)

        if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
            # A /compact turn makes no call after this, so the summary's
            # size is the context; an automatic one mid-turn is followed
            # by calls that report it.
            post = (event.get("compact_metadata") or {}).get("post_tokens")
            self.last_usage, self.compacted = None, post if isinstance(post, int) else None

        if event.get("type") == "stream_event" and not event.get("parent_tool_use_id"):
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_start":
                self.new_block = (inner.get("content_block") or {}).get("type") == "text"
                if self.held and (inner.get("content_block") or {}).get("type") == "tool_use":
                    self._narrate()
            elif inner.get("type") == "content_block_delta":
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    if self.new_block and self.streamed:
                        _emit(self.on_event, TextDelta("\n\n"))
                    _emit(self.on_event, TextDelta(delta["text"]))
                    self.streamed, self.new_block = True, False

        if event.get("type") == "assistant":
            msg = event.get("message", {})
            main_chain = not event.get("parent_tool_use_id")
            for block in msg.get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    if main_chain:
                        self.held.append(len(self.collected))
                    self.collected.append(block["text"].strip())
                elif block.get("type") == "tool_use" and block.get("id") not in self.seen_tools:
                    self.seen_tools.add(block.get("id"))
                    if self.held and main_chain:
                        self._narrate()
                    _emit(self.on_event, ToolUse(block.get("name") or "tool", block.get("input") or {},
                                                 not main_chain, str(block.get("id") or "")))
            # Context size is whatever the *latest* main-chain call carried.
            # Subagent messages (parent_tool_use_id set) have their own
            # context and would misreport ours, so they're skipped.
            if main_chain and msg.get("usage"):
                self.last_usage = msg["usage"]
                self.last_model = msg.get("model")
        elif event.get("type") == "user":
            for call in _tool_calls(event)[1]:
                _emit(self.on_event, ToolDone(call))

        if not self.process._is_result_event(event):
            return None
        # result.usage is the turn's *cumulative* total across every API
        # call, which overshoots the window badly on multi-call turns —
        # the last assistant message is the only live-context source.
        used = self.process._context_tokens(self.last_usage) if self.last_usage is not None else self.compacted
        if used is not None:
            window = self.process._context_window(event, self.last_model)
            if window:
                self.process._context_pct = 100.0 * used / window
        if self.last_model:
            self.process._turn_model = self.last_model
        result_text = self.process._extract_result(event)
        if event.get("is_error") and not self.seen_tools:
            detail = " ".join(
                p for p in (result_text, *(str(e) for e in (event.get("errors") or ()))) if p
            )
            if is_context_overflow(detail):
                raise ContextOverflow(f"Claude context overflow: {detail[:300]}")
        self.texts.append(_written(self.collected, result_text, set()))
        self.replies.append(_written(
            [t for i, t in enumerate(self.collected) if i not in self.narrated], result_text,
            {self.collected[i] for i in self.narrated},
        ))
        if self.steers:
            if self.replies[-1]:
                _emit(self.on_event, ReplyPart(self.replies[-1]))
            self.collected, self.held, self.narrated = [], [], set()
            return None
        limited, resets = self.limit.stopped(result_text or (self.collected[-1] if self.collected else ""), time.time())
        return TurnResult(
            "\n\n".join(text for text in self.texts if text),
            "\n\n".join(reply for reply in self.replies if reply),
            tuple(self.narrations),
            limited=limited, limit_resets=resets,
        )


def _check_error_event(event: dict, *, allow_overflow: bool = False) -> None:
    """Raise on error-type JSON events from the Claude CLI."""
    if event.get("type") == "error":
        error = event.get("error", {})
        if isinstance(error, dict) and error.get("type") == "authentication_error":
            raise AuthenticationError(
                f"Claude authentication failed: {error.get('message', '')}"
            )
        msg = error.get("message", "") if isinstance(error, dict) else str(error)
        if allow_overflow and is_context_overflow(msg):
            raise ContextOverflow(f"Claude context overflow: {msg}")
        raise RuntimeError(f"Claude error: {msg}")


def mcp_tools(event: dict, skip: Container[str]) -> dict[str, list[str]]:
    """The tools a ``system``/``init`` *event* lists for every connected server not in *skip*, by the name its
    tools carry (``grants.tool_server``), sorted bare names (``[]`` for one that lists none).

    A server still connecting (or failed) is left out: its tools are not
    listed yet, and what was learnt before stands.
    """
    connected = [tool_server(s["name"]) for s in event.get("mcp_servers") or []
                 if isinstance(s, dict) and isinstance(s.get("name"), str) and s.get("status") == "connected"]
    names = [t for t in event.get("tools") or [] if isinstance(t, str)]
    return {
        server: sorted(t[len(f"mcp__{server}__"):] for t in names if t.startswith(f"mcp__{server}__"))
        for server in connected if server not in skip
    }


class AgentProcess:
    """Long-running Claude Code process with stream-json I/O.

    Used for all Claude-backed agents (main and sub-agents alike). Each conversation gets
    its own persistent process that stays alive between messages.
    """

    backend: str = NAME
    supports_idle_compaction: bool = True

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
    ) -> None:
        self.workspace = workspace
        # Told every ``rate_limit_event`` (the subscription's usage, ``subscription_usage``).
        self.on_rate_limit = on_rate_limit
        # Whose Claude Code config it runs on: the user's own (no --settings, --tools or --strict-mcp-config; no
        # environment of Claub's but its names), or Claub's generated one. Decided where it is built
        # (``build_agent_process``): the instance's mode, and always the machine's own for a remote process.
        self.host_config = host_config
        # A remote topic's process: its claude runs there over ssh (``remote_command``), in *cwd* on that machine.
        self.remote = remote
        # Where the CLI runs: the instance's workspace, or the directory its conversation starts in.
        self.cwd = cwd or workspace
        # Directories it works in besides *cwd* (``--add-dir``): its chain topics' folders.
        self.add_dirs = list(add_dirs)
        # ``--permission-mode`` (``runtime.permission_mode``). Nobody answers a prompt, whatever the mode.
        self.permission_mode = permission_mode
        # What it may read outside the workspace (``Layout.read_roots``): its attachments, the browser's output.
        self.read_roots = list(read_roots)
        # The private machines' folders (``machines.is_private``), inside the machines' folder but never read.
        self.hidden_roots = list(hidden_roots)
        self.mcp_configs = mcp_configs or []
        self.agent_name = agent_name
        self.allowed_tools_additional = allowed_tools_additional or []
        # The tools of servers granted only in part that the grant leaves out (``grants.granted``).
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
        # The conversation this process runs, its topic, and the harness
        # servers' MCP config that names them (in a private file at start).
        self.conversation_id = conversation_id
        self.topic_id = topic_id
        self.harness_mcp = harness_mcp
        # The servers its topic grants, secrets filled in (a private file at
        # start), and the servers whose allow rules the shared settings keep
        # (None: every rule, for processes built without grants): the servers granted whole.
        self.granted_mcp = granted_mcp
        self.mcp_servers_allowed = mcp_servers_allowed
        # The servers its grant narrows (``Granted.narrowed``): their init lists only what is left of them.
        self.mcp_servers_narrowed = mcp_servers_narrowed
        # Container variables an instance's own MCP servers read directly (runtime.pass_env).
        self.pass_env = list(pass_env or [])
        self.browser_profile = browser_profile
        # The conversation's topics from the top-level one down (``instructions.ChainTopic``),
        # for the prompt and the per-turn header; None: the top-level topic alone.
        self.topic_chain = topic_chain
        # The topics layout's path variables (``Layout.env``): CLAUB_WORKSPACE, CLAUB_TOPIC_DIR, CLAUB_TOP_DIR.
        self.layout_env = dict(layout_env or {})
        # The instance's instruction caps (``layout.KEEP_WHOLE``: a top-level TOPIC.md and the instance file whole).
        self.keep_whole = keep_whole
        # A voice copy's transcript of its call's conversation (``call_transcript``), after its instructions.
        self.call_context = call_context
        # Told at every init each connected server's tools (``mcp_tools``) but the harness servers', which of
        # them Claub did not give it (the user's own: ``Topics.reported``), and apart the narrowed ones' (to add).
        self.on_tools = on_tools
        self._started_at: float | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._private_files: dict[str, Path] = {}
        # Set once its private files are discarded (stopped, killed, failed to start, found dead): it holds
        # its remote port no more.
        self._discarded = False
        self._session_id: str | None = None
        # The session this process was started to resume, and whether its CLI has sent ``system/init`` since:
        # before it, the CLI's ``NO_SESSION`` words mean the session is gone (``ResumeFailed``). Only those words
        # do: a bare EOF or crash is an ordinary failure, so a good session is never thrown away.
        self._resuming: str | None = None
        self._initialized = False
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: list[str] = []
        self._context_pct: float | None = None
        # The model the last completed turn's main chain ran on, as the API named it (``turn_model``).
        self._turn_model: str | None = None
        self._lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._first_message = False
        # True while a chat turn that accepts steer() is running.
        self._steerable = False
        # Steered messages the CLI has not consumed yet: uuid -> what to call once it has (``steer``).
        self._unconsumed_steers: dict[str, Callable[[], None] | None] = {}
        # Delayed ``background_tasks`` requests waiting on unconsumed steers (cancelled when consumed/ended/stopped).
        self._steer_bg_tasks: set[asyncio.Task] = set()
        # Told whenever that set changes (``steers_waiting``): the runtime shows how many messages wait.
        self.on_steers: Callable[[], None] | None = None
        self.on_title: Callable[[str], None] | None = None
        # Its stdout, read all the time (``_pump``) from its start, and the task reading it.
        self._lines: _Lines | None = None
        self._pump_task: asyncio.Task | None = None
        # Whether the CLI echoes each message it takes in (``--replay-user-messages``, set by ``start``): a turn
        # then reads as its own only what follows its message's echo.
        self._echoes = False
        # Told each turn the CLI ran on its own (``TurnResult``) that a turn Claub sent read before its message's
        # echo (``_read_until_result``): one a resumed session had pending, or a message from another Claude Code
        # session (``SendMessage``) that came just before (``AgentRuntime`` records and posts it).
        self.on_unprompted: Callable[[TurnResult], Awaitable[None]] | None = None
        # Told when the CLI begins a turn on its own while no turn is read (a background task's notification, a peer's
        # message): its owner reads it (``read_own_turn``) as a turn of the conversation (``AgentRuntime``). Without
        # one (a voice copy, the debug CLI) the process reads it itself and hands it to ``on_unprompted``.
        self.on_turn_begun: Callable[[], None] | None = None
        # Told already of the turn waiting in stdout; cleared when a reader takes the stream lock.
        self._own_turn_told = False
        # Its own reads of such turns, and the deliveries of their results (cancelled at ``stop``).
        self._own_tasks: set[asyncio.Task] = set()
        # How long the stream may stay silent while a tool call runs (``tool_silence``), from its environment.
        self.tool_silence = tool_silence({})
        self.reap_threshold = idle_threshold()
        # Its tasks that run in the background (``BackgroundTask``), by task id, and the ones the CLI started in the
        # foreground (not shown unless they are backgrounded). Told to ``on_background`` at each change.
        self._background: dict[str, BackgroundTask] = {}
        self._foreground: dict[str, BackgroundTask] = {}
        self.on_background: Callable[[list[BackgroundTask]], None] | None = None
        # What the apps show of a background task while it runs (``task_view``): the tool call that started each, what
        # each background agent did so far by that call, and where the CLI writes each command's output.
        self._task_calls: dict[str, str] = {}
        self._task_steps: dict[str, Steps] = {}
        self._task_outputs: dict[str, TaskOutput] = {}
        # The ``description`` and whole command or prompt of its recent tool calls, by tool use id
        # (``_tool_descriptions``): a task's ``task_started`` follows the call that started it. Only the last few are kept.
        self._call_descriptions: dict[str, tuple[str | None, str | None]] = {}

    @property
    def background(self) -> list[BackgroundTask]:
        """Its live background tasks, oldest first."""
        return list(self._background.values())

    def _track_task(self, event: dict) -> None:
        """Follow one ``task_*`` event (``_TASK_SUBTYPES``); tell ``on_background`` when the background set changed."""
        task_id, subtype = event["task_id"], event["subtype"]
        before = len(self._background)
        if subtype == "task_started":
            own = str(event.get("description") or "")
            described, detail = self._call_descriptions.pop(str(event.get("tool_use_id")), (None, None))
            task = BackgroundTask(task_id, described or _short_label(own or str(event.get("task_type") or "task")),
                                  str(event.get("task_type") or "task"), time.time(), detail or _task_detail(own))
            (self._background if event.get("is_backgrounded") else self._foreground)[task_id] = task
            self._task_calls[task_id] = call = str(event.get("tool_use_id") or "")
            if call and task.kind in _AGENT_TASKS:
                self._task_steps[call] = Steps(self.cwd)
        elif subtype == "task_notification" or (event.get("patch") or {}).get("status") in _TASK_ENDED:
            self._background.pop(task_id, None)
            self._foreground.pop(task_id, None)
            self._task_steps.pop(self._task_calls.pop(task_id, ""), None)
            self._task_outputs.pop(task_id, None)
        elif (event.get("patch") or {}).get("is_backgrounded") and task_id in self._foreground:
            self._background[task_id] = self._foreground.pop(task_id)
        else:
            return
        if len(self._background) != before:
            self._tell_background()

    def _end_tasks(self) -> None:
        """Its output ended: whatever it ran in the background ended with it."""
        self._foreground.clear()
        for kept in (self._task_calls, self._task_steps, self._task_outputs):
            kept.clear()
        if self._background:
            self._background.clear()
            self._tell_background()

    def _show_task(self, line: bytes) -> None:
        """Follow what a stdout *line* says of a running task: a background agent's own message (its steps), or the
        result of the call that started a command (the file its output goes to)."""
        if self._task_steps and b'"parent_tool_use_id"' in line:
            event = _json_object(line)
            if (steps := self._task_steps.get(str(event.get("parent_tool_use_id")))) is not None:
                for shown in _message_events(event):
                    steps.show(shown)
                return
        if b'.output' in line and b'"tool_result"' in line:
            for task_id, output in _task_outputs(_json_object(line)):
                # Only the result of the call that started the task names its file: any other text may say anything.
                if self._task_calls.get(task_id) not in (None, output.call):
                    continue
                self._task_outputs[task_id] = output
                while len(self._task_outputs) > 64:
                    del self._task_outputs[next(iter(self._task_outputs))]

    async def task_view(self, task_id: str) -> dict | None:
        """What background task *task_id* has done so far: ``items`` and ``running`` (``Steps``) of an agent, or the
        end of a command's ``output``; None when it does not run (any more)."""
        if task_id not in self._background:
            return None
        call = self._task_calls.get(task_id, "")
        if (steps := self._task_steps.get(call)) is not None:
            return {"items": steps.items[-KEEP:], "running": steps.running}
        output = self._task_outputs.get(task_id)
        return {"output": await output.tail(self.remote) if output is not None and output.call == call else None}

    def _tell_background(self) -> None:
        log.info("Agent %s has %d background task(s)", self.agent_name, len(self._background))
        if self.on_background is None:
            return
        try:
            self.on_background(self.background)
        except Exception:
            log.exception("Telling agent %s's background tasks failed", self.agent_name)

    @property
    def busy(self) -> bool:
        """True when a send_message call is in progress (stream lock held)."""
        return self._lock.locked()

    async def prepare(self) -> None:
        """Nothing more to do before the first message of a prepared agent (``AgentRuntime.prepare``): the CLI
        builds its prompt and connects its MCP servers as it starts, and calls no model until a message is written
        to its stdin, which nothing does before the first turn."""

    async def wait_until_idle(self) -> None:
        """Block until no send_message is in flight.

        Waits on the stream lock, which is FIFO — so this drains the current
        turn *and* anything already queued behind it. Used before swapping the
        process out (e.g. applying a ``/model`` change) so a live turn is never
        killed mid-flight.
        """
        async with self._lock:
            pass

    def _managed_settings(self, read_roots: list[Path]) -> str:
        """Anchor generated file rules to this agent, not the settings folder.

        Generated settings enable file tools by bare name, which Claude treats
        as every path in the container. Replace those with this agent's scope:
        the workspace (Claude's cwd), configured additional directories, and
        read-only roots for the approved global skill directories.
        """
        assert self.config_dir is not None
        settings = json.loads((self.config_dir / 'settings.json').read_text())
        permissions = settings['permissions']
        prefix = self.workspace.resolve().as_posix()
        if any(char in prefix for char in _GLOB_CHARS):
            raise ConfigurationError('Claude workspace path cannot contain permission glob metacharacters')
        # The machines' folders, beside the workspace (``Layout.machines_dir``): read-only to an agent.
        machines = (self.workspace.resolve().parent / 'machines').as_posix()
        permissions['deny'] = [*permissions.get('deny', []), *(
            f'{tool}(/{machines}/**)' for tool in ('Write', 'Edit'))]
        # A private machine's folder is not read either, though the machines' folder is.
        permissions['deny'] = [*permissions.get('deny', []), *(
            f'{tool}(/{root.resolve().as_posix()}/**)'
            for root in self.hidden_roots for tool in ('Read', 'Glob', 'Grep'))]
        # A repository's .git/config names programs (core.fsmonitor, filters,
        # aliases) that the git MCP's git would run as root in the bot
        # container, so .git is never written by the file tools.
        permissions['deny'] = [*permissions.get('deny', []), *(
            f'{tool}(/{prefix}/{pattern})'
            for pattern in _GIT_DENY_PATTERNS for tool in ('Write', 'Edit')
        )]
        policy_path = self.config_dir / 'workspace-policy.json'
        if policy_path.exists():
            patterns = json.loads(policy_path.read_text())['deny']
            # The workspace holds every topic's folder: each pattern applies inside each.
            rooted = f'{prefix}/topics/*'
            replacements = {
                f'{tool}(/{pattern})': f'{tool}(/{rooted}/{pattern})'
                for pattern in patterns for tool in ('Read', 'Write', 'Edit', 'Glob', 'Grep')
            }
            denied = permissions.get('deny', [])
            # Machines' topic folders are readable (below), so the same patterns apply in each of them too.
            in_machines = {
                f'{tool}(/{pattern})': f'{tool}(/{machines}/*/topics/*/{pattern})'
                for pattern in patterns for tool in ('Read', 'Write', 'Edit', 'Glob', 'Grep')
            }
            permissions['deny'] = [replacements.get(rule, rule) for rule in denied] + [
                in_machines[rule] for rule in denied if rule in in_machines]
        allow = permissions.get('allow', [])
        permissions['allow'] = [rule for rule in allow if rule not in _FILE_TOOLS and self._granted_rule(rule)]
        if 'Agent' in allow:
            permissions['allow'] += [tool for tool in _DELEGATION_TOOLS if tool not in permissions['allow']]
            hook = Path(__file__).with_name('own_subagents_hook.py')
            settings.setdefault('hooks', {}).setdefault('PreToolUse', []).append({
                'matcher': '^SendMessage$',
                'hooks': [{'type': 'command', 'command': shlex.join([sys.executable, '-I', str(hook)])}]})
        if 'Read' in allow:
            for root in [*read_roots, *self.read_roots, Path(machines)]:
                path = root.as_posix()
                if any(char in path for char in _GLOB_CHARS):
                    raise ConfigurationError('Claude read root cannot contain permission glob metacharacters')
                permissions['allow'].append(f'Read(/{path}/**)')
        return json.dumps(settings)

    def _chain(self) -> list[ChainTopic]:
        return list(self.topic_chain or [ChainTopic(self.agent_name or self.workspace.name)])

    def _turn_header(self) -> str:
        """The short header of each message: the topic, its folder, the notes changed since the process started."""
        chain = self._chain()
        folder = chain[-1].dir(self.workspace)
        header = f"[topic: {' > '.join(t.title for t in chain)} | folder: {folder}]"
        changed = self._changed_notes(chain)
        if changed:
            header += f" [notes changed since this session began: {', '.join(changed)}]"
        return header

    def _changed_notes(self, chain: list[ChainTopic], limit: int = 10) -> list[str]:
        """The chain's ``memory/`` notes written since this process started, by full path."""
        if self._started_at is None:
            return []
        changed: list[str] = []
        for topic in chain:
            root = topic.dir(self.workspace)
            try:
                paths = sorted((root / 'memory').rglob('*.md'))
            except OSError:
                continue
            for path in paths:
                try:
                    if path.is_file() and path.stat().st_mtime > self._started_at:
                        changed.append(str(path))
                except OSError:
                    continue
        if len(changed) > limit:
            changed = changed[:limit] + [f'and {len(changed) - limit} more']
        return changed

    def _granted_rule(self, rule: str) -> bool:
        """Whether an allow rule concerns a server this process has (non-MCP rules always do)."""
        if self.mcp_servers_allowed is None or not rule.startswith('mcp__'):
            return True
        return rule.split('__')[1] in self.mcp_servers_allowed

    def _listed_tools(self, event: dict) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """The tools *event* lists for its servers but the harness servers: those it has whole, and apart those its
        grant narrows. A narrowed server lists only the grant's tools and any it gained since (no deny names them
        yet), so its list adds to what is known of it rather than replacing it."""
        listed = mcp_tools(event, HARNESS_SERVERS)
        narrowed = {server: tools for server, tools in listed.items() if server in self.mcp_servers_narrowed}
        return {server: tools for server, tools in listed.items() if server not in narrowed}, narrowed

    def _reported(self, listed: dict[str, list[str]]) -> frozenset[str]:
        """Of *listed*, the servers Claub did not give it: the user's own."""
        ours = {tool_server(name) for name in (self.granted_mcp or {}).get("mcpServers", {})}
        return frozenset(listed) - ours

    def _write_private(self, kind: str, suffix: str, text: str) -> Path:
        """Hand Claude a large input in a private file, not an argument.

        Linux caps each argv string at 128 KiB; a long workspace CLAUDE.md
        plus its skills, or a workspace's self-authored subagents, exceed
        that and exec fails with E2BIG. The file lives in the private
        runtime config dir and is removed on stop.
        """
        path = self._private_files.get(kind)
        if path is None:
            fd, name = tempfile.mkstemp(
                prefix=f'{kind}-{self.agent_name or "agent"}-', suffix=suffix, dir=self.config_dir,
            )
            os.close(fd)
            path = self._private_files[kind] = Path(name)
        path.write_text(text)
        return path

    def _workspace_subagents(self) -> dict[str, dict]:
        """Self-authored subagents from the chain topics' ``.claude-agents/``.

        Claude does not discover them itself (they are not in a ``.claude/``
        folder, and generated config has ``--setting-sources ''``), so they
        are passed with ``--agents``. Their ``tools`` can only narrow
        the ``--tools`` set, and none may take the agent's own name. A
        subagent never sees the agent's prompt, where its skills index is,
        and the Skill tool finds none; each prompt gets an index of the
        SKILL.md files to Read instead.
        """
        from .instructions import chain_skill_dirs, chain_subagent_dirs  # noqa: PLC0415
        roots = chain_skill_dirs(self.workspace, self._chain())
        priority = list(roots)
        if self.config_dir is not None:
            roots.insert(0, self.config_dir / 'skills')
        denied = set(self.disallowed_skills or [])
        skill_files = [path for root in roots for path in sorted(root.glob('*/SKILL.md'))
                       if path.parent.name not in denied]
        # The nearest topic's skill wins a name (global skills come last).
        seen: set[str] = set()
        if self.config_dir is not None:
            priority.append(self.config_dir / 'skills')
        ranked = sorted(skill_files, key=lambda p: next(i for i, r in enumerate(priority) if p.is_relative_to(r)))
        skill_files = [p for p in ranked if not (p.parent.name in seen or seen.add(p.parent.name))]
        skill_index = ''.join(f'\n- {path.parent.name}: {path}' for path in skill_files)
        if skill_index:
            skill_index = ('\n\n## Skills\nThe Skill tool does not load these skills. To use one, Read its '
                           'SKILL.md and the sibling files it points to:' + skill_index)
        agents: dict[str, dict] = {}
        # The farthest first, so the nearest topic's subagent of a name is the one kept.
        paths = [p for d in reversed(chain_subagent_dirs(self.workspace, self._chain()))
                 for p in sorted(d.glob('*.md'))]
        for path in paths:
            try:
                match = re.match(r'^---\s*\n(.*?)\n---\s*\n?(.*)', path.read_text(), re.DOTALL)
                meta = yaml.safe_load(match.group(1)) if match else None
                name = meta.get('name') if isinstance(meta, dict) else None
                if not isinstance(name, str) or not name or name == self.agent_name:
                    raise ValueError('missing or reserved name')
                definition = {'description': str(meta.get('description', '')),
                              'prompt': match.group(2).strip() + skill_index}
                if isinstance(meta.get('model'), str):
                    definition['model'] = meta['model']
                tools = meta.get('tools')
                if isinstance(tools, str):
                    tools = [tool.strip() for tool in tools.split(',') if tool.strip()]
                if isinstance(tools, list) and all(isinstance(tool, str) for tool in tools):
                    definition['tools'] = tools
            except (OSError, ValueError, yaml.YAMLError) as exc:
                log.warning('Skipping subagent %s for %s: %s', path.name, self.agent_name, exc)
                continue
            agents[name] = definition
        return agents

    def _build_command(self, session_id: str | None) -> list[str]:
        from .instructions import load_instructions  # noqa: PLC0415
        cmd = [
            "claude",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", self.permission_mode,
            # Nobody answers a prompt here: what the mode would ask about is refused at once
            # (checked without --print on CLI 2.1.326: a refused Write comes back in about 3 s).
            "--permission-prompts", "none",
            # Echoes each user message as the CLI consumes it; steer() relies
            # on the echo to know whether a steer joined the running turn.
            "--replay-user-messages",
            # Token-level stream events: the turn's events carry the reply while it is
            # generated, and a tool call shows at its start.
            "--include-partial-messages",
            # Render the prompt afresh at every start: by default a resumed session reuses the one
            # recorded at its first request, so an edited TOPIC.md or notes index would never reach it.
            "--system-prompt-snapshot", "off",
        ]
        for directory in self.add_dirs:
            cmd.extend(["--add-dir", str(directory)])
        # Whose Claude Code config this process runs on: Claub's generated one, or the user's own.
        managed = not self.host_config
        # On the user's config the Agent tool is theirs to have; generated config offers it only
        # with tools.delegation, which compiles to an Agent allow (without it the tool is left
        # out of --tools entirely, not just denied).
        delegation, limits = True, None
        if managed:
            permissions = json.loads((self.config_dir / 'settings.json').read_text())['permissions']
            delegation = 'Agent' in permissions.get('allow', [])
            limits = tool_limits(delegation)
        label = f'{self.agent_name or "agent"} ({self.conversation_id or "-"})'
        instructions, skill_roots = load_instructions(
            self.workspace, self._chain(), self.config_dir, self.disallowed_skills,
            base_instructions=base_instructions(self.workspace, self.cwd, tools=limits, keep_whole=self.keep_whole,
                                                hidden=self.hidden_roots,
                                                machine=self._chain()[-1].machine,
                                                secrets="CLAUB_SECRET_URL" in self.layout_env),
            keep_whole=self.keep_whole, label=label,
        )
        if self.call_context:
            instructions += "\n\n" + self.call_context
        cmd.extend(['--append-system-prompt-file', str(self._write_private('instructions', '.md', instructions))])
        allowed = list(self.allowed_tools_additional)
        if managed:
            tools = ','.join(['Read,Write,Edit,Glob,Grep,WebSearch,WebFetch,Skill', *(_DELEGATION_TOOLS if delegation else ())])
            # With ToolSearch the CLI loads every tool of the other servers only when the agent looks for it.
            if any(s.get('alwaysLoad') for s in (self.granted_mcp or {}).get('mcpServers', {}).values()):
                tools += ',ToolSearch'
            cmd.extend([
                '--settings', self._managed_settings(skill_roots),
                '--setting-sources', '',
                '--tools', tools,
                # Strict: only the configs passed here. Otherwise connectors synced from the
                # authenticated claude.ai account leak in, and the model reaches for
                # e.g. mcp__claude_ai_Gmail__* over the configured google_* MCP —
                # a tool the settings.json allow-list denies with no way to approve.
                '--strict-mcp-config',
            ])
        else:
            # The user's settings, CLAUDE.md files, skills, agents and MCP servers load as in any
            # Claude Code run there. The instance's global skills are outside the working directory.
            for root in skill_roots:
                cmd.extend(['--add-dir', str(root)])
            # No generated settings carry its read roots (its attachments, the browser's output) here,
            # so each one that exists is a further working directory.
            for root in self.read_roots:
                if root.is_dir():
                    cmd.extend(['--add-dir', str(root)])
            # The user's own permission rules decide their tools; no rule of theirs names Claub's
            # harness servers, so those are allowed here (generated config: tools.mcp.allow).
            # A harness server granted in part has only its grant's tools allowed (``grants.granted``).
            allowed += [f'mcp__{name}__*' for name in (self.harness_mcp or {}).get('mcpServers', {})
                        if self._granted_rule(f'mcp__{name}__*')]
        # The agent's own prompt is part of the appended prompt (its top-level
        # topic's instructions); only self-authored subagents go in --agents.
        subagents = self._workspace_subagents() if delegation else {}
        if subagents:
            cmd.extend(["--agents", str(self._write_private('agents', '.json', json.dumps(subagents)))])
        mcp_configs = [str(p) for p in self.mcp_configs]
        if self.granted_mcp:
            mcp_configs.append(str(self._write_private('granted', '.json', json.dumps(self.granted_mcp))))
        if self.harness_mcp:
            mcp_configs.append(str(self._write_private('mcp', '.json', json.dumps(self.harness_mcp))))
        if mcp_configs:
            cmd.extend(["--mcp-config"] + mcp_configs)
        if allowed:
            cmd.extend(["--allowedTools"] + allowed)
        disallowed = [*self.disallowed_tools, *(f"Skill({s})" for s in self.disallowed_skills)]
        if disallowed:
            cmd.extend(["--disallowedTools"] + disallowed)
        if self._cli_model():
            cmd.extend(["--model", self._cli_model()])
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.debug:
            cmd.append("--no-session-persistence")
        elif session_id:
            cmd.extend(["--resume", session_id])
        return cmd

    def _format_input(
        self, content: str, session_id: str, images: list[Path] | None = None,
        message_uuid: str | None = None,
    ) -> str:
        payload: str | list[dict] = content
        if images:
            from claude_assistant.workspace_files import read_workspace_image

            blocks: list[dict] = [{"type": "text", "text": content}]
            total = 0
            for image in images[:8]:
                try:
                    mime, data = read_workspace_image(
                        self.workspace, str(image), read_roots=self.read_roots,
                    )
                    total += len(data)
                    if total > 32 * 1024 * 1024:
                        raise ValueError("Image attachment batch limit exceeded")
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": mime,
                        "data": base64.b64encode(data).decode(),
                    }})
                except (ValueError, OSError) as exc:
                    blocks[0]["text"] += f"\n[Image not loaded: {image}: {exc}]"
            payload = blocks
        message = {
            "type": "user",
            "message": {"role": "user", "content": payload},
            "session_id": session_id,
            "parent_tool_use_id": None,
        }
        if message_uuid:
            message["uuid"] = message_uuid
        return json.dumps(message)

    def _parse_session_id(self, event: dict) -> str | None:
        if event.get("type") == "system" and event.get("subtype") == "init":
            return event.get("session_id")
        return None

    def _is_result_event(self, event: dict) -> bool:
        return event.get("type") == "result"

    def _extract_result(self, event: dict) -> str:
        return event.get("result", "")

    @staticmethod
    def _context_tokens(usage: dict) -> int:
        """Tokens occupying the context window, input-only.

        Matches how the CLI's own statusline derives ``used_percentage``:
        fresh input plus both cache legs, and *not* output tokens.
        """
        return (
            usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
        )

    @staticmethod
    def _context_window(result_event: dict, model: str | None) -> int | None:
        """Context window size for `model`, read off the result event's modelUsage.

        The CLI reports the real window per model (200k, or 1M on extended
        context), so nothing is hardcoded here. Subagents can add entries for
        other models; prefer the main chain's model and fall back to the
        largest window reported rather than guessing.
        """
        model_usage = result_event.get("modelUsage") or {}
        if not isinstance(model_usage, dict):
            return None
        entry = model_usage.get(model) if model else None
        if isinstance(entry, dict) and entry.get("contextWindow"):
            return int(entry["contextWindow"])
        windows = [
            int(v["contextWindow"])
            for v in model_usage.values()
            if isinstance(v, dict) and v.get("contextWindow")
        ]
        return max(windows) if windows else None

    def _env(self) -> dict[str, str]:
        """The CLI's environment: an allowlist of the container's, no secrets, plus this process's identity.

        A server's secrets reach it through its entry in the private MCP
        file (``grants``), never through this environment. On the user's own
        config nothing of theirs is changed: Claub only adds its ``CLAUB_*``
        names and the switch its turn reader needs, and the compaction point
        when claub.yaml or the topic sets ``compact_pct``.
        """
        env = process_env(os.environ, self.pass_env)
        env.update(self._claub_env())
        if not self.host_config:
            # Neutralize git's interactive editor so `rebase -i`, `commit` without
            # -m, etc. don't hang waiting on stdin.
            env["GIT_EDITOR"] = "true"
            # Past a secret request's longest wait (``CLI_MCP_TOOL_TIMEOUT_MS``).
            env.setdefault("MCP_TOOL_TIMEOUT", str(CLI_MCP_TOOL_TIMEOUT_MS))
        return env

    def _cli_model(self) -> str | None:
        """The model ``--model`` names (a local model's process names its server's id, ``LocalClaudeProcess``)."""
        return self.model

    def _claub_env(self) -> dict[str, str]:
        """What Claub adds to any process's environment: its ``CLAUB_*`` identity and path names, and its
        compaction point. A remote process's ``claude`` gets exactly these: the machine's own login and
        environment do the rest, so no token, ``PATH`` or ``HOME`` of the bot's goes there."""
        env: dict[str, str] = {}
        if self.agent_name:
            env["CLAUB_AGENT_NAME"] = self.agent_name
        # The topic's browser profile (by default its label).
        env.update(browser.env(self.agent_name, self.browser_profile))
        if self.conversation_id:
            env["CLAUB_CONVERSATION_ID"] = self.conversation_id
        if self.topic_id:
            env["CLAUB_TOPIC_ID"] = self.topic_id
        env.update(self.layout_env)
        if self.compact_pct is not None:
            env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(self.compact_pct)
        return env

    def _spawn(self, session_id: str | None) -> tuple[list[str], Path, dict[str, str]]:
        """The argv, working directory and environment of the child this process starts.

        Locally, ``claude`` itself in *cwd*. Remotely, the local ``ssh`` (``remote_command``) with a minimal
        environment, in the workspace (a directory that is here; *cwd* is on the remote machine).
        """
        argv = self._build_command(session_id)
        if self.remote is None:
            return argv, self.cwd, self._env()
        return remote_command(self.remote, self.cwd, self._claub_env(), argv), self.workspace, ssh_env(os.environ)

    @property
    def holds_remote_port(self) -> bool:
        """Whether its remote port is in use: a remote process built and not yet discarded or ended."""
        return (self.remote is not None and not self._discarded
                and (self._process is None or self._process.returncode is None))

    async def _run_hooks(self, hooks: list[str], phase: str) -> None:
        """Run shell hooks sequentially. Failures are logged, never raised."""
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
                    _, stderr = await asyncio.wait_for(
                        hp.communicate(), timeout=self.hook_timeout
                    )
                except asyncio.TimeoutError:
                    hp.kill()
                    await hp.wait()
                    log.warning(
                        "%s hook timed out after %.1fs (agent=%s): %s",
                        phase, self.hook_timeout, self.agent_name, hook,
                    )
                    continue
                if hp.returncode != 0:
                    log.warning(
                        "%s hook failed (rc=%d, agent=%s): %s\nstderr: %s",
                        phase, hp.returncode, self.agent_name, hook,
                        stderr.decode(errors="replace").strip(),
                    )
                else:
                    log.debug(
                        "%s hook ok (agent=%s): %s", phase, self.agent_name, hook,
                    )
            except Exception:
                log.exception(
                    "%s hook raised (agent=%s): %s", phase, self.agent_name, hook,
                )

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        """Start the claude process. Session ID is captured lazily from stream events.

        ``run_hooks=False`` skips the on_start hooks, for switching an agent to
        another conversation while what they started (its browser) stays up.
        """
        async with self._lifecycle_lock:
            self._ready.clear()
            # A restart re-reads the transcript, so the old reading is stale
            # until the next turn reports a fresh one.
            self._context_pct = None
            if run_hooks:
                await self._run_hooks(self.on_start_hooks, phase="on_start")
            cmd, cwd, env = self._spawn(session_id)
            self._resuming, self._initialized = session_id, False
            # A remote process's environment is ssh's: its claude's tool timeouts are the machine's, unknown here.
            self.tool_silence = tool_silence(env if self.remote is None else {})
            log.info("Starting agent %s: %s", self.agent_name or "unnamed", redact_secrets(" ".join(cmd)))
            self._process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                limit=10 * 1024 * 1024,  # 10MB — Claude stream-json can emit large lines
            )
            self._stderr_tail = []
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            self._echoes = "--replay-user-messages" in cmd
            self._start_pump()
            self._started_at = time.time()
            self._first_message = True
            self._ready.set()

    async def _drain_stderr(self) -> None:
        """Log stderr from the claude process. Lines that look like errors get INFO."""
        if not self._process or not self._process.stderr:
            return
        while True:
            line = await self._process.stderr.readline()
            if not line:
                return
            text = line.decode(errors="replace").strip()
            self._stderr_tail = [*self._stderr_tail[-19:], text]
            lowered = text.lower()
            if any(k in lowered for k in ("error", "exception", "timeout", "traceback")):
                log.info("claude stderr (agent=%s): %s", self.agent_name, text)
            else:
                log.debug("claude stderr (agent=%s): %s", self.agent_name, text)

    def _start_pump(self) -> _Lines:
        """Start reading the current process's stdout into a fresh ``_Lines``."""
        lines = self._lines = _Lines()
        self._pump_task = asyncio.create_task(self._pump(self._process.stdout, lines))
        return lines

    def _stream(self) -> _Lines:
        """The current process's stdout lines (reading starts here for a process ``start`` did not start)."""
        if self._lines is None:
            return self._start_pump()
        return self._lines

    async def _pump(self, stdout: asyncio.StreamReader, lines: _Lines) -> None:
        """Read *stdout* into *lines* until it ends; a turn starting while none is read is the CLI's own.

        What a background subagent writes between turns is dropped: the next turn would take it for its own."""
        try:
            while line := await stdout.readline():
                if lines is self._lines:
                    self._show_task(line)
                if not self._lock.locked() and not lines.holds_turn() and _from_subagent(line):
                    continue
                lines.put(line)
                if lines is self._lines:
                    if described := _tool_descriptions(line):
                        self._call_descriptions.update(described)
                        while len(self._call_descriptions) > 64:
                            del self._call_descriptions[next(iter(self._call_descriptions))]
                    elif (task := _task_event(line)) is not None:
                        self._track_task(task)
                    self._check_unprompted()
        except (OSError, ValueError) as exc:
            log.warning("Reading the output of agent %s failed: %r", self.agent_name, exc)
        finally:
            lines.end()
            if lines is self._lines:
                self._end_tasks()

    def _check_unprompted(self) -> None:
        """Tell of the turn waiting in stdout when no turn is being read: one the CLI began on its own.

        Its owner is told once (``on_turn_begun``) until a reader takes the stream lock; without one, the process
        reads it itself."""
        if (self._lock.locked() or self._own_turn_told or self._lines is None
                or not self._lines.holds_turn()):
            return
        self._own_turn_told = True
        if self.on_turn_begun is None:
            self._own_task(self._read_own_turns())
            return
        try:
            self.on_turn_begun()
        except Exception:
            log.exception("Telling of a turn agent %s began on its own failed", self.agent_name)

    @property
    def own_turn_waiting(self) -> bool:
        """Whether stdout holds a turn no reader has taken: one the CLI began on its own."""
        return self._lines is not None and self._lines.holds_turn()

    async def read_own_turn(self, on_event: OnEvent | None = None) -> TurnResult | None:
        """Read the turn the CLI began on its own to its ``result``, under the stream lock; None when none waits.

        Holding the lock, it makes a message sent meanwhile wait, as the CLI
        takes it only after this turn, and lets ``interrupt`` stop it. A turn
        Claub sent first may have read the waiting lines (``_read_until_result``);
        then there is none left. *on_event* gets its events as a sent turn's.
        The inactivity limits are a sent turn's (``_read_until_result``).

        Raises ``OwnTurnFailed``, with what it wrote so far, when it ends without
        a ``result``. After a timeout the rest of it is left unread, not taken
        for a new turn: the owner stops the process, or a sent turn reads it.
        """
        timed_out = False
        try:
            async with self._lock:
                self._own_turn_told = False
                lines = self._lines
                if lines is None or not lines.holds_turn():
                    return None
                log.info("Reading a turn agent %s ran on its own", self.agent_name)
                turn = _Turn(self, on_event)
                try:
                    return await self._read_until_result(INACTIVITY_TIMEOUT, on_event=on_event, turn=turn)
                except Exception as exc:
                    timed_out = isinstance(exc, TurnTimedOut)
                    if timed_out:
                        self._own_turn_told = True
                    partial = turn.so_far()
                    raise OwnTurnFailed(
                        f"A turn agent {self.agent_name} ran on its own ended without a result: {exc}",
                        partial if partial.text.strip() else None, timed_out,
                    ) from exc
        finally:
            if not timed_out:
                # The CLI may have begun another meanwhile.
                self._check_unprompted()

    async def _read_own_turns(self) -> None:
        """Read the turn the CLI began on its own and hand it over: a process no runtime owns (``on_turn_begun``)."""
        try:
            result = await self.read_own_turn()
        except OwnTurnFailed as exc:
            log.warning("%s", exc)
            result = exc.partial
        if result is not None:
            self._hand_over(result)

    def _own_task(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._own_tasks.add(task)
        task.add_done_callback(self._own_tasks.discard)

    def _hand_over(self, result: TurnResult) -> None:
        """Give *result*, from a turn the CLI ran on its own, to ``on_unprompted``."""
        log.info("Turn agent %s ran on its own ended (result_len=%d)", self.agent_name, len(result.text))
        if not result.text.strip() or self.on_unprompted is None:
            return

        async def deliver() -> None:
            try:
                await self.on_unprompted(result)
            except Exception:
                log.exception("Delivering a turn agent %s ran on its own failed", self.agent_name)

        self._own_task(deliver())

    def _resume_refused(self, event: dict) -> bool:
        """Whether *event* is the CLI's ``NO_SESSION`` result for the session this process was started to resume."""
        if not self._resuming or self._initialized:
            return False
        if event.get("type") != "result" or not event.get("is_error"):
            return False
        return any(NO_SESSION in str(error) for error in event.get("errors") or ())

    async def _failed_resume(self) -> ResumeFailed | None:
        """For a resuming process gone before its init: ``ResumeFailed`` when its output says the session is gone.

        Reads what is left of its stdout and lets stderr drain (each for at most 2 s), then looks for the
        CLI's ``NO_SESSION`` words in either. None otherwise (not resuming, past init, or no such words).
        """
        if not self._resuming or self._initialized or self._process is None:
            return None
        found = False
        if self._process.stdout is not None:
            lines = self._stream()
            try:
                async with asyncio.timeout(2):
                    while line := await lines.get():
                        try:
                            event = json.loads(line.decode(errors="replace").strip())
                        except json.JSONDecodeError:
                            continue
                        found = found or (isinstance(event, dict) and self._resume_refused(event))
            except (TimeoutError, OSError, ValueError):
                pass
        if self._stderr_task is not None:
            await asyncio.wait({self._stderr_task}, timeout=2)
        found = found or any(NO_SESSION in line for line in self._stderr_tail)
        if not found:
            return None
        return ResumeFailed(f"Claude could not resume session {self._resuming}: no conversation found")

    async def _ended(self, what: str) -> RuntimeError:
        """The error for a process gone under a turn. A remote one's says how ssh ended and the last of its
        stderr (a missing directory there, a refused login, a forward that failed), shown in the conversation."""
        if self.remote is None or self._process is None:
            return RuntimeError(what)
        if self._stderr_task is not None:
            await asyncio.wait({self._stderr_task}, timeout=2)
        try:
            async with asyncio.timeout(2):
                code = await self._process.wait()
        except (TimeoutError, OSError):
            code = self._process.returncode
        tail = " | ".join(line for line in self._stderr_tail[-5:] if line)
        return RuntimeError(f"{what} (ssh to {self.remote.host} exited {code}{': ' + tail if tail else ''})")

    async def send_message(
        self,
        content: str,
        inactivity_timeout: float = INACTIVITY_TIMEOUT,
        raw: bool = False,
        images: list[Path] | None = None,
        steerable: bool = False,
        on_event: OnEvent | None = None,
    ) -> TurnResult:
        """Send a message and return what the agent wrote.

        Two timeouts:
        - ``TURN_TIMEOUT`` (2h): cap on the entire turn end-to-end, for a
          local process only; a remote one's turn has no overall cap (its
          long turns were restarted mid-work, 2026-11-26).
        - ``inactivity_timeout`` (default 5min): max gap between stream-json
          events. Catches silent wedges (stuck MCP child, hung tool call)
          where the subprocess is alive but not emitting. While a tool call
          runs the CLI writes nothing, so then the gap may last
          ``tool_silence`` (past the longest tool timeout).

        Either raises ``TurnTimedOut``: the process is stuck mid-turn, and
        what its tools did may not be undone, so the caller must not send
        the message again.

        ``raw`` sends ``content`` verbatim: it skips the first-message
        ``[current time: ...]`` prefix (which would corrupt a slash command
        like ``/compact``) and leaves ``_first_message`` untouched so the next
        real user message still gets its time prefix.

        ``steerable`` lets ``steer()`` add messages to this turn; the reply
        then covers them too.

        ``on_event`` gets the turn's events as they happen (``turn_events``):
        the main chain's text as it is generated, each tool call once, and
        the text written before a tool call as narration, as that call is
        made. The result's ``reply`` leaves the narration out; its ``text``
        has everything.
        """
        try:
            async with asyncio.timeout(30):
                await self._ready.wait()
        except TimeoutError:
            raise RuntimeError(
                f"Agent {self.agent_name} not ready within 30s"
            )
        if not self._process or not self._process.stdin or not self._process.stdout:
            raise RuntimeError(f"Agent {self.agent_name} process not started")
        try:
            return await self._send_locked(content, inactivity_timeout, raw, images, steerable, on_event)
        finally:
            # A turn the CLI started on its own once this one ended waits in its output.
            self._check_unprompted()

    async def _send_locked(
        self, content: str, inactivity_timeout: float, raw: bool, images: list[Path] | None, steerable: bool,
        on_event: OnEvent | None,
    ) -> TurnResult:
        async with self._lock:
            # This turn reads whatever waits in stdout, a turn the CLI began on its own included.
            self._own_turn_told = False
            # The wait for this lock is unbounded — a queued /compact sits
            # behind a whole turn. In that window the process can be stopped and
            # replaced (restart-and-retry, /model, the reaper), and writing to a
            # terminated subprocess's stdin raises BrokenPipeError, which the
            # bot's restart-and-retry doesn't catch. Surface it as RuntimeError
            # so the queued message is retried instead of lost.
            if not self.is_alive:
                failed = await self._failed_resume()
                if failed is not None:
                    raise failed
                raise await self._ended(f"Agent {self.agent_name} process exited while this message was queued")
            if not raw:
                prefix = self._turn_header()
                if self._first_message:
                    now = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
                    prefix = f"[current time: {now}] {prefix}"
                    self._first_message = False
                content = f"{prefix} {content}"
            sid = self._session_id or "default"
            # Its echo tells this turn's output from a turn the CLI was running already (``_read_until_result``).
            # A slash command (raw) is not known to be echoed, so it is read as before.
            expect = str(uuid4()) if self._echoes and not raw else None
            msg = self._format_input(content, sid, images=images, message_uuid=expect)
            log.info(
                "send_message start (agent=%s, prompt_len=%d)",
                self.agent_name, len(content),
            )
            started = asyncio.get_event_loop().time()
            timeout = None if self.remote is not None else TURN_TIMEOUT
            self._steerable = steerable
            try:
                try:
                    self._process.stdin.write(msg.encode() + b"\n")
                    await self._process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    failed = await self._failed_resume()
                    if failed is not None:
                        raise failed from exc
                    raise await self._ended(f"Agent {self.agent_name} process closed its input: {exc!r}") from exc
                result = await _capped(
                    self._read_until_result(inactivity_timeout=inactivity_timeout, on_event=on_event, expect=expect),
                    timeout, lambda: secret_waiting(self.conversation_id),
                )
            except asyncio.TimeoutError:
                elapsed = asyncio.get_event_loop().time() - started
                log.warning(
                    "send_message overall timeout (agent=%s, elapsed=%.1fs, cap=%.0fs)",
                    self.agent_name, elapsed, timeout,
                )
                raise TurnTimedOut(
                    f"Agent {self.agent_name} did not finish its turn within {timeout}s"
                ) from None
            finally:
                self._steerable = False
                self._cancel_steer_bg_tasks()
                if self._unconsumed_steers:
                    self._unconsumed_steers.clear()
                    self._steers_changed()
            elapsed = asyncio.get_event_loop().time() - started
            log.info(
                "send_message done (agent=%s, elapsed=%.1fs, result_len=%d)",
                self.agent_name, elapsed, len(result.text),
            )
            return result

    async def _read_until_result(
        self, inactivity_timeout: float = INACTIVITY_TIMEOUT, on_event: OnEvent | None = None,
        expect: str | None = None, turn: _Turn | None = None,
    ) -> TurnResult:
        """Read stream-json events until the turn's ``result`` (``turn``, a fresh ``_Turn`` by default).

        Raises ``TurnTimedOut`` if no event arrives within
        ``inactivity_timeout`` seconds — catches the case where claude is
        alive but stuck (e.g. on a hung MCP child) and would otherwise pin
        a Discord task until the outer ``send_message`` cap fires. While a
        tool call it made has no result yet, the CLI is silent until the
        tool returns, so the limit is then ``tool_silence``.

        A steer the CLI has not consumed by the ``result`` runs as a follow-up
        turn, so reading continues through it and the replies are joined.

        With *expect*, the uuid of the message this turn sent, everything
        before that message's echo is a turn the CLI was already running on
        its own (one a resumed session had pending, or a peer message that
        came just before): each of its results, and what it wrote before
        the echo when it took the message in mid-turn, goes to
        ``on_unprompted`` and is left out of this turn.
        """
        if not self._process or not self._process.stdout:
            raise RuntimeError("Process not available")
        lines = self._stream()
        if turn is None:
            turn = _Turn(self, on_event, self._unconsumed_steers)
        before = _Turn(self) if expect is not None else None
        # The tool calls made and not answered yet, by tool use id.
        running: set[str] = set()

        while True:
            limit = max(inactivity_timeout, self.tool_silence) if running else inactivity_timeout
            try:
                line = await lines.get(limit)
            except TimeoutError:
                if running and secret_waiting(self.conversation_id):
                    continue  # a tool call waits for the user to answer a secret request (hours, not stuck)
                if local_progressing(self.conversation_id, limit):
                    continue  # a local model still working (waking, loading, reading, generating)
                waiting = f" with {len(running)} tool call(s) unanswered" if running else ""
                raise TurnTimedOut(
                    f"Agent {self.agent_name} stream silent for {limit:.0f}s{waiting} — "
                    f"{stall_cause(self.conversation_id)}"
                ) from None
            if not line:
                if lines is not self._lines:
                    raise RuntimeError(f"Agent {self.agent_name} process was replaced")
                failed = await self._failed_resume()
                if failed is not None:
                    raise failed
                raise await self._ended("Claude process ended unexpectedly")
            try:
                event = json.loads(line.decode().strip())
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            started, ended = _tool_calls(event)
            running.update(started)
            running.difference_update(ended)

            _check_error_event(event, allow_overflow=not turn.seen_tools)
            if event.get("type") == "rate_limit_event" and self.on_rate_limit is not None:
                try:
                    self.on_rate_limit(event)
                except Exception:
                    log.exception("Recording the subscription's usage failed")
            if self._resume_refused(event):
                raise ResumeFailed(f"Claude could not resume session {self._resuming}: no conversation found")

            sid = self._parse_session_id(event)
            if sid:
                self._session_id = sid
                self._initialized = True
                if self.on_tools is not None:
                    try:
                        whole, narrowed = self._listed_tools(event)
                        self.on_tools(whole, self._reported({**whole, **narrowed}), narrowed)
                    except Exception:
                        log.exception("Recording the connected servers' tools failed")

            if before is not None:
                if event.get("type") == "user" and event.get("isReplay") and event.get("uuid") == expect:
                    if before.collected:
                        self._hand_over(before.so_far())
                    before = None
                else:
                    if (done := before.feed(event)) is not None:
                        self._hand_over(done)
                        before = _Turn(self)
                    continue

            if (result := turn.feed(event)) is not None:
                # Nothing awaits between here and releasing the stream lock,
                # so no steer can slip in after this check.
                self._steerable = False
                return result

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def context_pct(self) -> float | None:
        """Percent of the context window in use as of the last completed turn.

        ``None`` until this process has finished a turn — a fresh or restarted
        process has no live context reading to report.
        """
        return self._context_pct

    @property
    def turn_model(self) -> str | None:
        """The model the last completed turn ran on (the API's id, e.g. ``claude-opus-5-5``); ``None`` before one."""
        return self._turn_model

    @property
    def is_alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def set_effort(self, effort: str) -> bool:
        """Run on *effort* from the next model call on, the running turn's included, without a restart. False when
        the CLI could not be told."""
        if not self.is_alive or not self._process.stdin:
            return False
        request = {
            "type": "control_request",
            "request_id": f"effort-{random.getrandbits(48):x}",
            "request": {"subtype": "apply_flag_settings", "settings": {"effortLevel": effort}},
        }
        try:
            self._process.stdin.write(json.dumps(request).encode() + b"\n")
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        self.effort = effort
        log.info("Effort set to %s (agent=%s)", effort, self.agent_name)
        return True

    async def interrupt(self) -> bool:
        """Ask the CLI to end the in-flight turn, keeping the process and session.

        The interrupted ``send_message`` still returns: the CLI answers with a
        ``control_response`` and then an ``error_during_execution`` result.
        Written outside ``_lock``, which the running turn holds; the turn's
        prompt is already on stdin because nothing awaits between taking the
        lock and writing it. Returns False when no turn is running.
        """
        if not self._lock.locked() or not self.is_alive or not self._process.stdin:
            return False
        request = {
            "type": "control_request",
            "request_id": f"interrupt-{random.getrandbits(48):x}",
            "request": {"subtype": "interrupt"},
        }
        try:
            self._process.stdin.write(json.dumps(request).encode() + b"\n")
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        log.info("Interrupt requested (agent=%s)", self.agent_name)
        return True

    @property
    def steers_waiting(self) -> int:
        """How many steered messages the CLI has not taken in yet. An interrupt keeps them: the CLI runs them next,
        within the same ``send_message`` (``_Turn``)."""
        return len(self._unconsumed_steers)

    def _steers_changed(self) -> None:
        if not self._unconsumed_steers:
            self._cancel_steer_bg_tasks()
        if self.on_steers is not None:
            try:
                self.on_steers()
            except Exception:
                log.exception("Reporting the waiting steers failed")

    def _cancel_steer_bg_tasks(self) -> None:
        for task in list(self._steer_bg_tasks):
            if not task.done():
                task.cancel()
        self._steer_bg_tasks.clear()

    async def _background_foreground_tasks(self) -> bool:
        """Ask the CLI to move blocking foreground tasks to the background (Ctrl+B semantics) so a steer is read."""
        if not self._steerable or not self.is_alive or not self._process or not self._process.stdin:
            return False
        request = {
            "type": "control_request",
            "request_id": f"background-{random.getrandbits(48):x}",
            "request": {"subtype": "background_tasks"},
        }
        try:
            self._process.stdin.write(json.dumps(request).encode() + b"\n")
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        log.info("Requested foreground tasks to background for steer (agent=%s, foreground=%d)",
                 self.agent_name, len(self._foreground))
        return True

    def _schedule_steer_background(self, steer_id: str) -> None:
        async def _run() -> None:
            try:
                await asyncio.sleep(STEER_BACKGROUND_GRACE_S)
                if steer_id in self._unconsumed_steers and self._steerable and self._foreground:
                    await self._background_foreground_tasks()
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("Backgrounding foreground tasks for steer failed (agent=%s)", self.agent_name)
            finally:
                self._steer_bg_tasks.discard(task)

        task = asyncio.create_task(_run())
        self._steer_bg_tasks.add(task)

    async def steer(self, content: str, on_taken: Callable[[], None] | None = None) -> bool:
        """Add a message to the running chat turn instead of queueing a turn.

        Claude Code takes a message written mid-turn in after the current tool
        call, within the same turn. When a foreground shell command or subagent
        is still blocking after ``STEER_BACKGROUND_GRACE_S``, Claub asks the CLI
        to move it to the background (``background_tasks``) so the steer is read
        while the task keeps running. One arriving after the last tool call runs
        as a follow-up turn; the replay echo of its uuid tells the reader to
        keep going, so the running ``send_message`` returns both replies.
        Written outside ``_lock``, like ``interrupt()``. Returns False when no
        steerable turn is running; the caller then queues the message.
        ``on_taken`` is called when the CLI takes the message in (that echo).
        """
        if not self._steerable or not self.is_alive or not self._process.stdin:
            return False
        steer_id = str(uuid4())
        msg = self._format_input(content, self._session_id or "default", message_uuid=steer_id)
        # Registered before the first await, so the reader cannot miss it.
        self._unconsumed_steers[steer_id] = on_taken
        self._steers_changed()
        try:
            self._process.stdin.write(msg.encode() + b"\n")
            await self._process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            self._unconsumed_steers.pop(steer_id, None)
            self._steers_changed()
            return False
        self._schedule_steer_background(steer_id)
        log.info("Steered message into running turn (agent=%s, len=%d)", self.agent_name, len(content))
        return True

    def discard_private_files(self) -> None:
        """Remove the private files this process was given (its MCP file holds granted secrets)."""
        for path in self._private_files.values():
            path.unlink(missing_ok=True)
        self._private_files.clear()
        self._discarded = True

    async def stop(self, run_hooks: bool = True) -> None:
        """Stop the process: SIGTERM, SIGKILL after 10 s, then end what read it.

        Its stdout reader, stderr drain and own-turn tasks are cancelled, not
        left to end at EOF: a grandchild still holding the pipes (a detached
        program it started) would keep them alive beside the next process."""
        async with self._lifecycle_lock:
            if self._process and self._process.returncode is None:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    log.warning("Agent %s did not end 10s after SIGTERM; killing it", self.agent_name)
                    self._process.kill()
                    try:
                        await asyncio.wait_for(self._process.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        log.error("Agent %s did not end 5s after SIGKILL", self.agent_name)
            tasks = [task for task in (self._pump_task, self._stderr_task, *self._own_tasks, *self._steer_bg_tasks)
                     if task is not None and not task.done() and task is not asyncio.current_task()]
            self._steer_bg_tasks.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._ready.clear()
            self.discard_private_files()
            if run_hooks:
                await self._run_hooks(self.on_stop_hooks, phase="on_stop")
