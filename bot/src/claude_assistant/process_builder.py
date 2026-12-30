"""How an agent process is configured and built, the same for every front end.

The Discord connector, the debug CLI and the container test script all need an
agent process with production-matching flags; keeping construction here means
none of them depends on a chat library to get one. ``ProcessBuilder`` turns a
conversation's topic settings into one (``AgentRuntime.builder``): its model and
effort, grants, harness servers, starting directory and remote machine.
"""

from __future__ import annotations

import functools
import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from claude_assistant import browser
from claude_assistant.agent_process import KEEP_INSTRUCTIONS
from claude_assistant.call_transcript import RECAP_HEADING, RECAP_INTRO, call_transcript
from claude_assistant.claude_process import AgentProcess, ConfigurationError, generated_config
from claude_assistant.config import AssistantConfig, resolve_voice_model
from claude_assistant.embedded_mcp import HARNESS_SERVERS, HarnessAuth, harness_mcp_config
from claude_assistant.features import HarnessServer
from claude_assistant.grants import Granted, granted, reference_env, tool_server, without_stdio
from claude_assistant.instructions import ChainTopic, SubagentDef, load_subagents
from claude_assistant.layout import KEEP_WHOLE, Layout
from claude_assistant.local_process import LocalEndpoint
from claude_assistant.machines import MissingMachine, host_of, is_private, private_refusal, reset_run_dir, run_dir
from claude_assistant.model_choice import ModelChoice, resolve_effort, resolve_model
from claude_assistant.providers import LOCAL, backend_of, cli_model_of, provider_for, refusal
from claude_assistant.remote import REMOTE_PERMISSION_MODE, REMOTE_PORTS, Remote
from claude_assistant.secret_requests import secret_env
from claude_assistant.store import Store
from claude_assistant.store.topics import ResolvedSettings
from claude_assistant.subscription_usage import UsageTracker

log = logging.getLogger(__name__)


class Fingerprint(NamedTuple):
    """What a live process was started with that a change must restart it for."""

    model: str | None
    effort: str | None
    grants: str
    browser_profile: str
    machine: str | None


def disallowed_skills(config: AssistantConfig, settings: ResolvedSettings | None, all_skills: list[str]) -> list[str]:
    """The global skills a topic may not use: all but the instance's and its (inherited) ``skills``."""
    allowed = set(config.allowed_skills) | set((settings.skills if settings else None) or [])
    return [s for s in all_skills if s not in allowed]


def _subagent_role_instructions(defn: SubagentDef) -> str:
    """Role block appended to a saved subagent's system prompt (works across every backend)."""
    parts = [f"## Subagent role: {defn.name}"]
    if defn.tools is not None:
        listed = ", ".join(defn.tools) if defn.tools else "(none)"
        parts.append(f"Allowed tools: {listed}. Do not use other tools.")
    if defn.prompt:
        parts.append(defn.prompt)
    return "\n\n".join(parts)


