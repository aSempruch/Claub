"""What an instance runs: its features, chosen once at startup.

A feature owns its own wiring: the harness MCP servers it mounts on the embedded server
(``harness_servers``), the app routes it serves (``app_routes``, only on an instance with the app), and
what it starts and stops. ``default_features(config)`` is the one place the config's switches are read;
after startup nothing asks the config whether a part is on: a part that is off is simply not there.
``ClaubCore.feature(Type)`` finds one. A fork adds its own beside them (``instance.build``).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    import fastmcp
    from starlette.routing import BaseRoute

    from claude_assistant.app_connector import AppConnector
    from claude_assistant.claub_core import ClaubCore
    from claude_assistant.config import AssistantConfig, HeartbeatConfig
    from claude_assistant.heartbeat import HeartbeatLoop
    from claude_assistant.message_router import ClaudeRouter
    from claude_assistant.continuations import ContinuationLane
    from claude_assistant.pages import PageHost
    from claude_assistant.passwords import Passwords
    from claude_assistant.phone_calls import PhoneCalls
    from claude_assistant.scheduler import Scheduler

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HarnessServer:
    """One harness MCP server a feature mounts on the embedded server, and which processes get its entry."""

    name: str                 # the MCP server name agents see (``schedules``, ``reach``…)
    path: str                 # mount path on the embedded server (``/reach``; schedules keeps ``/``)
    subagents: bool           # whether a subagent's process gets it too
    # Builds the server once the core runs (the embedded server's start); its ``http_app`` serves ``/mcp``.
    create: Callable[[ClaubCore], fastmcp.FastMCP] = field(compare=False, repr=False)
    machines_only: bool = False  # whether only the processes of a machine's topics get it

    @property
    def url_path(self) -> str:
        """Where a process reaches it: the mount path's ``/mcp``."""
        return self.path.rstrip("/") + "/mcp"


class FeatureClash(ValueError):
    """Two features, or a feature and a configured ``mcp_servers`` entry, use one name: the instance does not start."""


class Feature:
    """A part of an instance. Every hook is optional; ``name`` is unique among an instance's features."""

    name: str = ""

    def harness_servers(self) -> list[HarnessServer]:
        """The harness MCP servers this feature mounts (known before the core runs: processes are built from it)."""
        return []

    def app_routes(self, connector: AppConnector) -> list[BaseRoute]:
        """Routes the app connector serves after protocol v2's own, asked once as it is made, only on an instance
        with the app; a route that needs v2's authorization wraps itself with ``connector.v2.authorize``."""
        return []

    async def start(self, core: ClaubCore) -> None:
        """Called once from ``ClaubCore.start``, in the features' order, before the connectors run."""

    async def stop(self) -> None:
        """Called once at shutdown, in reverse order, before the runtime stops its processes."""


F = TypeVar("F", bound=Feature)


def find(features: Iterable[Feature], kind: type[F]) -> F | None:
    """The feature of type *kind* among *features*, or None."""
    return next((f for f in features if isinstance(f, kind)), None)


def harness_of(features: Iterable[Feature]) -> list[HarnessServer]:
    """Every harness server *features* mount, in their order."""
    return [server for feature in features for server in feature.harness_servers()]


def check_names(features: Sequence[Feature], configured: Iterable[str]) -> None:
    """``FeatureClash`` when two features share a name, or a harness server's name is another's or a configured
    ``mcp_servers`` entry's."""
    seen: dict[str, str] = {}
    for feature in features:
        if feature.name in seen:
            raise FeatureClash(f"two features are named {feature.name!r}")
        seen[feature.name] = feature.name
    configured = set(configured)
    servers: dict[str, str] = {}
    for feature in features:
        for server in feature.harness_servers():
            if server.name in servers:
                raise FeatureClash(f"the features {servers[server.name]!r} and {feature.name!r} both mount a "
                                   f"harness server named {server.name!r}")
            if server.name in configured:
                raise FeatureClash(f"the feature {feature.name!r} mounts a harness server named {server.name!r}, "
                                   "which mcp_servers in claub.yaml also defines")
            servers[server.name] = feature.name


# --- The always-on harness servers ---


class Memory(Feature):
    """The ``memory`` server: an agent's notes, search and history."""

    name = "memory"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("memory", "/memory", subagents=True, create=_memory_server)]


