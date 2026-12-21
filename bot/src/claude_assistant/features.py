"""What an instance runs: its features, chosen once at startup.

A feature owns its own wiring: the harness MCP servers it mounts on the embedded server
(``harness_servers``), the app routes it serves (``app_routes``, only on an instance with the app), and
what it starts and stops. ``default_features(config)`` is the one place the config's switches are read;
after startup nothing asks the config whether a part is on: a part that is off is simply not there.
``ClaubCore.feature(Type)`` finds one. A fork adds its own beside them (``instance.build``).
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    import fastmcp
    from starlette.routing import BaseRoute

    from claude_assistant.app_connector import AppConnector
    from claude_assistant.claub_core import ClaubCore
    from claude_assistant.config import AssistantConfig

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HarnessServer:
    """One harness MCP server a feature mounts on the embedded server, and which processes get its entry."""

    name: str                 # the MCP server name agents see (``schedules``, ``reach``…)
    path: str                 # mount path on the embedded server (``/reach``; schedules keeps ``/``)
    subagents: bool           # whether a subagent's process gets it too
    # Builds the server once the core runs (the embedded server's start); its ``http_app`` serves ``/mcp``.
    create: Callable[[ClaubCore], fastmcp.FastMCP] = field(compare=False, repr=False)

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
        """Routes the app connector serves after protocol v2's own; asked only on an instance with the app."""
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


class Subagents(Feature):
    """The ``subagents`` server (``core.subagents``); a subagent's own process does not get it."""

    name = "subagents"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("subagents", "/subagents", subagents=False, create=_subagents_server)]


def _subagents_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.subagents_server import create_subagents_server  # noqa: PLC0415

    return create_subagents_server(core.subagents, core.runtime.known, auth=core.runtime.builder.harness_auth)


# --- Chosen by the config ---


class Schedules(Feature):
    """The ``schedules`` server (schedules and continuations); a subagent's process does not get it."""

    name = "schedules"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("schedules", "/", subagents=False, create=_schedules_server)]


def _schedules_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.mcp_server import create_mcp_server  # noqa: PLC0415

    return create_mcp_server(
        core.schedule_store, core._scheduler, notify=core.notify, history=core.firing_history,
        quiet=core.config.quiet_hours, auth=core.runtime.builder.harness_auth, continuations=core._continuations,
    )


class Reach(Feature):
    """The ``reach`` server (``reach_user``, reminders); a subagent's process does not get it."""

    name = "reach"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("reach", "/reach", subagents=False, create=_reach_server)]


def _reach_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.reach_server import create_reach_server  # noqa: PLC0415

    return create_reach_server(core, auth=core.runtime.builder.harness_auth)


class Pages(Feature):
    """Hosted pages: the ``pages`` server."""

    name = "pages"

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer("pages", "/pages", subagents=True, create=_pages_server)]


def _pages_server(core: ClaubCore) -> fastmcp.FastMCP:
    from claude_assistant.pages_server import create_pages_server  # noqa: PLC0415

    return create_pages_server(core.runtime.builder.pages, core.runtime.known, auth=core.runtime.builder.harness_auth)


def default_features(config: AssistantConfig) -> list[Feature]:
    """The built-in features *config* chooses: the one place its switches are read.

    In the order their harness servers appear in a process's MCP config.
    """
    # The reminders (reach) climb on their own like schedules fire, so schedules.enabled covers both;
    # without the app there is no phone to reach.
    schedules = config.schedules_enabled
    return [
        *([Schedules()] if schedules else []),
        Memory(),
        Voice(),
        Topics(),
        *([Reach()] if config.app_enabled and schedules else []),
        # Only where the app hosts pages (app.url, which their links, CSP and the Origin check need).
        *([Pages()] if config.app_enabled and config.app_url else []),
        Subagents(),
    ]
