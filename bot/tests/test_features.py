"""Features: what an instance runs, chosen at startup; each mounts its harness servers and starts and stops."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import fastmcp
import pytest

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.embedded_mcp import HARNESS_SERVERS
from claude_assistant.features import (
    Feature, FeatureClash, HarnessServer, Heartbeat, Memory, Router, Subagents, Titles, Topics, Voice,
    default_features, harness_of,
)
from claude_assistant.store import Store
from tests.fakes import FakeConnector, make_topics

AGENTS = ("main",)


class Extra(Feature):
    """A fork's feature: one harness server, *subagents* says whether a subagent gets it."""

    def __init__(self, name: str = "extra", *, server: str | None = None, subagents: bool = True,
                 events: list | None = None) -> None:
        self.name = name
        self._server = server or name
        self._subagents = subagents
        self.events = events if events is not None else []
        self.core: ClaubCore | None = None

    def harness_servers(self) -> list[HarnessServer]:
        return [HarnessServer(self._server, f"/{self._server}", subagents=self._subagents, create=self._create)]

    @staticmethod
    def _create(core: ClaubCore) -> fastmcp.FastMCP:
        return fastmcp.FastMCP(name="claub-extra")

    async def start(self, core: ClaubCore) -> None:
        self.core = core
        self.events.append(("start", self.name, core._started))

    async def stop(self) -> None:
        self.events.append(("stop", self.name))


def _core(tmp_path: Path, features: list[Feature], *, config: AssistantConfig | None = None,
          mcp_servers: dict | None = None) -> ClaubCore:
    config = config or AssistantConfig()
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, AGENTS, channels={"main": "100"})
    mcp_config = None
    if mcp_servers is not None:
        mcp_config = tmp_path / "mcp.json"
        mcp_config.write_text(json.dumps({"mcpServers": mcp_servers}))
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=mcp_config,
                           all_skills=[])
    return ClaubCore(config=config, runtime=runtime, features=features)


def _servers(core: ClaubCore, conv: str) -> dict:
    settings = core.runtime.settings_for("main", conv)
    return core.runtime.builder._identity("main", conv, settings)["harness_mcp"]["mcpServers"]


def test_a_features_server_is_mounted_and_given_to_processes(tmp_path) -> None:
    core = _core(tmp_path, [*default_features(AssistantConfig()), Extra()])
    assert "/extra" in {getattr(r, "path", None) for r in core._build_mcp_app().routes}
    conv = core.runtime.new_conversation("main", "chat")
    entry = _servers(core, conv)["extra"]
    assert entry["url"] == f"http://127.0.0.1:{core.mcp_port}/extra/mcp"
    assert entry["headers"] == core.runtime.builder.harness_auth.headers("main", conv)
    assert core.feature(Extra) is core.features[-1] and core.feature(Memory) is not None


def test_a_subagent_gets_only_the_servers_that_allow_it(tmp_path) -> None:
    core = _core(tmp_path, [Memory(), Extra("mine", subagents=True), Extra("parents", subagents=False)])
    parent = core.runtime.new_conversation("main", "chat")
    topic = core.runtime.store.conversations.get(parent).topic_id
    child = core.runtime.store.conversations.create(topic, "subagent", parent_id=parent).id
    assert list(_servers(core, parent)) == ["memory", "mine", "parents"]
    assert list(_servers(core, child)) == ["memory", "mine"]


def test_the_schedules_server_mounts_at_the_root_after_every_other(tmp_path) -> None:
    core = _core(tmp_path, [*default_features(AssistantConfig()), Extra()])
    mounts = [getattr(r, "path", None) for r in core._build_mcp_app().routes]
    assert mounts[-1] == "" and mounts.index("/extra") < mounts.index("")


@pytest.mark.parametrize("features", [
    [Memory(), Extra("memory")],  # a feature named as another
    [Memory(), Extra("other", server="memory")],  # a server named as another's
])
def test_a_name_used_twice_is_refused(tmp_path, features) -> None:
    with pytest.raises(FeatureClash, match="memory"):
        _core(tmp_path, features)