def _memory_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.memory_server import create_memory_server  # noqa: PLC0415

    runtime = core.runtime
    return create_memory_server(runtime.archives, runtime.layout, runtime.known, auth=runtime.builder.harness_auth)


class Voice(Feature):
    """The ``voice`` server: join a call, and a voice copy's requests to its text-channel self."""

    name = "voice"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("voice", "/voice", subagents=True, create=_voice_server)]


def _voice_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.embedded_mcp import create_voice_server  # noqa: PLC0415

    # With a connector that has a voice channel, the voice tools exist when one is configured; without one, when
    # a connector can ring the user.
    channel = core.voice_channel_connector() is not None
    voice = bool(core.config.voice_channel_id) if channel else core.ringing_connector() is not None
    calls = core.voice
    return create_voice_server(
        core.runtime.known, calls.start_voice if voice else None, calls.voice_request if voice else None,
        calls.text_self_status if voice else None, phone=not channel, auth=core.runtime.builder.harness_auth)


class Topics(Feature):
    """The ``topics`` server: an agent's topic, its chain and children."""

    name = "topics"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("topics", "/topics", subagents=True, create=_topics_server)]


def _topics_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.topics_server import create_topics_server  # noqa: PLC0415

    return create_topics_server(core.runtime, core.runtime.known, auth=core.runtime.builder.harness_auth)


class PasswordManager(Feature):
    """The ``passwords`` server and the logins behind it (``passwords``), which the secret endpoint types from."""

    name = "passwords"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("passwords", "/passwords", subagents=True, create=_passwords_server)]

    @staticmethod
    def book(core: ClaubCore) -> Passwords:
        from claude_assistant.passwords import DB_NAME, Passwords  # noqa: PLC0415

        return Passwords(core.runtime.layout.data_dir / DB_NAME)


def _passwords_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.passwords_server import create_passwords_server  # noqa: PLC0415

    return create_passwords_server(PasswordManager.book(core), core.runtime.known,
                                   auth=core.runtime.builder.harness_auth)


class Subagents(Feature):
    """The ``subagents`` server (``core.subagents``); a subagent's own process does not get it."""

    name = "subagents"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("subagents", "/subagents", subagents=False, create=_subagents_server)]


def _subagents_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.subagents_server import create_subagents_server  # noqa: PLC0415

    return create_subagents_server(core.subagents, core.runtime.known, auth=core.runtime.builder.harness_auth)


# --- Chosen by the config ---


class Phone(Feature):
    """Phone calls agents make for the user (``phone_calls``), with the credentials file ``CLAUB_PHONE_CREDENTIALS``
    names; not for a subagent's process, which has no one to pass a question to."""

    name = "phone"

    def __init__(self, credentials: Path) -> None:
        self._credentials = credentials
        self.calls: PhoneCalls | None = None  # made at start

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("phone", "/phone", subagents=False, create=self._server)]

    def _server(self, core: ClaubCore) -> fastmcp.FastMCP:
        from claude_assistant.phone_server import create_phone_server  # noqa: PLC0415

        return create_phone_server(self.calls, core.runtime.known, auth=core.runtime.builder.harness_auth)

    async def start(self, core: ClaubCore) -> None:
        from claude_assistant.phone_calls import Line, PhoneCalls  # noqa: PLC0415

        self.calls = PhoneCalls(core, Line.load(self._credentials))
        await self.calls.hang_up_leftover()

    async def stop(self) -> None:
        if self.calls is not None:
            await self.calls.close()