def filter_mcp_for_subagent(
    given: Granted, harness_mcp: dict | None, subagent_tools: Sequence[str],
) -> tuple[Granted, dict | None]:
    """Narrow *given* and *harness_mcp* to the ``mcp__*`` entries in *subagent_tools* (works on every backend)."""
    whole: set[str] = set()
    specific: dict[str, set[str]] = {}
    for raw in subagent_tools:
        if not raw.startswith("mcp__"):
            continue
        parts = raw.split("__", 2)
        srv = parts[1]
        if len(parts) == 2 or parts[2] in ("", "*"):
            whole.add(srv)
        else:
            specific.setdefault(srv, set()).add(parts[2])

    kept_servers = {
        name: cfg for name, cfg in given.servers.items()
        if tool_server(name) in whole or tool_server(name) in specific
    }
    allowed_servers = frozenset(s for s in given.allowed_servers if s in whole)
    denied_set = set(given.denied_tools)
    allowed_tools: list[str] = []
    for rule in given.allowed_tools:
        if not rule.startswith("mcp__"):
            continue
        parts = rule.split("__", 2)
        srv = parts[1]
        if srv in whole:
            allowed_tools.append(rule)
        elif srv in specific and len(parts) == 3 and parts[2] in specific[srv]:
            allowed_tools.append(rule)
    for srv, tools in sorted(specific.items()):
        if srv in whole or srv not in given.allowed_servers:
            continue
        for tool in sorted(tools):
            rule = f"mcp__{srv}__{tool}"
            if rule not in denied_set and rule not in allowed_tools:
                allowed_tools.append(rule)

    kept_harness_servers: dict[str, dict] = {}
    harness_narrowed: set[str] = set()
    for name, cfg in ((harness_mcp or {}).get("mcpServers") or {}).items():
        srv = tool_server(name)
        if srv in whole:
            kept_harness_servers[name] = cfg
        elif srv in specific:
            kept_harness_servers[name] = cfg
            harness_narrowed.add(srv)
            for tool in sorted(specific[srv]):
                rule = f"mcp__{srv}__{tool}"
                if rule not in denied_set and rule not in allowed_tools:
                    allowed_tools.append(rule)

    kept_srv_ids = {tool_server(n) for n in kept_servers} | {tool_server(n) for n in kept_harness_servers}
    denied_tools = [
        d for d in given.denied_tools
        if not d.startswith("mcp__") or d.split("__", 2)[1] in kept_srv_ids
    ]
    narrowed = (
        frozenset(s for s in given.narrowed if s in kept_srv_ids)
        | frozenset(s for s in specific if s not in whole and s in kept_srv_ids)
        | harness_narrowed
    )
    filtered_given = Granted(
        servers=kept_servers,
        allowed_tools=allowed_tools,
        denied_tools=denied_tools,
        allowed_servers=allowed_servers,
        narrowed=narrowed,
    )
    filtered_harness = {"mcpServers": kept_harness_servers} if kept_harness_servers else None
    return filtered_given, filtered_harness


def local_endpoint(config: AssistantConfig, model: str | None, base: str | None, token: str | None) -> LocalEndpoint:
    """Where a process of a local model (``local/<id>``) reaches it: Claub's proxy at *base* with *token*, and the
    model's limits from ``claub.yaml`` ``local_models``. ``ConfigurationError`` when the instance has no such model."""
    local = config.local_models or {}
    name = cli_model_of(model)
    spec = (local.get("models") or {}).get(name or "")
    if spec is None:
        known = ", ".join(f"local/{m}" for m in (local.get("models") or {})) or "none"
        raise ConfigurationError(f"This instance has no local model {name!r} (claub.yaml local_models; it has {known}).")
    if base is None or token is None:
        raise ConfigurationError("A local model needs Claub's local model proxy, which this process cannot reach.")
    return LocalEndpoint(base_url=base, token=token, model=name, label=spec["label"], context=spec["context"],
                         output=spec["output"], vision=bool(spec.get("vision")))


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
    hidden_roots: Sequence[Path] = (),
    local_base: str | None = None,
    local_token: str | None = None,
    include_subagents: bool = True,
    subagent_tools: Sequence[str] | None = None,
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
    problem = refusal(model, config.providers) or private_refusal(
        config.machines, settings.machine if settings else None, provider_for(model).name, model)
    if problem:
        raise ConfigurationError(problem)
    machine = settings.machine if settings else None
    process_cls = provider_for(model).process_class()
    extra: dict = {}
    if provider_for(model) is LOCAL:
        extra["local"] = local_endpoint(config, model, local_base, local_token)
        if is_private(config.machines, machine):
            # A private machine runs OpenCode on itself; anywhere else Claude Code (``providers.local``).
            from .opencode_process import OpenCodeProcess  # noqa: PLC0415

            process_cls = OpenCodeProcess
    return process_cls(
        **extra,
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
        browser_profile=browser.profile_for(name, settings),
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
        hidden_roots=hidden_roots,
        include_subagents=include_subagents,
        subagent_tools=subagent_tools,
    )