def test_a_server_named_as_a_configured_mcp_server_is_refused(tmp_path) -> None:
    with pytest.raises(FeatureClash, match="mcp_servers"):
        _core(tmp_path, [Memory(), Extra("notion")], mcp_servers={"notion": {"type": "http", "url": "http://x"}})
    _core(tmp_path / "ok", [Memory(), Extra()], mcp_servers={"notion": {"type": "http", "url": "http://x"}})


@pytest.mark.asyncio
async def test_features_start_in_order_and_stop_in_reverse_before_the_runtime(tmp_path) -> None:
    events: list = []
    core = _core(tmp_path, [Memory(), Extra("first", events=events), Extra("second", events=events)])
    core.attach(FakeConnector(AGENTS))
    stopped_runtime = AsyncMock(side_effect=lambda: events.append(("runtime stopped",)))
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    assert events == [("start", "first", True), ("start", "second", True)]
    with patch.object(core.runtime, "stop_all", stopped_runtime):
        await core.shutdown()
    assert events[2:] == [("stop", "second"), ("stop", "first"), ("runtime stopped",)]


@pytest.mark.parametrize(("config", "names"), [
    (AssistantConfig(), ["schedules", "restart", "memory", "voice", "topics", "passwords", "subagents"]),
    (AssistantConfig(app_enabled=True), ["schedules", "restart", "memory", "voice", "topics", "reach", "passwords", "subagents"]),
    (AssistantConfig(app_enabled=True, app_url="https://claub.example"),
     ["schedules", "restart", "memory", "voice", "topics", "reach", "pages", "passwords", "subagents"]),
    (AssistantConfig(app_enabled=True, app_url="https://claub.example", schedules_enabled=False),
     ["memory", "voice", "topics", "pages", "passwords", "subagents"]),
    (AssistantConfig(schedules_enabled=False), ["memory", "voice", "topics", "passwords", "subagents"]),
    # Pages need the app as well as its URL.
    (AssistantConfig(app_url="https://claub.example"), ["schedules", "restart", "memory", "voice", "topics", "passwords", "subagents"]),
])
def test_default_features_choose_the_servers_by_config(config, names) -> None:
    assert [s.name for s in harness_of(default_features(config))] == names


@pytest.mark.parametrize(("config", "kinds"), [
    (AssistantConfig(), {Heartbeat, Titles, Router}),
    (AssistantConfig(titles_enabled=False), {Heartbeat, Router}),
    (AssistantConfig(router_enabled=False), {Heartbeat, Titles}),
    (AssistantConfig(titles_enabled=False, router_enabled=False), {Heartbeat}),
])
def test_default_features_choose_titles_and_the_router_by_config(config, kinds) -> None:
    assert {type(f) for f in default_features(config)} & {Heartbeat, Titles, Router} == kinds


def test_the_built_in_servers_are_the_names_claub_yaml_may_not_use(monkeypatch) -> None:
    every = AssistantConfig(app_enabled=True, app_url="https://claub.example")
    monkeypatch.setenv("CLAUB_PHONE_CREDENTIALS", "/secrets/phone.json")
    assert sorted(s.name for s in harness_of(default_features(every))) == sorted(HARNESS_SERVERS)
    assert {type(f) for f in default_features(AssistantConfig())} >= {Memory, Voice, Topics, Subagents}


def _build(monkeypatch, tmp_path, features):
    from claude_assistant import instance

    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "agents.yaml").write_text("app_enabled: true\n")
    monkeypatch.setattr(instance, "_resolve_paths", lambda: (tmp_path, config_dir))
    return instance.build(features)


def test_an_entry_point_adds_its_own_feature(monkeypatch, tmp_path) -> None:
    built = _build(monkeypatch, tmp_path, lambda config: [*default_features(config), Extra()])
    try:
        assert built.core.feature(Extra) is built.features[-1] and built.core.features == built.features
        assert "extra" in {s.name for s in built.runtime.builder.harness}
        assert built.app_port is not None and built.discord_token == ""
    finally:
        built.store.close()


def test_a_clashing_feature_stops_the_start(monkeypatch, tmp_path, caplog) -> None:
    with pytest.raises(SystemExit) as exited:
        _build(monkeypatch, tmp_path, lambda config: [*default_features(config), Extra("memory")])
    assert exited.value.code == 2 and "Not starting: two features are named 'memory'" in caplog.text