class Schedules(Feature):
    """Schedules and continuations: the ``Scheduler``, the ``ContinuationLane``, the ``schedules`` server and,
    for machines' topics, the ``restart`` one (neither for a subagent's process), and the resume after the usage limit (``runtime.on_limited``). Without it the app lists no
    schedules and ``/schedules`` answers 503."""

    name = "schedules"

    def __init__(self) -> None:
        # Made at start.
        self.scheduler: Scheduler | None = None
        self.continuations: ContinuationLane | None = None

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("schedules", "/", subagents=False, create=self._server),
                HarnessServer("restart", "/restart", subagents=False, create=self._restart_server, machines_only=True)]

    def _restart_server(self, core: ClaubCore) -> fastmcp.FastMCP:
        from claude_assistant.mcp_server import create_restart_server  # noqa: PLC0415

        return create_restart_server(core.runtime.store, self.continuations, auth=core.runtime.builder.harness_auth)

    def _server(self, core: ClaubCore) -> fastmcp.FastMCP:
        from claude_assistant.mcp_server import create_mcp_server  # noqa: PLC0415

        return create_mcp_server(
            core.schedule_store, self.scheduler, notify=core.notify, history=core.firing_history,
            quiet=core.config.quiet_hours, auth=core.runtime.builder.harness_auth, continuations=self.continuations,
        )

    async def start(self, core: ClaubCore) -> None:
        from claude_assistant.continuations import ContinuationLane  # noqa: PLC0415
        from claude_assistant.scheduler import Scheduler  # noqa: PLC0415

        self.scheduler = Scheduler(
            core.schedule_store,
            core.scheduled_turns.handle_scheduled,
            valid_agents=core.runtime.known,
            history=core.firing_history,
            health=core.health,
            report_missed=core._report_missed,
            report_agents=core._agents_without_heartbeat,
            quiet=core.config.quiet_hours,
        )
        self.scheduler.start()
        # Rows that waited for this start fire once the connectors can post; the others at their time.
        self.continuations = ContinuationLane(
            core.runtime.store, core.scheduled_turns.handle_continuation, started_at=core._started_at,
            health=core.health, ready=core.connectors_ready,
        )
        self.continuations.start()
        core.runtime.on_limited = core.continue_after_limit

    async def stop(self) -> None:
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.continuations is not None:
            self.continuations.stop()


class Reach(Feature):
    """Reminders that climb on their own: the ``reach`` server (``reach_user``, ``list_reminders``; not for a
    subagent's process) and the escalation loop (``ReachEngine.escalate_reminders``)."""

    name = "reach"

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("reach", "/reach", subagents=False, create=_reach_server)]

    async def start(self, core: ClaubCore) -> None:
        self._task = asyncio.create_task(core.reach_engine.escalate_reminders())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()


def _reach_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.reach_server import create_reach_server  # noqa: PLC0415

    return create_reach_server(core, auth=core.runtime.builder.harness_auth)


class Pages(Feature):
    """Hosted pages: the ``PageHost`` (made with the app connector, beside its files in ``data/``), its routes and
    the ``pages`` server. With it a voice copy is told which pages are open (``ProcessBuilder.pages``)."""

    name = "pages"

    def __init__(self) -> None:
        # Made with the app connector (``app_routes``).
        self.host: PageHost | None = None

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("pages", "/pages", subagents=True, create=self._server)]

    def _server(self, core: ClaubCore) -> fastmcp.FastMCP:
        from claude_assistant.pages_server import create_pages_server  # noqa: PLC0415

        return create_pages_server(self.host, core.runtime.known, auth=core.runtime.builder.harness_auth)

    def app_routes(self, connector: AppConnector) -> list[BaseRoute]:
        from claude_assistant.pages import FilePolicy, PageHost  # noqa: PLC0415

        core = connector.core
        layout = core.runtime.layout
        self.host = PageHost(core.runtime.store, connector.files.dir.parent / "pages", core.config.app_url,
                             workspace=layout.workspace_dir, roots=layout.agent_file_roots,
                             policy=FilePolicy.of(core.runtime.builder.config_dir))
        core.runtime.builder.pages = self.host
        return self.host.routes(connector.v2.authorize)


# How often the heartbeat loops are brought in line with the open top-level topics (``Heartbeat.follow_topics``).
TOPICS_FOLLOW_S = 60
# The heartbeat loops' own lines, under the name they have always been logged with.
_heartbeat_log = logging.getLogger("claude_assistant.claub_core")


