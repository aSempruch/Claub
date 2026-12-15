"""Agent processes, conversations and turns, the same for every front end.

The Discord connector, the debug CLI and the container test script all need an
agent process with production-matching flags; keeping construction here means
none of them depends on a chat library to get one. ``AgentRuntime`` runs the
turns themselves (a process per active conversation, in a capped pool with a
priority queue), so a chat front end only shows them.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from claude_assistant.agy_process import AgyProcess
from claude_assistant.codex_process import CodexProcess
from claude_assistant.archive import ArchiveRegistry
from claude_assistant.backends import BACKEND_AGY, BACKEND_CLAUDE, BACKEND_CODEX, backend_of
from claude_assistant.call_transcript import RECAP_HEADING, RECAP_INTRO, call_transcript
from claude_assistant.claude_process import (
    REMOTE_PERMISSION_MODE, REMOTE_PORTS, AgentProcess, AuthenticationError, BackgroundTask, ConfigurationError,
    OwnTurnFailed, Remote, ResumeFailed, TurnTimedOut, generated_config,
)
from claude_assistant.config import (
    AssistantConfig,
    HeartbeatConfig,
    resolve_heartbeat,
    resolve_voice_model,
    validate_model,
)
from claude_assistant.secret_requests import secret_env
from claude_assistant.embedded_mcp import HARNESS_SERVERS, HarnessAuth, harness_mcp_config
from claude_assistant.grants import Granted, granted, reference_env, without_stdio
from claude_assistant.health import Health
from claude_assistant.instructions import ChainTopic
from claude_assistant.idle_compaction import IDLE_S, LATEST_S, MIN_CONTEXT_PCT, Compacted, IdleConversation
from claude_assistant.layout import KEEP_WHOLE, Layout
from claude_assistant.machines import MissingMachine, host_of, reset_run_dir, run_dir
from claude_assistant.reply_summary import flatten
from claude_assistant.store import Store
from claude_assistant.store.ids import new_id
from claude_assistant.store.topics import ResolvedSettings, Topic
from claude_assistant.subscription_usage import UsageTracker
from claude_assistant.turn_events import OnEvent, TurnResult

log = logging.getLogger(__name__)

# Posted in a conversation whose process died outside a turn.
AGENT_DIED = "Agent `{name}` stopped unexpectedly in this conversation. Send a message here to restart it."
# Reply markers that steer posting; the archive keeps only what was said.
_REPLY_MARKERS = ("[NO_POST]", "[SILENCE]")


class Cleared(Exception):
    """The agent was reset with /clear after this message arrived."""


class Stopped(Cleared):
    """Stop ended the conversation's turns, this one before it ran or by killing its process."""


# Turn kinds that are a person's message: one reopens a closed conversation.
_MESSAGE_KINDS = ("chat", "quick", "voice")
# Turns that continue on their own after the usage limit stopped them (``on_limited``): the user's typed ones and
# scheduled ones (a continuation's turn is ``schedule``). Not a call, a heartbeat or a memory tidy-up.
_LIMIT_KINDS = ("chat", "quick", "schedule")


# How long Stop waits for an interrupted turn to end before it kills the conversation's process.
STOP_GRACE_S = 10


# Queue priorities, highest first: any user message (and a voice debrief),
# then schedule firings and heartbeats, then tidy-ups and idle compaction.
PRIORITIES = ("chat", "scheduled", "background")
_PRIORITY_RANK = {priority: rank for rank, priority in enumerate(PRIORITIES)}


# How often the idle reaper looks for processes past their idle deadline.
REAP_INTERVAL_S = 30

# How many of an agent's conversations ``last_active`` remembers (the most recent; live ones always).
ACTIVITY_KEPT = 32

# A prepared agent (``AgentRuntime.prepare``): how long it waits for its topic's next conversation before it is
# stopped (the idle reaper's next pass after that), and how many may wait at once.
PREPARED_TTL_S = 120
MAX_PREPARED = 2


def _when(ts: float, now: float | None = None) -> str:
    """*ts* as a clock time ("6:01 PM"), with the weekday when it is not today."""
    at, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(time.time() if now is None else now)
    clock = at.strftime("%I:%M %p").lstrip("0")
    return clock if at.date() == today.date() else f"{at.strftime('%A')} {clock}"


def _joined(text: str, note: str) -> str:
    return f"{text}\n\n{note}" if text else note


def priority_for(kind: str | None) -> str:
    """A turn's queue priority from its kind."""
    if kind in ("schedule", "heartbeat"):
        return "scheduled"
    if kind == "memory":
        return "background"
    return "chat"


@dataclass(frozen=True)
class LiveProcess:
    """A live conversation process, as ``/status`` shows it."""

    conversation: str
    agent: str
    busy: bool
    since: float  # time.monotonic() of the running turn's start, or of the last turn's end
    background: int = 0  # its live background tasks


@dataclass(eq=False)
class _Slot:
    """One conversation's place in the pool: its process (None while it starts)."""

    conv: str
    agent: str
    process: AgentProcess | None = None
    # The priority of the turn holding the slot now; None while idle.
    running: str | None = None
    last_activity: float = 0.0  # time.monotonic()
    idle_deadline: float | None = None
    # The stop of the process this slot was made by evicting; the new process waits for it.
    after: asyncio.Task | None = None
    # Set when the turn holding the slot gives it back.
    turn_done: asyncio.Event | None = None
    # Stop killed the process under its turn: the turn ends as stopped, not retried.
    stopped: bool = False
    # /clear dropped it under its turn: the turn ends as cleared.
    cleared: bool = False
    # What its process was started with (``AgentRuntime.fingerprint``); None for one placed by hand.
    fingerprint: tuple | None = None


@dataclass(eq=False)
class _Prepared:
    """A process started for a topic's next conversation before it exists (``AgentRuntime.prepare``)."""

    conv: str  # the id reserved for that conversation, its slot's key
    agent: str
    topic_id: str
    at: float  # time.monotonic() of the prepare
    expires_at: float  # time.time() it is stopped after, unless adopted or renewed


class Labels:
    """A live view of ``AgentRuntime.labels()``: ``in``, iteration and ``len`` read it each time."""

    def __init__(self, labels: Callable[[], list[str]]) -> None:
        self._labels = labels

    def __contains__(self, name: object) -> bool:
        return name in self._labels()

    def __iter__(self):
        return iter(self._labels())

    def __len__(self) -> int:
        return len(self._labels())


@dataclass(eq=False)
class _Waiter:
    conv: str
    agent: str
    priority: str
    seq: int
    future: asyncio.Future


def resolve_model(
    config: AssistantConfig, settings: ResolvedSettings | None, override: str | None
) -> str | None:
    """Model a process runs with: conversation override → /model channel default → topic's → global.

    Single source of truth, shared by process construction and the live-process
    comparison in ``_process_for``. If those two resolutions drifted, a
    ``/model`` change could silently never trigger a restart (or trigger one on
    every message), so they must not be computed independently.
    """
    return validate_model(
        override or (settings.channel_model if settings else None) or (settings.model if settings else None)
        or config.model
    )


_VARIANT_SUFFIX = re.compile(r"\[.*]$")
_CLAUDE_EFFORT_WORDS = frozenset({"low", "medium", "high", "xhigh", "max"})


def model_default_effort(model: str | None, model_efforts: Mapping[str, str] | None) -> str | None:
    """Look up a per-model default effort level for *model*.

    Checks exact match first, then strips any ``[variant]`` suffix (e.g. ``opus[1m]``), and
    for bare ``claude-<family>-...`` ids also falls back to the CLI family alias (``opus``,
    ``sonnet``, ``haiku``, ``fable``) so a rule on ``opus`` covers ``claude-opus-5-5`` too.
    """
    if not model or not model_efforts:
        return None
    if model in model_efforts:
        return model_efforts[model]
    base = _VARIANT_SUFFIX.sub("", model)
    if base in model_efforts:
        return model_efforts[base]
    if base.startswith("claude-"):
        parts = [p for p in base.split("-")[1:] if not (len(p) == 8 and p.isdigit())]
        if len(parts) > 1 and parts[-1] in _CLAUDE_EFFORT_WORDS:
            parts = parts[:-1]
        words = [p for p in parts if p and not p.isdigit()]
        if len(words) == 1 and words[0] in model_efforts:
            return model_efforts[words[0]]
    return None


def resolve_effort(
    config: AssistantConfig,
    settings: ResolvedSettings | None,
    model: str | None,
    *,
    model_override: str | None = None,
    effort_override: str | None = None,
    model_efforts: Mapping[str, str] | None = None,
) -> str | None:
    """Effort level a process runs with (single source of truth for build and fingerprint):

    1. Conversation's own ``effort_override``
    2. Per-model default when the conversation overrode the model (beats the topic's own model's effort)
    3. Topic's own/inherited ``effort``
    4. Per-model default for the effective model (beats the instance's global default)
    5. Instance default (``config.effort``)
    """
    if effort_override:
        return effort_override
    per_model = model_default_effort(model, model_efforts)
    if model_override and per_model:
        return per_model
    if settings and settings.effort:
        return settings.effort
    if per_model:
        return per_model
    return config.effort


def disallowed_skills(config: AssistantConfig, settings: ResolvedSettings | None, all_skills: list[str]) -> list[str]:
    """The global skills a topic may not use: all but the instance's and its (inherited) ``skills``."""
    allowed = set(config.allowed_skills) | set((settings.skills if settings else None) or [])
    return [s for s in all_skills if s not in allowed]