class ProcessBuilder:
    """Builds the processes of an instance's conversations from their topics' settings (``build_process``), and
    tells which of their settings a live process was started with (``fingerprint``)."""

    def __init__(
        self,
        *,
        config: AssistantConfig,
        store: Store,
        layout: Layout,
        config_dir: Path | None,
        mcp_config: Path | None,
        all_skills: list[str],
        process_factory: Callable[..., AgentProcess] | None,
        settings_for: Callable[..., ResolvedSettings | None],
        models: ModelChoice,
        usage: UsageTracker,
    ) -> None:
        """*settings_for* gives a conversation's resolved topic settings (``AgentRuntime.settings_for``), *models*
        its model and effort, and *usage* hears every process's rate-limit reports.

        *process_factory* (the conformance server, tests) builds every process in place of the CLI:
        ``factory(agent, conv, voice=, debug=, call_context=)``.
        """
        self.config = config
        self.store = store
        self.layout = layout
        self.config_dir = config_dir
        # The machines whose run folder this builder has reset (``_machine_run_dir``).
        self._machine_runs: set[str] = set()
        self.mcp_config = mcp_config
        self.all_skills = all_skills
        self.process_factory = process_factory
        self._settings_for = settings_for
        self.models = models
        self.usage = usage
        # The embedded MCP server's port, for the harness entries (``ClaubCore`` sets its own).
        self.mcp_port = int(os.environ.get("CLAUB_MCP_PORT") or 9400)
        # The instance's harness servers (``features.harness_of``; ``ClaubCore`` sets its features'): every
        # process gets an entry for each, a subagent's only for those that allow it.
        self.harness: list[HarnessServer] = []
        # The hosted pages (``pages.PageHost``), set by the app connector that serves them; None elsewhere.
        # With it, processes get the ``pages`` harness server and a voice copy is told which pages are open.
        self.pages: Any = None
        # The remote ports (``REMOTE_PORTS``) of remote processes, by port: the process holding it (None while it
        # is being built). A port is free again once its process no longer holds it (``holds_remote_port``).
        self._remote_ports: dict[int, AgentProcess | None] = {}

    def server_names(self, machine: str | None) -> list[str]:
        """The connections a topic can be granted: the instance's and machine's, then the user's own the CLI reported
        (``Topics.reported``; none on generated config, where ``--strict-mcp-config`` loads no others)."""
        defined = self.connections(machine)
        return list(defined) + sorted(self.reported_servers(defined))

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
        settings = self._settings_for(agent, conv)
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

    def hidden_roots(self, machine: str | None) -> list[Path]:
        """The folders a process of *machine* (None: an agent's) never reads: every other private machine's
        (``machines.is_private``)."""
        return [self.layout.machine_dir(name) for name in self.config.machines
                if is_private(self.config.machines, name) and name != machine]

    def machine_host(self, settings: ResolvedSettings | None) -> str | None:
        """The SSH host a topic with *settings* runs on: its machine's (``claub.yaml`` ``machines``), None for an
        agent's. A machine no longer configured raises ``ConfigurationError``, which fails the turn naming it."""
        try:
            return host_of(self.config.machines, settings.machine if settings else None)
        except MissingMachine as exc:
            raise ConfigurationError(str(exc)) from None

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

    def topic_chain(self, settings: ResolvedSettings | None) -> list[ChainTopic]:
        """The topic chain from the top-level topic down (the root container has no files)."""
        chain = settings.chain[1:] if settings else ()
        machine = settings.machine if settings else None
        return [ChainTopic(t.title, t.folder, top_level=t.parent_id == settings.chain[0].id, machine=machine)
                for t in chain]

    def subagent_defs(self, agent: str, conv: str) -> dict[str, SubagentDef]:
        """Saved subagent definitions in *conv*'s topic chain, nearest topic winning a name."""
        settings = self._settings_for(agent, conv)
        workspace = self.layout.workspace_dir
        if not workspace.is_dir():
            return {}
        return load_subagents(workspace, self.topic_chain(settings) or [ChainTopic(agent)])

    def _subagent_def(self, agent: str, conv: str, topic_chain: list[ChainTopic] | None) -> SubagentDef | None:
        """The saved ``SubagentDef`` for subagent conversation *conv*, if it was started from one."""
        conversation = self.store.conversations.get(conv)
        if conversation is None or conversation.parent_id is None:
            return None
        message = self.store.messages.subagent_card(conversation.parent_id, conv)
        if message is None:
            return None
        try:
            card = json.loads(message.subagent or "")
        except ValueError:
            return None
        name = card.get("subagent") if isinstance(card, dict) else None
        if not isinstance(name, str) or not name:
            return None
        workspace = self.layout.workspace_dir
        if not workspace.is_dir():
            return None
        return load_subagents(workspace, topic_chain or [ChainTopic(agent)]).get(name)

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
        settings = self._settings_for(agent, conv)
        if not voice and self._ephemeral(conv, settings):
            call_context = "\n\n".join(p for p in (KEEP_INSTRUCTIONS, call_context) if p)
        workspace = self.layout.workspace_dir
        topic_chain = self.topic_chain(settings) or None
        subagent_def = self._subagent_def(agent, conv, topic_chain)
        if subagent_def is not None:
            call_context = "\n\n".join(p for p in (_subagent_role_instructions(subagent_def), call_context) if p)
        if self.process_factory is not None:
            return self.process_factory(agent, conv, voice=voice, debug=debug, call_context=call_context)
        machine = settings.machine if settings else None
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
                                  voice=voice, quiet=quiet, host=host, port=port,
                                  subagent_tools=subagent_def.tools if subagent_def is not None else None)
        except BaseException:
            if port is not None:
                del self._remote_ports[port]
            raise
        if port is not None:
            self._remote_ports[port] = process
        return process

    def _ephemeral(self, conv: str, settings: ResolvedSettings | None) -> bool:
        """Whether *conv* is ephemeral, or will be once made (a prepared process has no conversation yet); a
        subagent's always is, and is not asked."""
        conversation = self.store.conversations.get(conv)
        if conversation is None:
            return bool(settings and settings.ephemeral)
        return conversation.ephemeral and conversation.parent_id is None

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
        host: str | None, port: int | None, subagent_tools: Sequence[str] | None = None,
    ) -> AgentProcess:
        identity = self._identity(agent, conv, settings, port=port)
        given = self.granted(agent, settings, identity)
        if subagent_tools is not None:
            given, identity["harness_mcp"] = filter_mcp_for_subagent(given, identity["harness_mcp"], subagent_tools)
        conversation = self.store.conversations.get(conv)
        is_subagent = conversation is not None and conversation.parent_id is not None
        is_remote = host is not None and port is not None
        remote = None
        read_roots = self.layout.read_roots(agent, remote=is_remote)
        on_tools = self.store.topics.learn_tools
        config_dir = self.config_dir
        if is_remote:
            remote = Remote(host, self.layout.ssh_config, port, self.mcp_port)
            # Its private files and skills go to its machine's own run folder, all the machine sees of Claub's.
            config_dir = self._machine_run_dir(settings.machine)
            given, skipped = without_stdio(given, machine_servers=self.machine_servers(settings.machine))
            if skipped:
                log.info("Remote %s for %s (%s): not passing its stdio servers %s", host, agent, conv,
                         ", ".join(skipped))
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
                                self.config, settings, self.models.conversation_voice_model(conv),
                                backend=backend_of(self.models.effective_model(agent, conv)),
                                private=is_private(self.config.machines, settings.machine if settings else None),
                            ) if voice
                            else self.models.conversation_model(conv)),
            debug=quiet,
            hooks_enabled=not quiet,
            # A voice copy answers fast: medium, unless the conversation (2.38) or its topic (2.39) names its calls' effort.
            effort_override=(self.models.conversation_voice_effort(conv, settings) if voice
                             else self.models.conversation_effort(conv)),
            model_efforts=self.models.model_efforts(),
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
            # The private machines' folders, unless it is in one of them.
            hidden_roots=self.hidden_roots(settings.machine if settings else None),
            # A local model's requests go through the proxy on the embedded server (``local_llm``).
            local_base=f"http://127.0.0.1:{port or self.mcp_port}/llm/{conv}",
            local_token=self.harness_auth.token(agent, conv),
            # Every process reports, remote ones too: a remote machine's processes run on the same
            # subscription as the instance's, so their rate-limit reports count toward the same windows.
            on_rate_limit=self.usage.observe,
            include_subagents=not is_subagent,
            subagent_tools=subagent_tools,
            **identity,
        )

    def machine_servers(self, machine: str | None) -> dict[str, dict]:
        return self.config.machines.get(machine, {}).get("mcp_servers", {})

    def connections(self, machine: str | None = None) -> dict[str, dict]:
        """The configured servers for a topic, including any overrides on its machine."""
        scoped = self.machine_servers(machine)
        if self.mcp_config is None:
            return dict(scoped)
        try:
            instance = json.loads(self.mcp_config.read_text()).get("mcpServers", {})
        except (OSError, ValueError):
            log.exception("Could not read the MCP config %s", self.mcp_config)
            return dict(scoped)
        return {**instance, **scoped}

    def granted(self, agent: str, settings: ResolvedSettings | None, identity: dict) -> Granted:
        """What the topic's grants give a process of *agent*, with its servers' references filled in."""
        ids = {
            "CLAUB_AGENT_NAME": agent,
            "CLAUB_CONVERSATION_ID": identity.get("conversation_id"),
            "CLAUB_TOPIC_ID": identity.get("topic_id"),
            browser.PROFILE_ENV: browser.profile_for(agent, settings),
            **(identity.get("layout_env") or {}),
        }
        definitions = self.connections(settings.machine if settings else None)
        return granted(definitions, settings.grants if settings else None, reference_env(ids), ids,
                       known=self.store.topics.known_tools(), reported=self.reported_servers(definitions))

    def fingerprint(self, agent: str, conv: str) -> Fingerprint:
        """What a process of *conv* is started with that a change must restart it for.

        Its model and effort, its topic's grants, its browser profile and the remote it runs on.
        Instructions are left out: an edit is picked up at the next natural start.
        """
        settings = self._settings_for(agent, conv)
        grants = settings.grants if settings else None
        return Fingerprint(
            self.models.effective_model(agent, conv),
            self.models.effective_effort(agent, conv),
            json.dumps(grants, sort_keys=True),
            browser.profile_for(agent, settings),
            settings.machine if settings else None,
        )

    def _identity(self, agent: str, conv: str, settings: ResolvedSettings | None, *, port: int | None = None) -> dict:
        """What tells a process of *agent* which conversation it runs, for ``build_agent_process``. A remote
        process reaches the harness servers at its remote *port*, forwarded to the embedded server here."""
        layout_env = self.layout.env(settings.topic.id if settings is not None else None)
        conversation = self.store.conversations.get(conv)
        # A subagent gets only the servers that allow it (``HarnessServer.subagents``): it neither schedules,
        # reaches the user nor starts subagents of its own. Only a machine's topics get ``machines_only`` ones.
        subagent = conversation is not None and conversation.parent_id is not None
        # Its tools have saved passwords typed (``passwords``) and ask the user for secrets through the app
        # (``secret_requests``; without the app that request is answered "unavailable").
        layout_env.update(secret_env(port or self.mcp_port, conv, self.harness_auth.token(agent, conv)))
        return {
            "conversation_id": conv,
            "topic_id": settings.topic.id if settings is not None else None,
            "layout_env": layout_env,
            "harness_mcp": harness_mcp_config(port or self.mcp_port, self.harness_auth, agent, conv,
                                              [s for s in self.harness if (s.subagents or not subagent)
                                               and (not s.machines_only or (settings and settings.machine))]),
        }

    def build_voice_process(self, agent: str, conv: str) -> AgentProcess:
        """A separate process for a voice call in conversation *conv*: no session kept, no lifecycle hooks."""
        return self.build_process(agent, conv, voice=True)