class Heartbeat(Feature):
    """One heartbeat loop per open top-level topic whose ``heartbeat.enabled`` (a topic setting) is on, and the
    follower that keeps them in line with the topics. A loop checks missed one-shots only with ``Schedules``."""

    name = "heartbeat"

    def __init__(self) -> None:
        self.core: ClaubCore | None = None  # set at start
        self.tasks: dict[str, asyncio.Task] = {}
        # Keeps ``tasks`` in line with the open top-level topics.
        self._follower: asyncio.Task | None = None

    async def start(self, core: ClaubCore) -> None:
        self.core = core
        self.follow()
        self._follower = asyncio.create_task(self.follow_topics())
        self._follower.add_done_callback(partial(core._report_stopped, "heartbeats"))

    async def stop(self) -> None:
        if self._follower is not None:
            self._follower.cancel()
        for task in self.tasks.values():
            task.cancel()

    def follow(self) -> None:
        """One heartbeat loop per open top-level topic with its heartbeat on: start the missing ones (a topic made,
        reopened or given a heartbeat while Claub runs) and stop the ones no longer wanted (closed, or turned off)."""
        runtime = self.core.runtime
        wanted = {name: hb for name in runtime.labels() if (hb := runtime.heartbeat_config(name)).enabled}
        for name in [n for n in self.tasks if n not in wanted or self.tasks[n].done()]:
            task = self.tasks.pop(name)
            if not task.done():
                _heartbeat_log.info("Stopping the heartbeat loop of %s", name)
                task.cancel()
        started = [name for name in wanted if name not in self.tasks]
        for name in started:
            self.tasks[name] = asyncio.create_task(self._loop(name, wanted[name]).run())
        if started:
            _heartbeat_log.info("Started %d heartbeat loop(s): %s", len(started), ", ".join(started))

    def _loop(self, name: str, hb: HeartbeatConfig) -> HeartbeatLoop:
        from claude_assistant.heartbeat import HeartbeatLoop  # noqa: PLC0415

        core = self.core
        return HeartbeatLoop(
            agent_name=name,
            median_minutes=hb.median_minutes,
            store=core.schedule_store,
            history=core.firing_history,
            escalate=core.scheduled_turns.handle_heartbeat_escalation,
            archive=core.runtime.archives.get(name),
            tidy=core.scheduled_turns.handle_memory_tidy,
            quiet=core.config.quiet_hours,
            health=core.health,
            schedules=core.feature(Schedules) is not None,
        )

    async def follow_topics(self) -> None:
        """Every ``TOPICS_FOLLOW_S``, bring the heartbeat loops in line with the top-level topics (``follow``);
        topics change from the app, the agents' topics server and the admin CLI alike. A failed pass is reported."""
        try:
            while True:
                await asyncio.sleep(TOPICS_FOLLOW_S)
                try:
                    self.follow()
                except Exception as exc:
                    _heartbeat_log.exception("Following the topics' heartbeats failed")
                    self.core.health.fail("heartbeats", f"{type(exc).__name__}: {exc}")
                else:
                    self.core.health.ok("heartbeats")
        except asyncio.CancelledError:
            return


class Titles(Feature):
    """Generated titles: a new conversation (app) or thread (Discord) named by the small model after its provisional
    title, its first words. Without it the provisional title stays, with no model call."""

    name = "titles"


class Router(Feature):
    """The message router: the small model picks the topic of a message sent without one (``POST /route``).
    Without it ``message_router.NoRouter`` sends such a message to the default topic."""

    name = "router"

    def router(self, core: ClaubCore) -> ClaudeRouter:
        from claude_assistant.message_router import ClaudeRouter  # noqa: PLC0415

        return ClaudeRouter(core.small_model, generated=core.runtime.builder.generated,
                            providers=core.config.providers)


def default_features(config: AssistantConfig) -> list[Feature]:
    """The built-in features *config* chooses: the one place its switches are read.

    In the order their harness servers appear in a process's MCP config; each topic's ``heartbeat.enabled`` stays
    its own setting (``Heartbeat``).
    """
    # The reminders (reach) climb on their own like schedules fire, so schedules.enabled covers both;
    # without the app there is no phone to reach.
    from claude_assistant.phone_calls import credentials_path  # noqa: PLC0415

    schedules = config.schedules_enabled
    phone = credentials_path()
    return [
        *([Schedules()] if schedules else []),
        Memory(),
        Voice(),
        Topics(),
        *([Reach()] if config.app_enabled and schedules else []),
        # Only where the app hosts pages (app.url, which their links, CSP and the Origin check need).
        *([Pages()] if config.app_enabled and config.app_url else []),
        PasswordManager(),
        Subagents(),
        # A secret of the deployment, like the push credentials: the environment names its file.
        *([Phone(phone)] if phone else []),
        Heartbeat(),
        *([Titles()] if config.titles_enabled else []),
        *([Router()] if config.router_enabled else []),
    ]