def build_agent_process(
    *,
    name: str,
    workspace: Path,
    config: AssistantConfig,
    mcp_configs: list[Path],
    disallowed_skills: list[str],
    model_override: str | None = None,
    debug: bool = False,
    config_dir: Path | None = None,
    hooks_enabled: bool = True,
    effort_override: str | None = None,
    model_efforts: Mapping[str, str] | None = None,
    default_compaction: bool = False,
    conversation_id: str | None = None,
    topic_id: str | None = None,
    harness_mcp: dict | None = None,
    settings: ResolvedSettings | None = None,
    granted: Granted | None = None,
    topic_chain: list[ChainTopic] | None = None,
    layout_env: dict[str, str] | None = None,
    keep_whole: bool = False,
    call_context: str = "",
    on_tools: Callable[..., None] | None = None,
    read_roots: Sequence[Path] = (),
    cwd: Path | None = None,
    add_dirs: Sequence[Path] = (),
    remote: Remote | None = None,
    on_rate_limit: Callable[[dict], None] | None = None,
) -> AgentProcess:
    """Build an AgentProcess with production-matching flags.

    Used by both the Discord bot's normal startup path and the debug CLI so
    the command construction stays in one place. ``default_compaction`` skips
    the configured ``compact_pct`` so the CLI's own threshold applies.
    *conversation_id* and *topic_id* name the process's
    conversation (``CLAUB_CONVERSATION_ID``, ``CLAUB_TOPIC_ID``), and
    *harness_mcp* is its harness servers' MCP config (``harness_mcp_config``).
    *settings* are its topic's resolved settings (model, effort), and
    *granted* the connections they give it (``grants.granted``): only those
    servers, their allow rules and their tool rules reach the process.
    *call_context* (a voice copy's) follows its instructions in the appended
    system prompt (``call_transcript``). *on_tools* is told the granted
    servers' tools when the CLI lists them. The CLI runs in *cwd* (default
    the workspace) with *add_dirs*, its chain topics' folders, as further
    working directories. *config_dir* always reaches the process; whether
    it is Claub's generated config or sits beside the user's own
    (``generated_config``) decides the process's ``host_config``. A *remote*
    process (a remote topic's) runs on its machine's own config, in
    ``REMOTE_PERMISSION_MODE``, whatever the instance's.
    """
    model = resolve_model(config, settings, model_override)
    effort = resolve_effort(
        config, settings, model,
        model_override=model_override, effort_override=effort_override, model_efforts=model_efforts,
    )
    compact_pct = None if default_compaction else (
        (settings.compact_pct if settings else None) or config.compact_pct)
    process_cls = {BACKEND_AGY: AgyProcess, BACKEND_CODEX: CodexProcess}.get(backend_of(model), AgentProcess)
    return process_cls(
        config_dir=config_dir,
        host_config=remote is not None or not generated_config(config_dir),
        remote=remote,
        workspace=workspace,
        cwd=cwd,
        add_dirs=add_dirs,
        permission_mode=REMOTE_PERMISSION_MODE if remote is not None else config.permission_mode,
        mcp_configs=mcp_configs,
        agent_name=name,
        allowed_tools_additional=granted.allowed_tools if granted else [],
        disallowed_tools=granted.denied_tools if granted else [],
        granted_mcp={"mcpServers": granted.servers} if granted and granted.servers else None,
        mcp_servers_allowed=granted.allowed_servers if granted else None,
        mcp_servers_narrowed=granted.narrowed if granted else frozenset(),
        pass_env=config.pass_env,
        browser_profile=(settings.browser_profile if settings else None) or name,
        # The prompt's topic chain and the per-turn header, from the top-level topic down.
        topic_chain=topic_chain,
        model=model,
        disallowed_skills=disallowed_skills,
        effort=effort,
        compact_pct=compact_pct,
        debug=debug,
        on_start_hooks=list(config.on_start) if hooks_enabled else [],
        on_stop_hooks=list(config.on_stop) if hooks_enabled else [],
        conversation_id=conversation_id,
        topic_id=topic_id,
        harness_mcp=harness_mcp,
        layout_env=layout_env,
        keep_whole=keep_whole,
        call_context=call_context,
        on_tools=on_tools,
        read_roots=read_roots,
        on_rate_limit=on_rate_limit,
    )


class AgentRuntime:
    """The conversation processes, the conversations they run and the turns in them.

    A conversation (its core id in the store, ``c_…``, whatever front end
    hosts it) runs in a process of its own, started on demand and stopped
    when idle. At most ``config.max_processes`` processes live at once,
    running or idle (a voice call has its own slot, outside the pool). A
    conversation's turns run one at a time on its lock. A turn for a
    conversation without a process needs a slot: a free one, else the least
    recently used idle process is stopped for it; when every process is
    mid-turn it waits in a queue, ``chat`` before ``scheduled`` before
    ``background``, first come first served within one, with at most one
    ``background`` turn running at a time. Connectors find their
    conversations through its connector links.
    """

    def __init__(
        self,
        *,
        config: AssistantConfig,
        store: Store,
        layout: Layout,
        config_dir: Path | None,
        mcp_config: Path | None,
        all_skills: list[str],
        process_factory: Callable[..., AgentProcess] | None = None,
    ) -> None:
        """*layout* says where the instance's files are.

        *process_factory* (the conformance server, tests) builds every process in place of the CLI:
        ``factory(agent, conv, voice=, debug=, call_context=)``.
        """
        self.config = config
        self.layout = layout
        # Topics, conversations and their sessions.
        self.store = store
        self.config_dir = config_dir
        # The machines whose run folder this runtime has reset (``_machine_run_dir``).
        self._machine_runs: set[str] = set()
        self.mcp_config = mcp_config
        self.all_skills = all_skills
        self.process_factory = process_factory
        # Every conversation, searchable by its agent through the memory MCP.
        self.archives = ArchiveRegistry(store)
        # ``labels()`` as a live container, for the servers and loops that check a caller's name.
        self.known = Labels(self.labels)

        # Process starts, idle compactions and archive writes report here
        # (``ClaubCore`` replaces it with its own).
        self.health = Health()
        # The embedded MCP server's port, for the harness entries (``ClaubCore`` sets its own).
        self.mcp_port = int(os.environ.get("CLAUB_MCP_PORT") or 9400)
        # The hosted pages (``pages.PageHost``), set by the app connector that serves them; None elsewhere.
        # With it, processes get the ``pages`` harness server and a voice copy is told which pages are open.
        self.pages: Any = None
        # The subscription's usage as the processes report it (``subscription_usage``), in data/usage.json.
        self.usage = UsageTracker(layout.data_dir / "usage.json")
        self.max_processes = config.max_processes
        # Told (conversation, the limit's reset or None) when the usage limit stops a turn of a ``_LIMIT_KINDS`` kind;
        # returns when the conversation continues (``ClaubCore.continue_after_limit``), or None for not at all.
        self.on_limited: Callable[[str, float | None], float | None] | None = None
        # Conversation -> its process slot (live, starting, or idle).
        self._slots: dict[str, _Slot] = {}
        # Held for a whole turn, so a conversation's turns run one at a time
        # and nothing stops its process under a running turn (``_holding``),
        # and how many turns hold or wait for each: an unused one is forgotten
        # once its conversation has no slot (``_prune``).
        self._conv_locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        # Turns waiting for a slot (or for the background sub-cap).
        self._waiting: list[_Waiter] = []
        self._seq = itertools.count()
        # Stops in progress, by conversation: a new process for it waits, so
        # one session never has two processes.
        self._stopping: dict[str, asyncio.Task] = {}
        # Set once Claub stops (``stop_all``): processes that end then leave their stored background tasks in place.
        self._stopping_all = False
        # Conversation -> (agent, monotonic time of its last turn start or end); per agent the ``ACTIVITY_KEPT`` most
        # recent and the live ones.
        self._activity: dict[str, tuple[str, float]] = {}
        # Conversation -> how often Stop ended its turns; a turn that arrived before a stop is dropped. Forgotten with
        # its lock.
        self._stop_counts: dict[str, int] = {}
        # The runs of turns the processes began on their own (``_own_turn``).
        self._own_turns: set[asyncio.Task] = set()
        # Told (browser profile, conversation) when a turn ends and when a
        # process stops, so the browser bridge frees the conversation's lease
        # on that profile (``ClaubCore``).
        self.on_released: Callable[[str, str], None] | None = None
        # Told (agent, conversation, the reply's text, its message id) for each turn a conversation's process ran on
        # its own (``AgentProcess.on_unprompted``: a message from another Claude Code session), so its conversation
        # shows it (``ClaubCore``).
        self.on_unprompted: Callable[[str, str, str, int | None], Awaitable[None]] | None = None
        # Given (agent, conversation, its ``turns`` id) as such a turn starts, it returns a context that yields the
        # turn's event consumer and is left as the turn ends, before its reply is posted: so the conversation's
        # clients see it run live like a turn they sent (``ClaubCore.showing_turn``).
        self.showing_own_turn: Callable[
            [str, str, int | None], contextlib.AbstractAsyncContextManager[OnEvent | None]] | None = None
        # Each conversation's state when its last turn ended (Claude only).
        self._idle_convs: dict[str, IdleConversation] = {}
        # Per-model default effort levels (``ClaubCore.model_efforts``).
        self.model_efforts: Callable[[], Mapping[str, str]] = lambda: {}
        # The remote ports (``REMOTE_PORTS``) of remote processes, by port: the process holding it (None while it
        # is being built). A port is free again once its process no longer holds it (``holds_remote_port``).
        self._remote_ports: dict[int, AgentProcess | None] = {}
        # The prepared agents, by topic (``prepare``), and their starts in progress.
        self._prepared: dict[str, _Prepared] = {}
        self._preparing: set[asyncio.Task] = set()

    # --- Agent definitions ---

    def labels(self) -> list[str]:
        """The names this instance's processes answer to (the harness's callers).

        The open top-level topics' labels (the root takes no conversations).
        A topic made while the bot runs is one at once.
        """
        return [t.agent for t in self.store.topics.top_level() if t.agent]

    def settings_for(self, agent: str, conv: str | None = None) -> ResolvedSettings | None:
        """The resolved settings of conversation *conv*'s topic, else of the agent's top-level topic."""
        topic_id = None
        if conv is not None:
            conversation = self.store.conversations.get(conv)
            topic_id = conversation.topic_id if conversation else self._prepared_topic(conv)
        if topic_id is None:
            topic = self.store.topics.by_agent(agent)
            topic_id = topic.id if topic else None
        return self.store.topics.resolve(topic_id) if topic_id else None

    def server_names(self, agent: str) -> list[str]:
        """The connections a topic can be granted: the instance's, then the user's own the CLI reported
        (``Topics.reported``; none on generated config, where ``--strict-mcp-config`` loads no others)."""
        defined = list(self.connections(agent))
        return defined + sorted(self.reported_servers(defined))

    def reported_servers(self, defined: Iterable[str]) -> frozenset[str]:
        """The user's own servers: those reported, but any of the instance's and the harness's."""
        return self.store.topics.reported() - set(defined) - set(HARNESS_SERVERS)

    def start_dir(self, agent: str, conv: str) -> Path:
        """Where conversation *conv*'s process runs: the first of its session's directory (a resume must run
        where the session was made: Claude Code keeps sessions per directory), the conversation's own
        ``start_dir``, its topic's, ``runtime.default_dir`` and the workspace (a machine's topic: its own folder,
        as the workspace is read-only there).

        A directory that is not there raises ``ConfigurationError``, which fails the turn and keeps the session. A
        machine topic's is on its machine and is not checked here: a missing one fails the ssh command, whose error
        the turn shows.
        """
        session = self.store.sessions.current(conv)
        conversation = self.store.conversations.get(conv)
        settings = self.settings_for(agent, conv)
        machine = settings.machine if settings else None
        chosen = next((d for d in (
            session.cwd if session else None,
            conversation.start_dir if conversation else None,
            settings.start_dir if settings else None,
            None if machine else self.config.default_dir,
        ) if d), None)
        if chosen:
            path = Path(chosen)
        elif machine and settings.topic.folder:
            path = self.layout.folder_path(settings.topic.id)
        else:
            path = self.layout.workspace_dir
        if not machine and not path.is_dir():
            raise ConfigurationError(f"The starting directory {path} does not exist")
        return path

    def machine_host(self, settings: ResolvedSettings | None) -> str | None:
        """The SSH host a topic with *settings* runs on: its machine's (``claub.yaml`` ``machines``), None for an
        agent's. A machine no longer configured raises ``ConfigurationError``, which fails the turn naming it."""
        try:
            return host_of(self.config.machines, settings.machine if settings else None)
        except MissingMachine as exc:
            raise ConfigurationError(str(exc)) from None

    def conversation_topic(self, agent: str, conv: str | None) -> Topic:
        """The topic conversation *conv* belongs to; the agent's top-level topic when the store has no such one."""
        conversation = self.store.conversations.get(conv) if conv else None
        topic_id = conversation.topic_id if conversation else self._prepared_topic(conv)
        topic = self.store.topics.get(topic_id) if topic_id else None
        return topic or self.store.topics.by_agent(agent) or self.store.topics.root()

    def topic_folder(self, agent: str, topic: Topic) -> Path:
        """Where a topic's files are (``Layout.folder_path``)."""
        return self.layout.folder_path(topic.id)

    def display_name(self, agent: str) -> str | None:
        """The name the agent's replies carry: its top-level topic's title, unless that is just the agent's name."""
        topic = self.store.topics.by_agent(agent)
        return topic.title if topic is not None and topic.title != agent else None

    def avatar_url(self, agent: str) -> str | None:
        topic = self.store.topics.by_agent(agent)
        return topic.settings.get("avatar") if topic is not None else None

    def channel_of(self, agent: str, connector: str = "discord") -> str | None:
        """What *connector* calls the agent's top-level topic (its Discord channel), if anything."""
        topic = self.store.topics.by_agent(agent)
        return self.store.topics.external_id(topic.id, connector) if topic is not None else None

    def agent_by_link(self, connector: str, external_id: str) -> str | None:
        """The agent whose topic *connector* calls *external_id* (a Discord channel)."""
        topic = self.store.topics.by_link(connector, external_id)
        return self.store.topics.agent_of(topic.id) if topic is not None else None

    def browser_profile(self, agent: str, settings: ResolvedSettings | None) -> str:
        """The browser profile a process uses: its topic's (inherited), else the agent's name."""
        return (settings.browser_profile if settings else None) or agent

    def heartbeat_config(self, agent: str) -> HeartbeatConfig:
        return resolve_heartbeat(self.config, self.settings_for(agent))

    def agent_descriptions(self) -> dict[str, str]:
        """Each label's description (the message router reads it): its topic's ``description`` setting."""
        out: dict[str, str] = {}
        for name in self.labels():
            settings = self.settings_for(name)
            if settings is not None and settings.description is not None:
                out[name] = settings.description
        return out

    @functools.cached_property
    def harness_auth(self) -> HarnessAuth:
        """The instance key in ``data/`` that each process's harness token derives from (made at first use).

        From disk, not memory: the bot's MCP app and the debug CLI, a separate
        process on the same instance, make and check the same tokens.
        """
        return HarnessAuth.load_or_create(self.layout.data_dir)

    @property
    def generated(self) -> bool:
        """Whether processes run on Claub's generated Claude Code config (``claude_process.generated_config``); on
        the user's own (``runtime.claude_config: host``) Claub passes no settings or environment of its own."""
        return generated_config(self.config_dir)

    def authentication_message(self, backend: str | None = None) -> str:
        if backend == BACKEND_AGY:
            return ("Antigravity (Gemini) rejected this server's credentials (`agy acp --login` on the server). "
                    "Renew them and retry.")
        if backend == BACKEND_CODEX:
            return ("Codex rejected the machine's credentials (`codex login status` there says which; "
                    "`codex login --device-auth` signs in again). Renew them and retry.")
        return ("Claude rejected this server's credentials (`claude auth status` on the server says which). "
                "Renew them and restart Claub.")

    # --- Process lifecycle ---

    def build_process(
        self, agent: str, conv: str, *, voice: bool = False, debug: bool = False, recap: bool = False,
    ) -> AgentProcess:
        """The one way a process is built: for conversation *conv* of *agent*, from its topic's settings.

        The pool's processes, a voice call's copy (*voice*: its own model,
        medium effort, no session kept, no lifecycle hooks, and the
        conversation as the user saw it after its instructions) and the debug
        CLI's (*debug*: no session kept, no hooks) all come from here. With
        *recap* (its session could not be resumed) a pool process starts
        fresh with the conversation as the user saw it after its instructions.
        """
        call_context = ""
        if recap:
            call_context = call_transcript(self.store.messages, conv, agent, heading=RECAP_HEADING, intro=RECAP_INTRO)
        elif voice:
            open_pages = self.pages.open_now(agent) if self.pages is not None else ""
            call_context = "\n\n".join(p for p in (call_transcript(self.store.messages, conv, agent), open_pages) if p)
        if self.process_factory is not None:
            return self.process_factory(agent, conv, voice=voice, debug=debug, call_context=call_context)
        settings = self.settings_for(agent, conv)
        workspace = self.layout.workspace_dir
        # From the top-level topic down: the root is only the container, with no files.
        chain = settings.chain[1:] if settings else ()
        machine = settings.machine if settings else None
        topic_chain = [ChainTopic(t.title, t.folder, top_level=t.parent_id == settings.chain[0].id, machine=machine)
                       for t in chain] or None
        for topic in topic_chain or ():
            topic.dir(workspace).mkdir(parents=True, exist_ok=True)
        # Its attachments folder, made now: a process on the user's config reads it only as an --add-dir it had
        # at its start, and an attachment may arrive while it runs.
        (self.layout.attachments_dir / agent).mkdir(parents=True, exist_ok=True)
        quiet = voice or debug
        host = self.machine_host(settings)
        if host and not self.layout.ssh_config.is_file():
            raise ConfigurationError(
                f"This topic runs on the machine {machine!r} ({host}), but {self.layout.ssh_config} (its ssh config) "
                "is missing")
        cwd = self.start_dir(agent, conv)
        port = self._take_remote_port() if host else None
        try:
            process = self._build(agent, conv, settings, workspace, topic_chain, call_context, cwd=cwd,
                                  voice=voice, quiet=quiet, host=host, port=port)
        except BaseException:
            if port is not None:
                del self._remote_ports[port]
            raise
        if port is not None:
            self._remote_ports[port] = process
        return process

    def _take_remote_port(self) -> int:
        """The lowest remote port no remote process holds, reserved for one being built."""
        for port, holder in list(self._remote_ports.items()):
            if holder is not None and not holder.holds_remote_port:
                del self._remote_ports[port]
        port = next((p for p in REMOTE_PORTS if p not in self._remote_ports), None)
        if port is None:
            raise ConfigurationError(f"Every remote port ({REMOTE_PORTS.start}-{REMOTE_PORTS.stop - 1}) is in use")
        self._remote_ports[port] = None
        return port

    def _learn_given_tools(self, whole: dict[str, list[str]], reported: frozenset[str],
                           narrowed: dict[str, list[str]]) -> None:
        """A remote process's ``on_tools`` on an instance on generated config: only the servers Claub gave it are
        learnt. Its machine's own servers are no user's own of this instance (``Topics.reported``), whose processes
        load none (``--strict-mcp-config``), so they must not become grant entries or deny rules of its topics."""
        self.store.topics.learn_tools({s: t for s, t in whole.items() if s not in reported}, (),
                                      {s: t for s, t in narrowed.items() if s not in reported})

    def _machine_run_dir(self, machine: str) -> Path:
        """*machine*'s run folder (``machines.run_dir``), emptied and given the skills at its first use in this run,
        before any process of it starts."""
        if machine not in self._machine_runs:
            reset_run_dir(self.config_dir, machine)
            self._machine_runs.add(machine)
        return run_dir(self.config_dir, machine)

    def _build(
        self, agent: str, conv: str, settings: ResolvedSettings | None, workspace: Path,
        topic_chain: list[ChainTopic] | None, call_context: str, *, cwd: Path, voice: bool, quiet: bool,
        host: str | None, port: int | None,
    ) -> AgentProcess:
        identity = self._identity(agent, conv, settings, port=port)
        given = self.granted(agent, settings, identity)
        remote, read_roots, on_tools = None, self.layout.read_roots(agent), self.store.topics.learn_tools
        config_dir = self.config_dir
        if host is not None and port is not None:
            remote = Remote(host, self.layout.ssh_config, port, self.mcp_port)
            # Its private files and skills go to its machine's own run folder, all the machine sees of Claub's.
            config_dir = self._machine_run_dir(settings.machine)
            # The bot's stdio servers run commands and paths of this machine: a remote process has none of them.
            given, skipped = without_stdio(given)
            if skipped:
                log.info("Remote %s for %s (%s): not passing its stdio servers %s", host, agent, conv,
                         ", ".join(skipped))
            # Only its attachments are mounted there; the browser's output stays here.
            read_roots = [self.layout.attachments_dir / agent]
            if self.generated:
                on_tools = self._learn_given_tools
        return build_agent_process(
            name=agent,
            workspace=workspace,
            config=self.config,
            config_dir=config_dir,
            remote=remote,
            mcp_configs=[],
            granted=given,
            disallowed_skills=disallowed_skills(self.config, settings, self.all_skills),
            model_override=(resolve_voice_model(
                                self.config, settings, self.conversation_voice_model(conv),
                                backend=backend_of(self.effective_model(agent, conv)),
                            ) if voice
                            else self.conversation_model(conv)),
            debug=quiet,
            hooks_enabled=not quiet,
            # A voice copy answers fast.
            effort_override="medium" if voice else self.conversation_effort(conv),
            model_efforts=self.model_efforts(),
            default_compaction=voice,
            settings=settings,
            topic_chain=topic_chain,
            keep_whole=self.layout.caps == KEEP_WHOLE,
            call_context=call_context,
            on_tools=on_tools,
            read_roots=read_roots,
            # Its chain topics' folders, from the top-level topic down: its notes, TOPIC.md and skills,
            # wherever it starts.
            cwd=cwd,
            add_dirs=[topic.dir(workspace) for topic in topic_chain or ()],
            # Every process reports, remote ones too: Alan's remote machine (the playground) runs on the same
            # subscription (2026-11-28; its windows matched the instance's), and most of his turns run there.
            on_rate_limit=self.usage.observe,
            **identity,
        )

    def connections(self, agent: str) -> dict[str, dict]:
        """The MCP servers a topic can be granted: the instance's."""
        if self.mcp_config is None:
            return {}
        try:
            return dict(json.loads(self.mcp_config.read_text()).get("mcpServers", {}))
        except (OSError, ValueError):
            log.exception("Could not read the MCP config %s", self.mcp_config)
            return {}

    def granted(self, agent: str, settings: ResolvedSettings | None, identity: dict) -> Granted:
        """What the topic's grants give a process of *agent*, with its servers' references filled in."""
        ids = {
            "CLAUB_AGENT_NAME": agent,
            "CLAUB_CONVERSATION_ID": identity.get("conversation_id"),
            "CLAUB_TOPIC_ID": identity.get("topic_id"),
            "CLAUB_BROWSER_PROFILE": self.browser_profile(agent, settings),
            **(identity.get("layout_env") or {}),
        }
        definitions = self.connections(agent)
        return granted(definitions, settings.grants if settings else None, reference_env(ids), ids,
                       known=self.store.topics.known_tools(), reported=self.reported_servers(definitions))

    async def _start_agent(self, name: str, conv: str, *, recap: bool = False) -> AgentProcess:
        """Start a process for conversation *conv* of agent *name*, resuming its session (*recap*: ``build_process``).

        When the conversation's model switched to a different backend than the stored session
        (e.g. Claude ↔ Gemini), the old backend's session id cannot be resumed: clear it and
        start the new backend with a transcript recap instead.
        """
        stored = self.store.sessions.current(conv)
        wanted_backend = backend_of(self.effective_model(name, conv))
        session_id = stored.session_id if stored else None
        if stored is not None and stored.backend != wanted_backend:
            log.info(
                "Conversation %s (%s) switched backend (%s → %s); starting fresh with a recap",
                conv, name, stored.backend, wanted_backend,
            )
            self.store.sessions.clear(conv)
            session_id = None
            recap = True
        process = self.build_process(name, conv, recap=recap)
        try:
            await self._start_or_retry(process, name, conv, session_id)
        except Exception as exc:
            self.health.fail(f"process_start:{name}", f"{type(exc).__name__}: {exc}")
            discard = getattr(process, "discard_private_files", None)
            if callable(discard):
                discard()
            raise
        self.health.ok(f"process_start:{name}")
        return process

    async def _start_or_retry(
        self, process: AgentProcess, name: str, conv: str, session_id: str | None,
    ) -> None:
        """Start *process*; after a failure, once more the same way.

        ``start`` fails only while it builds the command or spawns the CLI (an
        ``OSError``, a file it could not write), before the CLI has read its
        model or session: neither is to blame, so neither is dropped. A session
        that cannot be resumed shows at the first turn (``ResumeFailed``), and a
        model the CLI refuses in that turn's reply.
        """
        try:
            await process.start(session_id)
        except (AuthenticationError, ConfigurationError):
            raise
        except Exception:
            log.exception("Failed to start agent %s in %s; trying once more", name, conv)
            await process.start(session_id)

    async def _process_for(self, slot: _Slot) -> AgentProcess:
        """The live process of *slot*'s conversation, started (or restarted) as needed.

        The caller holds the conversation's lock and the slot. A ``/model``
        or settings change is applied here rather than at command time: the
        model is a process-start flag, so the process is restarted once its
        current turn drains.
        """
        await self._settled(slot)
        process = slot.process
        if process is not None and process.is_alive:
            wanted = self.effective_model(slot.agent, slot.conv)
            fingerprint = self.fingerprint(slot.agent, slot.conv)
            if process.model == wanted and slot.fingerprint in (None, fingerprint):
                return process
            log.info(
                "Settings for %s in %s changed (model %s → %s; %s → %s), restarting once the current turn drains",
                slot.agent, slot.conv, process.model, wanted, slot.fingerprint, fingerprint,
            )
            await process.wait_until_idle()
            await process.stop()
        slot.process = None
        return await self._start_into(slot)

    def _check_ours(self, slot: _Slot) -> None:
        """Raise unless *slot* is still the pool's slot for its conversation and was not stopped or cleared."""
        if slot.cleared:
            raise Cleared()
        if slot.stopped or self._slots.get(slot.conv) is not slot:
            raise Stopped()

    async def _start_into(self, slot: _Slot, *, recap: bool = False) -> AgentProcess:
        """Start a process for *slot*'s conversation and give it the slot.

        A /clear or Stop can drop the slot while the CLI starts (seconds).
        The slot is checked before the start, so the session read is the
        current one, and again after: a process for a dropped slot is
        stopped at once, never left running outside the pool.
        """
        self._check_ours(slot)
        fingerprint = self.fingerprint(slot.agent, slot.conv)
        process = await self._start_agent(slot.agent, slot.conv, recap=recap)
        try:
            self._check_ours(slot)
        except Cleared:
            log.info("The process started for %s is no longer wanted; stopping it", slot.conv)
            await process.stop()
            raise
        slot.process = process
        slot.fingerprint = fingerprint
        process.on_unprompted = functools.partial(self._unprompted, slot.agent, slot.conv)
        process.on_turn_begun = functools.partial(self._own_turn_begun, slot, process)
        process.on_background = functools.partial(self._background_changed, slot)
        return process

    def _background_changed(self, slot: _Slot, tasks: list[BackgroundTask]) -> None:
        """*slot*'s process reports its live background tasks: store them for the clients; once the last ends, its
        idle time counts from now, so the reaper gives it a full threshold to be used again.

        A process stopped after leaving the pool (evicted, restarted, cleared) still clears what it stored, unless
        the conversation's new process already reports tasks of its own.
        """
        if self._stopping_all:
            return
        current = self._slots.get(slot.conv)
        if current is not slot and (tasks or (current is not None and current.process is not None
                                              and current.process.background)):
            return
        try:
            self.store.conversations.set_background(slot.conv, [asdict(task) for task in tasks])
        except Exception:
            log.exception("Could not store the background tasks of %s", slot.conv)
        if current is slot and not tasks and slot.running is None and slot.process is not None:
            slot.last_activity = time.monotonic()
            slot.idle_deadline = slot.last_activity + slot.process.reap_threshold

    async def _unprompted(self, agent: str, conv: str, result: TurnResult, turn: int | None = None) -> None:
        """A turn *conv*'s process ran on its own ended: record its reply and have the conversation show it."""
        log.info("Conversation %s (%s) ran a turn on its own", conv, agent)
        self._touch(agent, conv)
        message = self.record(agent, conv, "chat", "assistant", result.said, turn_id=turn)
        if self.on_unprompted is not None:
            await self.on_unprompted(agent, conv, result.text, message)

    def _own_turn_begun(self, slot: _Slot, process: AgentProcess) -> None:
        """*process* began a turn on its own (``AgentProcess.on_turn_begun``): run it as a turn of its conversation."""
        if self._slots.get(slot.conv) is slot and slot.running is None:
            slot.idle_deadline = None  # not reaped before its turn takes the slot
        task = asyncio.create_task(self._own_turn(slot, process))
        self._own_turns.add(task)
        task.add_done_callback(self._own_turns.discard)

    async def _own_turn(self, slot: _Slot, process: AgentProcess) -> None:
        """Read the turn *slot*'s *process* began on its own (a background task's notification, another Claude Code
        session's message) as a turn of the conversation.

        It takes the conversation's lock and slot like a turn Claub sent, so the
        conversation shows as running, Stop interrupts it (or kills its process),
        a message meanwhile waits behind it, and its end restarts the idle clock,
        keeps its session and context reading. It is logged in ``turns`` (kind
        ``own``) and shown live through ``showing_own_turn``, like a sent turn. Its
        reply, or what it wrote before its process ended, is recorded and posted
        (``_unprompted``); after a timeout its process is stopped, its rest unread.
        A turn Claub sent may have read it first (``_read_until_result``); then
        there is nothing left to run.
        """
        agent, conv = slot.agent, slot.conv
        result: TurnResult | None = None
        turn: int | None = None
        async with self._holding(conv):
            if self._slots.get(conv) is not slot or slot.process is not process or not process.own_turn_waiting:
                if self._slots.get(conv) is slot and slot.running is None and slot.process is not None:
                    slot.idle_deadline = slot.last_activity + slot.process.reap_threshold
                return
            generation = self.clear_count(conv)
            # Logged before the conversation shows as running, so its clients see this turn's id with that.
            turn = self._turn_logged(conv, "own")
            if turn is not None:
                self._store_quietly(self.store.turns.start, turn)
            self._grant(slot, "chat")
            self._touch(agent, conv)
            ended, error = "dropped", None
            try:
                async with self._showing(agent, conv, turn) as on_event:
                    try:
                        result = await process.read_own_turn(on_event)
                    except OwnTurnFailed as exc:
                        error = str(exc)
                        if slot.stopped or slot.cleared:
                            log.info("Stop ended the turn %s (%s) ran on its own", conv, agent)
                        else:
                            log.warning("Conversation %s (%s): %s", conv, agent, exc)
                            result = exc.partial
                            ended = "failed"
                            if exc.timed_out and slot.process is process:
                                log.warning("Stopping the process of %s (%s): it went silent mid-turn", conv, agent)
                                slot.process = None
                                await process.stop()
                    else:
                        if result is not None:
                            ended = "replied"
                            self._turn_done(slot, process, generation)
            except Exception as exc:
                ended, error = "failed", f"{type(exc).__name__}: {exc}"
                raise
            finally:
                self._turn_ended(turn, ended, error)
                self._touch(agent, conv)
                self._release(slot)
        if result is None or not result.text.strip():
            return
        try:
            await self._unprompted(agent, conv, result, turn)
        except Exception:
            log.exception("Delivering the turn %s (%s) ran on its own failed", conv, agent)

    @contextlib.asynccontextmanager
    async def _showing(self, agent: str, conv: str, turn: int | None):
        """Yield the event consumer of the turn *conv*'s process began on its own (``showing_own_turn``), else None.

        Showing it is never worth the turn: a failure to show it, on entry or on exit, is logged and the turn runs
        on unseen."""
        shown: contextlib.AbstractAsyncContextManager[OnEvent | None] | None = None
        on_event: OnEvent | None = None
        if self.showing_own_turn is not None:
            try:
                shown = self.showing_own_turn(agent, conv, turn)
                on_event = await shown.__aenter__()
            except Exception:
                log.exception("Could not show the turn %s (%s) ran on its own", conv, agent)
                shown = None
        try:
            yield on_event
        finally:
            if shown is not None:
                try:
                    await shown.__aexit__(None, None, None)
                except Exception:
                    log.exception("Could not end showing the turn %s (%s) ran on its own", conv, agent)

    def fingerprint(self, agent: str, conv: str) -> tuple:
        """What a process of *conv* is started with that a change must restart it for.

        Its model and effort, its topic's grants, its browser profile and the remote it runs on.
        Instructions are left out: an edit is picked up at the next natural start.
        """
        settings = self.settings_for(agent, conv)
        grants = settings.grants if settings else None
        return (
            self.effective_model(agent, conv),
            self.effective_effort(agent, conv),
            json.dumps(grants, sort_keys=True),
            self.browser_profile(agent, settings),
            settings.machine if settings else None,
        )

    async def _settled(self, slot: _Slot) -> None:
        """Wait for the stops a new process for *slot* must follow.

        The process it evicted (so the cap holds) and an earlier process of
        the same conversation that is still stopping (so a session never has
        two processes).
        """
        waits = [task for task in (slot.after, self._stopping.get(slot.conv)) if task is not None]
        slot.after = None
        for task in waits:
            await asyncio.shield(task)

    async def _restart(self, slot: _Slot, *, recap: bool = False) -> AgentProcess:
        """Stop *slot*'s process and start a fresh one on its conversation (a turn's retry)."""
        if slot.process is not None:
            await slot.process.stop()
        slot.process = None
        return await self._start_into(slot, recap=recap)

    def _conv_lock(self, conv: str) -> asyncio.Lock:
        return self._conv_locks.setdefault(conv, asyncio.Lock())

    @contextlib.asynccontextmanager
    async def _holding(self, conv: str):
        """Hold *conv*'s lock, counted from before the wait, so it is never forgotten while a turn waits for it."""
        self._lock_users[conv] = self._lock_users.get(conv, 0) + 1
        try:
            async with self._conv_lock(conv):
                yield
        finally:
            users = self._lock_users[conv] - 1
            if users:
                self._lock_users[conv] = users
            else:
                del self._lock_users[conv]
                self._prune(conv)

    def _conv_busy(self, conv: str) -> bool:
        """Whether a turn holds *conv*'s lock."""
        lock = self._conv_locks.get(conv)
        return lock is not None and lock.locked()

    def _prune(self, conv: str) -> None:
        """Forget *conv*'s lock and stop count once nothing uses them: it has no slot, and no turn holds or waits
        for its lock (a later turn starts both afresh). Each schedule firing and heartbeat is a conversation."""
        if conv in self._slots or self._lock_users.get(conv) or self._conv_busy(conv):
            return
        self._conv_locks.pop(conv, None)
        self._stop_counts.pop(conv, None)

    def _identity(self, agent: str, conv: str, settings: ResolvedSettings | None, *, port: int | None = None) -> dict:
        """What tells a process of *agent* which conversation it runs, for ``build_agent_process``. A remote
        process reaches the harness servers at its remote *port*, forwarded to the embedded server here."""
        layout_env = self.layout.env(settings.topic.id if settings is not None else None)
        if self.config.app_enabled:
            # Its tools ask the user for secrets through the app (``secret_requests``).
            layout_env.update(secret_env(port or self.mcp_port, conv, self.harness_auth.token(agent, conv)))
        return {
            "conversation_id": conv,
            "topic_id": settings.topic.id if settings is not None else None,
            "layout_env": layout_env,
            # The reminders (reach) climb on their own like schedules fire, so schedules.enabled covers both.
            "harness_mcp": harness_mcp_config(port or self.mcp_port, self.harness_auth, agent, conv,
                                              reach=self.config.app_enabled and self.config.schedules_enabled,
                                              pages=self.pages is not None,
                                              schedules=self.config.schedules_enabled),
        }

    def build_voice_process(self, agent: str, conv: str) -> AgentProcess:
        """A separate process for a voice call in conversation *conv*: no session kept, no lifecycle hooks."""
        return self.build_process(agent, conv, voice=True)

    def _drop(self, slot: _Slot) -> asyncio.Task | None:
        """Take *slot* out of the pool and stop its process in the background.

        Synchronous up to the stop, so the slot is free for whoever the
        caller hands it to. The stop is kept in ``_stopping`` until it ends,
        and returned so a waiter can follow it.
        """
        if self._slots.get(slot.conv) is slot:
            del self._slots[slot.conv]
            self._prune(slot.conv)
        self._forget_prepared(slot.conv)
        process, slot.process = slot.process, None
        if process is None:
            return None
        self._released(slot)
        previous = self._stopping.get(slot.conv)

        async def stop() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            try:
                await process.stop()
            except Exception:
                log.exception("Could not stop the process of %s", slot.conv)
            finally:
                if self._stopping.get(slot.conv) is task:
                    del self._stopping[slot.conv]

        task = asyncio.create_task(stop())
        self._stopping[slot.conv] = task
        return task

    async def _stop_slot(self, slot: _Slot) -> None:
        """Take *slot* out of the pool, stop its process and wait for it."""
        task = self._drop(slot)
        self._dispatch()
        if task is not None:
            await asyncio.shield(task)

    async def stop_conversation(self, conv: str) -> bool:
        """Stop conversation *conv*'s turns; whether there was one to stop.

        Its running turn is interrupted (the process and session stay); a
        turn that has not ended ``STOP_GRACE_S`` later has its process, and
        only that one, killed. Its turns still waiting, for a slot or behind
        the running one, are dropped (``Stopped``). Nothing else is touched.
        """
        self._stop_counts[conv] = self._stop_counts.get(conv, 0) + 1
        stopped = False
        for waiter in [w for w in self._waiting if w.conv == conv and not w.future.done()]:
            self._waiting.remove(waiter)
            waiter.future.set_exception(Stopped())
            self._set_state(conv, "idle")
            stopped = True
        slot = self._slots.get(conv)
        if slot is None or slot.running is None or slot.turn_done is None:
            self._prune(conv)  # no turn of it waits to compare the count
            return stopped
        process, done = slot.process, slot.turn_done
        log.info("Stopping the turn of %s (%s)", conv, slot.agent)
        if process is not None and await process.interrupt():
            try:
                await asyncio.wait_for(done.wait(), STOP_GRACE_S)
                return True
            except TimeoutError:
                log.warning("The turn of %s did not end %ss after its interrupt", conv, STOP_GRACE_S)
        if not done.is_set() and self._slots.get(conv) is slot:
            log.info("Killing the process of %s (%s)", conv, slot.agent)
            slot.stopped = True
            await self._stop_slot(slot)
        return True

    async def release_conversation(self, conv: str) -> bool:
        """Stop *conv*'s idle process before the conversation is deleted (an ephemeral one expired); False, and
        nothing done, while a turn holds or waits for it."""
        if self._conv_busy(conv) or any(w.conv == conv for w in self._waiting):
            return False
        slot = self._slots.get(conv)
        if slot is not None:
            if slot.running is not None:
                return False
            await self._stop_slot(slot)
        self._idle_convs.pop(conv, None)
        return True

    async def stop_agent(self, agent: str) -> list[str]:
        """Stop the turns of every conversation of the agent (``stop_conversation``); returns those stopped."""
        convs = {slot.conv for slot in self._slots.values() if slot.agent == agent and slot.running}
        convs |= {w.conv for w in self._waiting if w.agent == agent and not w.future.done()}
        results = await asyncio.gather(*(self.stop_conversation(conv) for conv in sorted(convs)))
        return [conv for conv, stopped in zip(sorted(convs), results) if stopped]

    # --- The pool ---

    def _background_running(self) -> int:
        return sum(1 for slot in self._slots.values() if slot.running == "background")

    def _take_slot(self) -> tuple[bool, asyncio.Task | None]:
        """Make room for one more process: a free slot, else the least recently used idle one.

        Returns whether there is room and the stop of the process evicted
        for it, if any. An idle process is one no turn holds: a turn takes
        its slot (``_admit``) with no await after taking the conversation's
        lock, and gives it back (``_release``) before letting go of it.
        """
        if len(self._slots) < self.max_processes:
            return True, None
        idle = [
            slot for slot in self._slots.values()
            if slot.running is None and slot.process is not None and not slot.process.busy
        ]
        if not idle:
            return False, None
        # A prepared agent goes first (nothing is lost but the head start), one running background tasks last:
        # stopping it ends them.
        victim = min(idle, key=lambda slot: (self._prepared_of(slot.conv) is None, bool(slot.process.background),
                                             slot.last_activity))
        if (prepared := self._prepared_of(victim.conv)) is not None:
            log.info("Stopping the agent prepared for topic %s (%s) to make room", prepared.topic_id, victim.agent)
        elif victim.process.background:
            log.warning("Stopping the idle process of %s (%s) to make room, ending its %d background task(s)",
                        victim.conv, victim.agent, len(victim.process.background))
        else:
            log.info("Stopping the idle process of %s (%s) to make room", victim.conv, victim.agent)
        return True, self._drop(victim)

    def _dispatch(self) -> None:
        """Hand slots to waiting turns, by priority then arrival.

        Synchronous, so no turn starts between a check and the hand-over.
        A waiter whose conversation already has a slot needs only the
        background sub-cap; once one that needs a slot cannot get one, no
        later waiter takes a slot ahead of it.
        """
        self._waiting.sort(key=lambda w: (_PRIORITY_RANK[w.priority], w.seq))
        blocked = False
        for waiter in list(self._waiting):
            if waiter.future.done():
                self._waiting.remove(waiter)
                continue
            if waiter.priority == "background" and self._background_running() >= 1:
                continue
            slot = self._slots.get(waiter.conv)
            if slot is None:
                if blocked:
                    continue
                room, evicted = self._take_slot()
                if not room:
                    blocked = True
                    continue
                slot = self._slots[waiter.conv] = _Slot(waiter.conv, waiter.agent, after=evicted)
            self._waiting.remove(waiter)
            self._grant(slot, waiter.priority)
            waiter.future.set_result(slot)

    def _grant(self, slot: _Slot, priority: str) -> None:
        slot.running = priority
        slot.turn_done = asyncio.Event()
        slot.stopped = slot.cleared = False
        slot.idle_deadline = None
        slot.last_activity = time.monotonic()
        self._set_state(slot.conv, "running")

    def _try_admit(self, agent: str, conv: str, priority: str) -> _Slot | None:
        """Conversation *conv*'s slot for one turn now, or None when the turn would have to wait.

        It never goes ahead of a turn already waiting; the caller holds the
        conversation's lock.
        """
        if priority == "background" and self._background_running():
            return None
        slot = self._slots.get(conv)
        if slot is None:
            if self.queued():
                return None
            room, evicted = self._take_slot()
            if not room:
                return None
            slot = self._slots[conv] = _Slot(conv, agent, after=evicted)
        self._grant(slot, priority)
        return slot

    async def _admit(self, agent: str, conv: str, priority: str) -> _Slot:
        """Get conversation *conv* its slot for one turn; the caller holds its lock.

        A conversation with a process runs on it at once (a ``background``
        turn only while no other runs). Otherwise the turn waits in the
        queue until ``_dispatch`` hands it a slot.
        """
        slot = self._slots.get(conv)
        if slot is not None and (priority != "background" or self._background_running() == 0):
            self._grant(slot, priority)
            return slot
        waiter = _Waiter(conv, agent, priority, next(self._seq), asyncio.get_running_loop().create_future())
        self._waiting.append(waiter)
        self._dispatch()
        if not waiter.future.done():
            self._set_state(conv, "queued")
            log.info("Turn for %s (%s, %s) queued: %d waiting", conv, agent, priority, len(self._waiting))
        try:
            return await asyncio.shield(waiter.future)
        except BaseException:
            if waiter in self._waiting:
                self._waiting.remove(waiter)
                self._set_state(conv, "idle")
            future = waiter.future
            if future.done() and not future.cancelled() and future.exception() is None:
                self._release(future.result())
            elif not future.done():
                future.cancel()
            raise

    def _release(self, slot: _Slot) -> None:
        """End *slot*'s turn: its process idles (or its slot is freed), and a waiter may take it."""
        slot.running = None
        if slot.turn_done is not None:
            slot.turn_done.set()
        now = time.monotonic()
        slot.last_activity = now
        if slot.process is None or not slot.process.is_alive:
            # A start that failed, or a process that ended with its turn.
            if self._slots.get(slot.conv) is slot:
                del self._slots[slot.conv]
        else:
            slot.idle_deadline = now + slot.process.reap_threshold
        self._set_state(slot.conv, "idle")
        self._released(slot)
        self._dispatch()

    def _released(self, slot: _Slot) -> None:
        if self.on_released is None:
            return
        try:
            profile = slot.fingerprint[3] if slot.fingerprint else self.browser_profile(
                slot.agent, self.settings_for(slot.agent, slot.conv))
            self.on_released(profile, slot.conv)
        except Exception:
            log.exception("Could not release what %s held", slot.conv)

    def _set_state(self, conv: str, state: str) -> None:
        try:
            self.store.conversations.set_state(conv, state)
        except Exception:
            log.exception("Could not note conversation %s as %s", conv, state)

    def _touch(self, agent: str, conv: str) -> None:
        self._activity[conv] = (agent, time.monotonic())
        owned = [(at, c) for c, (owner, at) in self._activity.items() if owner == agent]
        if len(owned) <= ACTIVITY_KEPT:
            return
        owned.sort(reverse=True)
        for _, c in owned[ACTIVITY_KEPT:]:
            if c not in self._slots:
                del self._activity[c]

    # --- Background loops ---

    async def supervise(self, on_death: Callable[[str, str], Awaitable[None]]) -> None:
        """Watch the conversation processes and report each unexpected death once.

        *on_death* gets the agent and the conversation; the front end tells
        the user there, so they know a message restarts it. A process
        stopped on purpose has left the pool first and is not reported, nor
        is one whose conversation has a turn running (the turn restarts it).
        A pass that fails is logged and reported (``supervisor``); the next
        one runs as usual.
        """
        try:
            while True:
                await asyncio.sleep(5)
                try:
                    await self._supervise_once(on_death)
                except Exception as exc:
                    log.exception("The supervisor's pass failed")
                    self.health.fail("supervisor", f"{type(exc).__name__}: {exc}")
                else:
                    self.health.ok("supervisor")
        except asyncio.CancelledError:
            log.info("Supervisor loop cancelled")
            return

    async def _supervise_once(self, on_death: Callable[[str, str], Awaitable[None]]) -> None:
        for conv, slot in list(self._slots.items()):
            # An earlier report in this pass may have let a turn
            # replace this entry; check the slot is still listed.
            if self._slots.get(conv) is not slot:
                continue
            process = slot.process
            if process is None or process.is_alive or self._conv_busy(conv):
                continue
            if (prepared := self._prepared_of(conv)) is not None:
                # No conversation to tell: it is dropped, and the topic's next conversation starts its own.
                log.warning("The agent prepared for topic %s (%s) died before it was used", prepared.topic_id,
                            slot.agent)
                await self._stop_slot(slot)
                continue
            log.warning("The process of %s (%s) died unexpectedly", conv, slot.agent)
            discard = getattr(process, "discard_private_files", None)
            if callable(discard):
                discard()  # its MCP file holds granted secrets
            # Drop the dead entry before the report: a turn that
            # restarts it while it is posted stores a new slot here,
            # which must stay tracked.
            del self._slots[conv]
            self._prune(conv)
            self._released(slot)
            self._dispatch()
            await on_death(slot.agent, conv)

    async def reap_idle(self) -> None:
        """Every ``REAP_INTERVAL_S``, stop the idle processes past their deadline.

        A process's deadline is fixed when its turn ends: then plus its
        randomly drawn ``reap_threshold``. Nothing waits per process, but
        each stop is awaited, and a turn may start on a later candidate
        meanwhile: each is checked again right before it is dropped. A pass
        that fails is logged and reported (``idle_reaper``); the next one
        runs as usual.
        """
        try:
            while True:
                await asyncio.sleep(REAP_INTERVAL_S)
                try:
                    await self._reap_once()
                except Exception as exc:
                    log.exception("The idle reaper's pass failed")
                    self.health.fail("idle_reaper", f"{type(exc).__name__}: {exc}")
                else:
                    self.health.ok("idle_reaper")
        except asyncio.CancelledError:
            log.info("Idle reaper cancelled")
            return

    async def _reap_once(self) -> None:
        for slot in self.idle_past_deadline(time.monotonic()):
            if not self._reapable(slot, time.monotonic()):
                continue
            if (prepared := self._prepared_of(slot.conv)) is not None:
                log.info("Prepared agent for topic %s (%s) expired unused after %.0f s", prepared.topic_id,
                         slot.agent, time.monotonic() - prepared.at)
                await self._stop_slot(slot)
                continue
            log.info(
                "Stopping the idle process of %s (%s, idle %.0fs)",
                slot.conv, slot.agent, time.monotonic() - slot.last_activity,
            )
            await self._stop_slot(slot)

    def idle_past_deadline(self, now: float) -> list[_Slot]:
        """The slots whose process is idle, alive and past its idle deadline at *now*."""
        return [slot for slot in list(self._slots.values()) if self._reapable(slot, now)]

    def _reapable(self, slot: _Slot, now: float) -> bool:
        """*slot* is still the pool's, no turn holds it or its lock, and its process is idle past its deadline,
        with no background task running (its idle time starts again when the last one ends)."""
        return (
            self._slots.get(slot.conv) is slot and slot.running is None
            and slot.idle_deadline is not None and now >= slot.idle_deadline
            and slot.process is not None and slot.process.is_alive and not slot.process.busy
            and not slot.process.background
            and not self._conv_busy(slot.conv)
        )

    async def stop_all(self) -> None:
        """Stop all conversation processes in parallel (Claub is stopping). Their stored background tasks stay, so the
        next start knows which conversations it cut off (``ClaubCore.start``)."""
        self._stopping_all = True
        for slot in list(self._slots.values()):
            self._drop(slot)
        if self._stopping:
            await asyncio.gather(*self._stopping.values(), return_exceptions=True)

    # --- Prepared agents ---

    def prepare(self, agent: str, topic_id: str) -> float | None:
        """Start the process of *topic_id*'s next conversation now, before its first words exist; when it is
        stopped unless adopted (``time.time()``), or None when it is not prepared.

        A client that is about to start a conversation (the watch's assistant button) calls it, so the first turn
        does not wait for the CLI, its prompt and its MCP servers. The process runs in the pool under a
        conversation id reserved for it, with no conversation stored: nothing shows anywhere until
        ``claim_prepared`` hands the id to the topic's next new conversation. It calls no model (Claude reads
        nothing until a message is written to it; an ACP backend opens its session, ``prepare``, which is
        model-free). It is an idle process to the pool: never busy, so a deploy does not wait for it, the first an
        eviction takes, and stopped by the idle reaper ``PREPARED_TTL_S`` after its (last) prepare.

        A topic has at most one (preparing it again renews it), at most ``MAX_PREPARED`` wait at once, and one is
        started only while the pool keeps a free slot besides it: it never evicts a process or delays a turn.
        """
        now, wall = time.monotonic(), time.time()
        prepared = self._prepared.get(topic_id)
        if prepared is not None and prepared.agent == agent:
            slot = self._slots.get(prepared.conv)
            if slot is not None and slot.running is None:
                prepared.at, prepared.expires_at = now, wall + PREPARED_TTL_S
                slot.idle_deadline = now + PREPARED_TTL_S
                return prepared.expires_at
        if (len(self._prepared) >= MAX_PREPARED or self.queued()
                or len(self._slots) + 1 >= self.max_processes):
            return None
        conv = new_id("c", wall)
        prepared = self._prepared[topic_id] = _Prepared(conv, agent, topic_id, now, wall + PREPARED_TTL_S)
        slot = self._slots[conv] = _Slot(conv, agent, last_activity=now, idle_deadline=now + PREPARED_TTL_S)
        task = asyncio.create_task(self._start_prepared(slot, prepared))
        self._preparing.add(task)
        task.add_done_callback(self._preparing.discard)
        log.info("Preparing an agent for topic %s (%s) as %s", topic_id, agent, conv)
        return prepared.expires_at

    async def _start_prepared(self, slot: _Slot, prepared: _Prepared) -> None:
        """Start *slot*'s process and have it do its model-free session work, holding the conversation's lock, so a
        turn of the conversation that adopted it meanwhile waits for it rather than starting another. A failure
        drops it; the topic's next conversation starts its own."""
        try:
            async with self._holding(slot.conv):
                process = await self._start_into(slot)
                await process.prepare()
                log.info("Prepared agent for topic %s (%s) ready after %.1f s", prepared.topic_id, slot.agent,
                         time.monotonic() - prepared.at)
        except Exception as exc:  # noqa: BLE001 (a prepare is only ever a head start)
            if not isinstance(exc, Cleared):
                log.warning("Preparing an agent for topic %s (%s) failed: %s: %s", prepared.topic_id, slot.agent,
                            type(exc).__name__, exc)
            if self._slots.get(slot.conv) is slot and slot.running is None:
                await self._stop_slot(slot)
            else:
                self._forget_prepared(slot.conv)

    def claim_prepared(self, agent: str, topic_id: str) -> str | None:
        """The id reserved for *topic_id*'s next conversation of *agent* when an agent is prepared for it (the caller
        stores the conversation under it at once, so its first turn runs on that process), else None."""
        prepared = self._prepared.get(topic_id)
        if prepared is None or prepared.agent != agent or prepared.conv not in self._slots:
            return None
        del self._prepared[topic_id]
        slot = self._slots[prepared.conv]
        log.info("Prepared agent for topic %s (%s) adopted after %.1f s by %s%s", topic_id, agent,
                 time.monotonic() - prepared.at, prepared.conv, "" if slot.process is not None else " (still starting)")
        return prepared.conv

    def _prepared_of(self, conv: str | None) -> _Prepared | None:
        return next((p for p in self._prepared.values() if p.conv == conv), None)

    def _prepared_topic(self, conv: str | None) -> str | None:
        """The topic a prepared conversation id was reserved in (it has no conversation stored yet)."""
        prepared = self._prepared_of(conv)
        return prepared.topic_id if prepared is not None else None

    def _forget_prepared(self, conv: str) -> None:
        if (prepared := self._prepared_of(conv)) is not None:
            del self._prepared[prepared.topic_id]

    # --- State of the live processes ---

    def live(self) -> list[LiveProcess]:
        """Every live conversation process, least recently used first."""
        return [
            LiveProcess(slot.conv, slot.agent, slot.running is not None, slot.last_activity,
                        len(slot.process.background))
            for slot in sorted(self._slots.values(), key=lambda s: s.last_activity)
            if slot.process is not None and slot.process.is_alive
        ]

    def queued(self) -> int:
        """How many turns wait for a slot."""
        return sum(1 for waiter in self._waiting if not waiter.future.done())

    def would_wait(self, conv: str) -> bool:
        """Whether a turn for *conv* arriving now would wait for a process slot.

        Not when *conv* has its process (the turn runs on it, or steers into
        or follows its running turn); otherwise when others already wait, or
        the pool is full with every process mid-turn.
        """
        if conv in self._slots:
            return False
        # A background waiter may only be held by its sub-cap, which a chat turn passes.
        if any(not w.future.done() and w.priority != "background" for w in self._waiting):
            return True
        if len(self._slots) < self.max_processes:
            return False
        return not any(
            slot.running is None and slot.process is not None and not slot.process.busy
            for slot in self._slots.values()
        )

    def is_queued(self, conv: str) -> bool:
        return any(w.conv == conv and not w.future.done() for w in self._waiting)

    def is_running(self, conv: str) -> bool:
        """Whether a turn of *conv* holds its slot now."""
        slot = self._slots.get(conv)
        return slot is not None and slot.running is not None

    def process_of(self, conv: str) -> AgentProcess | None:
        slot = self._slots.get(conv)
        return slot.process if slot is not None else None

    def is_busy(self, agent: str) -> bool:
        """Whether any conversation of the agent is running a turn now."""
        return any(slot.agent == agent and slot.running is not None for slot in self._slots.values())

    def last_active(self, agent: str, connector: str | None = None) -> str | None:
        """The agent's most recently active conversation (turn start or end), on *connector* if given."""
        candidates = sorted(
            ((at, conv) for conv, (owner, at) in self._activity.items() if owner == agent),
            reverse=True,
        )
        for _, conv in candidates:
            if connector is None or self.store.conversations.external_id(conv, connector) is not None:
                return conv
        return None

    def model_override(self, name: str, conv: str | None = None) -> str | None:
        """``/model`` override for a conversation: its own, else its channel's default (``channel_model``)."""
        settings = self.settings_for(name, conv)
        return (self.conversation_model(conv) if conv else None) or (settings.channel_model if settings else None)

    def agent_model(self, agent: str) -> str | None:
        """The agent's channel-default ``/model`` (``channel_model`` of its topic), not its configured model."""
        topic = self.store.topics.by_agent(agent)
        return topic.settings.get("channel_model") if topic else None

    def topic_model(self, agent: str) -> str | None:
        """The model the agent's topic sets, under any /model."""
        settings = self.settings_for(agent)
        return settings.model if settings else None

    def set_agent_model(self, agent: str, model: str | None) -> None:
        self.store.topics.set_setting(self.topic_id(agent), "channel_model", model, actor="discord:/model")

    def conversation_model(self, conv: str | None) -> str | None:
        """The conversation's own ``/model``, if it has one."""
        if conv is None:
            return None
        conversation = self.store.conversations.get(conv)
        return conversation.model_override if conversation else None

    def set_conversation_model(self, conv: str, model: str | None) -> None:
        self.store.conversations.set_model_override(conv, model)

    def conversation_voice_model(self, conv: str | None) -> str | None:
        """The conversation's own voice model (its calls'), if it has one."""
        conversation = self.store.conversations.get(conv) if conv else None
        return conversation.voice_model_override if conversation else None

    def set_conversation_voice_model(self, conv: str, model: str | None) -> None:
        """A call already running keeps its model; the next one starts on this."""
        self.store.conversations.set_voice_model_override(conv, model)

    def conversation_effort(self, conv: str | None) -> str | None:
        """The conversation's own effort level, if it has one."""
        conversation = self.store.conversations.get(conv) if conv else None
        return conversation.effort_override if conversation else None

    def set_conversation_effort(self, conv: str, effort: str | None) -> None:
        self.store.conversations.set_effort_override(conv, effort)

    def effective_model(self, agent_name: str, conv: str | None = None) -> str | None:
        """Model for a conversation: thread override → its topic's (inherited) → global."""
        return resolve_model(
            self.config, self.settings_for(agent_name, conv), self.conversation_model(conv)
        )

    def effective_effort(self, agent_name: str, conv: str | None = None) -> str | None:
        """Effort level for a conversation: override → model default (when model overridden) → topic → model default → global."""
        settings = self.settings_for(agent_name, conv)
        conv_model = self.conversation_model(conv)
        model = resolve_model(self.config, settings, conv_model)
        return resolve_effort(
            self.config, settings, model,
            model_override=conv_model,
            effort_override=self.conversation_effort(conv),
            model_efforts=self.model_efforts(),
        )

    def context_tag(self, agent_name: str, conv: str | None = None) -> str | None:
        """Context-window usage of conversation *conv*'s live process, e.g. ``"20%"``.

        ``None`` when *conv* has no process or it hasn't completed a turn
        yet, so a first reply is tagged with the model alone rather than a
        stale 0%.
        """
        process = self.process_of(conv) if conv is not None else None
        if process is None:
            return None
        pct = process.context_pct
        return None if pct is None else f"{round(pct)}%"

    # --- Turns ---

    def clear_count(self, conv: str) -> int:
        """How often /clear reset *conv* (its generation); a turn queued before a later clear is dropped."""
        return self.store.conversations.generation(conv)

    async def run_turn(
        self, agent: str, content: str, *, conv: str, raw: bool = False,
        steerable: bool = False, clear_count: int | None = None,
        on_event: OnEvent | None = None,
        kind: str | None = None, said: str | None = None,
        on_start: Callable[[], None] | None = None,
        record_user: bool = True,
        on_reply: Callable[[int], None] | None = None,
        firing_id: int | None = None,
        priority: str | None = None,
        on_turn: Callable[[int | None], None] | None = None,
    ) -> TurnResult:
        """Run a turn in conversation *conv*, restarting its process on failure.

        Turns of one conversation run one at a time, in arrival order, on its
        own process; *priority* (default from *kind*, see ``priority_for``)
        orders it in the queue when it needs a slot. The conversation's
        session ID is saved once the turn ends, for the generation the turn
        ran in.

        With ``clear_count``, a turn whose conversation /clear reset since then
        raises ``Cleared`` rather than running in the new session.

        With *kind*, the turn's messages are recorded (their ``said``): the
        user's (*said*, by default *content*) when it starts, unless the
        connector already stored it (``record_user=False``), and everything
        the agent wrote (the result's ``said``) once it ends. ``on_reply`` gets the id of that
        reply's message, so the connector that shows it adds what it showed
        to the same message (``Messages.show``).

        Every turn is logged in ``turns`` (queued, running, then replied,
        failed or dropped), with the schedule firing that started it
        (*firing_id*); the pool, not the log, decides what runs.

        ``on_event`` gets the turn's events as they happen (``turn_events``),
        for whoever shows the turn while it runs. ``on_start`` is called
        once the turn has its process slot, so a connector can show a queued
        turn as running. ``on_turn`` gets the turn's id in ``turns`` as soon
        as it is logged, before it waits.
        """

        def cleared() -> bool:
            return clear_count is not None and self.clear_count(conv) != clear_count

        if priority is None:
            priority = priority_for(kind)
        if priority not in _PRIORITY_RANK:
            raise ValueError(f"unknown priority {priority!r}")
        turn = self._turn_logged(conv, kind or ("command" if raw else "turn"), firing_id)
        if on_turn is not None:
            on_turn(turn)
        try:
            result = await self._run_turn(
                agent, content, conv=conv, raw=raw, steerable=steerable, cleared=cleared, turn=turn,
                on_event=on_event, kind=kind, said=said,
                on_start=on_start, record_user=record_user, on_reply=on_reply, priority=priority,
            )
        except Cleared:
            self._turn_ended(turn, "dropped")
            raise
        except BaseException as exc:
            self._turn_ended(turn, "failed", f"{type(exc).__name__}: {exc}")
            raise
        self._turn_ended(turn, "replied")
        return result

    async def _run_turn(
        self, agent: str, content: str, *, conv: str, raw: bool, steerable: bool,
        cleared: Callable[[], bool], turn: int | None, on_event: OnEvent | None,
        kind: str | None, said: str | None,
        on_start: Callable[[], None] | None, record_user: bool, on_reply: Callable[[int], None] | None,
        priority: str,
    ) -> TurnResult:
        stops = self._stop_counts.get(conv, 0)
        async with self._holding(conv):
            if self._stop_counts.get(conv, 0) != stops:
                raise Stopped()
            if cleared():
                raise Cleared()
            slot = await self._admit(agent, conv, priority)
            try:
                if cleared():
                    raise Cleared()
                return await self._turn_on(
                    slot, content, raw=raw, steerable=steerable, cleared=cleared, turn=turn,
                    on_event=on_event, kind=kind, said=said,
                    on_start=on_start, record_user=record_user, on_reply=on_reply,
                )
            finally:
                self._touch(agent, conv)
                self._release(slot)

    async def _turn_on(
        self, slot: _Slot, content: str, *, raw: bool, steerable: bool,
        cleared: Callable[[], bool], turn: int | None, on_event: OnEvent | None,
        kind: str | None, said: str | None,
        on_start: Callable[[], None] | None, record_user: bool, on_reply: Callable[[int], None] | None,
    ) -> TurnResult:
        agent, conv = slot.agent, slot.conv
        generation = self.clear_count(conv)
        if turn is not None:
            self._store_quietly(self.store.turns.start, turn)
        if on_start is not None:
            on_start()
        self._touch(agent, conv)
        if kind in _MESSAGE_KINDS:
            self._reopen_if_closed(conv)
            # The user wrote again, so the turn the limit stopped is not picked up on its own any more.
            self._drop_resumes(conv)
        if kind is not None and record_user:
            self.record(agent, conv, kind, "user", content if said is None else said, turn_id=turn)
        process = await self._process_for(slot)
        if cleared():
            raise Cleared()
        try:
            try:
                result = await process.send_message(content, raw=raw, steerable=steerable, on_event=on_event)
            except (AuthenticationError, TurnTimedOut):
                raise
            except RuntimeError as exc:
                if cleared():
                    raise Cleared() from None
                if slot.stopped:
                    raise Stopped() from None
                if self._slots.get(conv) is not slot:
                    raise  # stopped on purpose
                recap = isinstance(exc, ResumeFailed)
                if recap:
                    # Resuming the same session again would fail the same way: start fresh, told what was said.
                    log.warning("Conversation %s (%s): its session could not be resumed (%s); starting fresh with a "
                                "recap", conv, agent, exc)
                    self.store.sessions.clear(conv)
                else:
                    log.exception("Process of %s (%s) failed, restarting", conv, agent)
                # The process died before or during the turn: send the message again on a fresh one.
                process = await self._restart(slot, recap=recap)
                result = await process.send_message(content, raw=raw, steerable=steerable, on_event=on_event)
        except TurnTimedOut as exc:
            if cleared():
                raise Cleared() from None
            if slot.stopped:
                raise Stopped() from None
            if self._slots.get(conv) is not slot:
                raise  # stopped on purpose
            raise await self._timed_out(slot, process, generation, exc) from exc
        self._turn_done(slot, process, generation)
        if result.limited and kind in _LIMIT_KINDS:
            result = self._continue_after_limit(conv, result)
        if kind is not None:
            reply = self.record(agent, conv, kind, "assistant", result.said, turn_id=turn)
            if reply is not None and on_reply is not None:
                on_reply(reply)
        return result

    async def _timed_out(self, slot: _Slot, process: AgentProcess, generation: int, exc: TurnTimedOut) -> TurnTimedOut:
        """*slot*'s turn went silent on *process* (or ran past its cap): keep its session, stop the process so the
        next turn starts a fresh one on it, and return the turn's error. The message is never sent again: its tool
        calls may already have acted (an email sent, a deploy run)."""
        log.warning("Conversation %s (%s): %s; stopping its process, the message is not sent again",
                    slot.conv, slot.agent, exc)
        self._keep_session(slot.conv, process, generation)
        if slot.process is process:
            slot.process = None
        await process.stop()
        return TurnTimedOut(
            f"{exc}. Its process was stopped and starts again at the next message; this one was not sent again, "
            "since what the agent did so far may already have taken effect."
        )

    def _keep_session(self, conv: str, process: AgentProcess, generation: int) -> None:
        """Store the session *process* ran *conv*'s turn in, for the *generation* the turn began in."""
        if process.session_id:
            backend = getattr(process, "backend", BACKEND_CLAUDE)
            self.store.sessions.set(conv, process.session_id, str(process.cwd), generation=generation, backend=backend)

    def _turn_done(self, slot: _Slot, process: AgentProcess, generation: int) -> None:
        """A turn of *slot*'s conversation ended on *process*: keep its session, note its end and context reading, and
        track it for idle compaction."""
        self._keep_session(slot.conv, process, generation)
        self._note_turn_end(slot.conv, process)
        self._track_idle(slot.agent, slot.conv, process)

    def _drop_resumes(self, conv: str) -> None:
        """Delete the one-shots that would resume *conv* after the usage limit; a failure never costs the turn."""
        try:
            for s in self.store.schedules.resuming(conv):
                self.store.schedules.delete(s.id)
                log.info("Conversation %s: a new message replaces schedule %s (resume after the limit)", conv, s.id)
        except Exception:
            log.exception("Could not drop the resume schedules of %s", conv)

    def _continue_after_limit(self, conv: str, result: TurnResult) -> TurnResult:
        """The usage limit stopped *conv*'s turn: have it continue at the reset (``on_limited``), and say when."""
        if self.on_limited is None:
            return result
        try:
            due = self.on_limited(conv, result.limit_resets)
        except Exception:
            log.exception("Could not set the continuation after the usage limit in %s", conv)
            return result
        if due is None:
            return result
        note = f"(Claub continues this turn on its own at about {_when(due)}, after the limit resets: a one-shot schedule you can cancel.)"
        return replace(result, text=_joined(result.text, note), reply=_joined(result.reply, note))

    def _reopen_if_closed(self, conv: str) -> None:
        """A message in a closed conversation (its topic was closed) or in the trash opens it again, explicitly and logged."""
        try:
            conversation = self.store.conversations.get(conv)
            if conversation is not None and conversation.closed_by is not None:
                with self.store.transaction():
                    self.store.conversations.restore(conv)
                    self.store.topics.note_conversation_reopened(conversation.topic_id, conv, "message")
                log.info("A message reopened conversation %s (closed by %s)", conv, conversation.closed_by)
        except Exception:
            log.exception("Could not reopen conversation %s", conv)

    def _store_quietly(self, write: Callable, *args: Any) -> Any:
        """A write to the turns log; a failure is logged and never costs the turn."""
        try:
            return write(*args)
        except Exception:
            log.exception("Could not log a turn (%s)", getattr(write, "__name__", write))
            return None

    def _turn_logged(self, conv: str, kind: str, firing_id: int | None = None) -> int | None:
        return self._store_quietly(lambda: self.store.turns.queue(conv, kind, firing_id=firing_id))

    def _turn_ended(self, turn: int | None, state: str, error: str | None = None) -> None:
        if turn is not None:
            self._store_quietly(self.store.turns.end, turn, state, error)

    async def steer(
        self, agent: str, conv: str, content: str, kind: str = "chat", said: str | None = None,
        record: bool = True,
    ) -> bool:
        """Add a chat message to the running chat turn of conversation *conv*, if any.

        The message is recorded unless the connector already stored it (``record=False``).
        """
        process = self.process_of(conv)
        if process is None or not process.busy or not await process.steer(content):
            return False
        if record:
            self.record(agent, conv, kind, "user", content if said is None else said)
        self._touch(agent, conv)
        return True

    def _note_turn_end(self, conv: str, process: AgentProcess) -> None:
        """Record when the conversation's turn ended, its context reading and the model it ran on; a failure never
        costs the turn."""
        pct = process.context_pct
        model = getattr(process, "turn_model", None)
        try:
            self.store.conversations.touch(conv, context_pct=float(pct) if isinstance(pct, int | float) else None,
                                           model=model if isinstance(model, str) and model else None)
        except Exception:
            log.exception("Could not note the end of a turn in %s", conv)

    def _track_idle(self, agent_name: str, conv: str, process: AgentProcess) -> None:
        """Note the end of a turn in *conv*, for compacting it once it is idle."""
        if not getattr(process, "supports_idle_compaction", True) or not process.session_id or process.context_pct is None:
            self._idle_convs.pop(conv, None)
            return
        self._idle_convs[conv] = IdleConversation(
            agent_name, process.session_id, process.context_pct, time.monotonic(),
        )

    def due_idle_compactions(self, now: float) -> list[tuple[str, IdleConversation]]:
        """Conversations idle long enough to compact now; the rest are forgotten once idle.

        Each idle conversation is returned at most once per idle stretch: it
        is dropped from tracking here, and only a later turn tracks it again.
        """
        due: list[tuple[str, IdleConversation]] = []
        for conv, idle in list(self._idle_convs.items()):
            if now - idle.ended < IDLE_S:
                continue
            del self._idle_convs[conv]
            if idle.context_pct >= MIN_CONTEXT_PCT:
                due.append((conv, idle))
        return due

    async def compact_idle(self, conv: str, idle: IdleConversation) -> Compacted | None:
        """Compact conversation *conv* while its cache is warm (see ``idle_compaction``).

        A ``background`` turn on the conversation's lock, run only when it
        can start at once: a conversation whose lock is taken, or a pool
        with no room (or another background turn running), skips it, so it
        never holds the lock while waiting and no user turn waits behind
        it. A conversation without a process gets one for the compaction,
        stopped again after it. Returns what it did, for the conversation to
        be told, or None when it was skipped or the CLI did not compact.
        """
        agent_name = idle.agent
        if self._conv_busy(conv):
            log.info("Not compacting %s: a turn of it is running or waiting", conv)
            return None
        async with self._holding(conv):  # free, so taken without waiting
            # A turn since then tracked the conversation again; /clear dropped its session.
            if conv in self._idle_convs or self.store.sessions.current_id(conv) != idle.session_id:
                return None
            idle_secs = time.monotonic() - idle.ended
            if idle_secs > LATEST_S:
                log.info("Not compacting %s: idle %.0fs, its cache may have expired", conv, idle_secs)
                return None
            live = self._slots.get(conv)
            if (live is not None and live.process is not None and live.process.is_alive
                    and live.fingerprint is not None and live.fingerprint != self.fingerprint(agent_name, conv)):
                # Restarting for new settings would defeat the warm cache; the next real turn restarts it.
                log.info("Not compacting %s: its topic's settings changed since its process started", conv)
                return None
            slot = self._try_admit(agent_name, conv, "background")
            if slot is None:
                log.info("Not compacting %s: no process slot free for it now", conv)
                return None
            log.info(
                "Compacting idle conversation %s (context %.0f%%, idle %.0fs)",
                conv, idle.context_pct, idle_secs,
            )
            started = slot.process is None or not slot.process.is_alive
            try:
                try:
                    process = await self._process_for(slot)
                    result = (await process.send_message("/compact", raw=True)).text
                finally:
                    stopped = slot.stopped or slot.cleared
                    self._release(slot)
                    if started:
                        await self._stop_slot(slot)
            except Exception as exc:
                if stopped or isinstance(exc, Cleared):
                    log.info("Idle compaction of %s was stopped", conv)
                    return None
                log.exception("Idle compaction of %s failed", conv)
                self.health.fail(f"idle_compaction:{agent_name}", f"{type(exc).__name__}: {exc}")
                return None
            self.health.ok(f"idle_compaction:{agent_name}")
            if process.session_id:
                backend = getattr(process, "backend", BACKEND_CLAUDE)
                self.store.sessions.set(conv, process.session_id, str(process.cwd), backend=backend)
        if result.strip():
            log.info("Idle compaction of %s did nothing: %s", conv, result.strip())
            return None
        compacted = Compacted(idle.context_pct, process.context_pct)
        log.info("Compacted idle conversation %s: %s", conv, compacted.text)
        return compacted

    # --- Conversations ---

    def topic_id(self, agent: str) -> str:
        """The agent's top-level topic; KeyError for an agent without one."""
        return self.store.topics.id_of(agent)

    def new_conversation(
        self, agent: str, origin: str, *, link: tuple[str, str] | None = None, topic_id: str | None = None,
    ) -> str:
        """A new conversation in *topic_id* (default the agent's top-level topic), linked when *link* is given.

        A topic of another agent, or a closed one, falls back to the agent's top-level topic.
        """
        if topic_id is not None:
            topic = self.store.topics.get(topic_id)
            if topic is None or topic.state != "open" or self.store.topics.agent_of(topic_id) != agent:
                topic_id = None
        return self.store.conversations.create(topic_id or self.topic_id(agent), origin, link=link).id

    def conversation_for(self, agent: str, connector: str, external_id: str, *, origin: str = "chat") -> str:
        """The conversation *connector* calls *external_id*, made in the agent's topic the first time."""
        return self.store.conversations.get_or_create_by_link(
            connector, str(external_id), topic_id=self.topic_id(agent), origin=origin,
        ).id

    def link(self, agent: str, conv: str, connector: str, external_id: str) -> None:
        """Give conversation *conv* its id in *connector* (the thread a scheduled turn opened)."""
        self.store.conversations.link(conv, connector, str(external_id))

    async def clear_conversation(self, agent: str, conv: str) -> None:
        """Start conversation *conv* over, dropping its running and queued chat turns.

        Its next generation begins without a session, so the next turn
        starts fresh; the old session stays on record. Its process stops.
        """
        # Drops the running chat turn, its steers and chat turns queued behind it.
        self.store.conversations.bump_generation(conv)
        slot = self._slots.get(conv)
        if slot is not None:
            slot.cleared = True
            await self._stop_slot(slot)

    def record(
        self, agent: str, conv: str, kind: str, role: str, text: str, *, turn_id: int | None = None,
    ) -> int | None:
        """Record what was said in *conv* (a message's ``said``); returns its id, or None when empty.

        *role* is ``user`` or ``assistant`` (stored as ``agent``). A failure
        is reported as ``archive_write:<agent>`` and never costs the turn.
        """
        for marker in _REPLY_MARKERS:
            text = text.replace(marker, "")
        text = flatten(text) if role == "assistant" else text.strip()
        if not text:
            return None
        try:
            message = self.store.messages.record(
                conv, "agent" if role == "assistant" else role, kind, said=text, turn_id=turn_id,
            )
        except Exception as exc:
            log.exception("Could not record a %s message for %s", kind, agent)
            self.health.fail(f"archive_write:{agent}", f"{type(exc).__name__}: {exc}")
            return None
        self.health.ok(f"archive_write:{agent}")
        return message.id

    def set_title(self, agent: str, conv: str, title: str, *, provisional: bool = False) -> None:
        """Title conversation *conv*; a failure never costs the caller."""
        try:
            self.store.conversations.set_title(conv, title, provisional=provisional)
        except Exception as exc:
            log.exception("Could not save the title of conversation %s", conv)
            self.health.fail(f"archive_write:{agent}", f"{type(exc).__name__}: {exc}")
