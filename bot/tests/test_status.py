"""GET /healthz and /status on the embedded MCP app, and ClaubCore.status."""
import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from claude_assistant.features import default_features
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.config import AssistantConfig
from claude_assistant.discord.connector import DiscordConnector
from claude_assistant.embedded_mcp import combine_mcp_apps, status_response
from claude_assistant.integrity import check_databases, claub_databases
from claude_assistant.store import Store
from tests.fakes import FakeConnector, _FakeProcess, _fake_build, damage_archive, linked, make_topics

AGENTS = ("main", "bookworm")

STATUS_KEYS = {
    "instance", "version", "started_at", "uptime_s", "connectors", "processes",
    "turns_running", "turns_queued", "max_processes", "schedules", "db", "backup", "alerts", "health",
}


@pytest.fixture
def config() -> AssistantConfig:
    return AssistantConfig()


def _core(config: AssistantConfig, tmp_path: Path, *, store_path: Path | None = None, **kwargs) -> ClaubCore:
    store = Store.open(store_path or tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, AGENTS, channels={"main": "100", "bookworm": "200"})
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None,
                           all_skills=[])
    return ClaubCore(config=config, runtime=runtime, features=default_features(config), **kwargs)


def _client(core: ClaubCore) -> httpx.AsyncClient:
    """A client of the MCP app's /status, with the instance key (``harness.key``) as its bearer."""
    auth = core.runtime.builder.harness_auth
    app = combine_mcp_apps([], status=core.status, auth=auth)
    key = (core.runtime.layout.data_dir / auth.KEY_FILE).read_text().strip()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://claub",
                             headers={"Authorization": f"Bearer {key}"})


@pytest.mark.asyncio
async def test_healthz_and_status_answer_during_a_turn_with_discord_disconnected(config, tmp_path) -> None:
    """Review focus 5."""
    core = _core(config, tmp_path)
    discord = DiscordConnector(core, "token")  # never logged in: disconnected
    core.attach(discord)
    _FakeProcess.made = []
    release = asyncio.Event()

    def build(**kwargs):
        process = _fake_build(**kwargs)
        process.release, process.busy = release, True  # a turn that runs until released
        return process

    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
            turn = asyncio.create_task(core.runtime.run_turn("main", "long job", conv=linked(core.runtime.store, "main", "discord", "300")))
            await asyncio.sleep(0.01)
            async with _client(core) as client:
                started = time.monotonic()
                health = await client.get("/healthz")
                status = await client.get("/status")
                elapsed = time.monotonic() - started
            assert not turn.done(), "the turn is still running"
            _FakeProcess.made[0].busy = False
            release.set()
            await turn
    finally:
        await core.shutdown()
    assert elapsed < 1
    assert health.status_code == 200 and health.json() == {"ok": True}
    assert status.status_code == 200
    body = status.json()
    assert body["connectors"] == {"discord": False}
    assert body["turns_running"] == 1
    [process] = body["processes"]
    assert process["agent"] == "main" and process["busy"] is True and process["conversation"].startswith("c_")
    assert process["since"] is not None


@pytest.mark.asyncio
async def test_status_shape(config, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUB_INSTANCE", "alan")
    monkeypatch.setenv("CLAUB_VERSION", "abc1234")
    core = _core(config, tmp_path, backup_dir=tmp_path / "backups")
    fake = FakeConnector(AGENTS, like=DiscordConnector)
    fake.connected = lambda: True
    core.attach(fake)
    core.schedule_store.create("main", cron="0 9 * * *", prompt="morning", one_shot=False)
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        core.health.ok("scheduler")
        body = core.status()
    finally:
        await core.shutdown()
    assert set(body) == STATUS_KEYS
    assert body["instance"] == "alan" and body["version"] == "abc1234"
    assert body["started_at"].endswith("+00:00") and body["uptime_s"] >= 0
    assert body["connectors"] == {"discord": True}
    assert body["processes"] == [] and body["turns_running"] == 0
    assert body["turns_queued"] == 0 and body["max_processes"] == 4
    assert body["schedules"]["count"] == 1 and body["schedules"]["next_run"]
    assert body["schedules"]["by_state"] == {"active": 1}
    assert body["db"]["schema_version"] == 25 and body["db"]["size_bytes"] > 0
    assert body["backup"] == {"last": None, "dir": str(tmp_path / "backups")}
    assert body["health"]["scheduler"]["ok"] is True


def test_status_before_start_and_without_backups(config, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_VERSION", raising=False)
    core = _core(config, tmp_path)
    core.attach(FakeConnector(AGENTS))
    body = core.status()
    assert set(body) == STATUS_KEYS
    assert body["version"] is None and body["started_at"] is None and body["uptime_s"] is None
    assert body["backup"] == "disabled"
    assert body["connectors"] == {"fake": None}  # a connector that cannot say
    assert body["schedules"] == {"count": 0, "next_run": None, "by_state": {}, "continuations_pending": 0}


def test_a_failing_part_of_the_status_does_not_take_the_rest(config, tmp_path) -> None:
    core = _core(config, tmp_path)
    core.attach(FakeConnector(AGENTS))
    core.runtime.live = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    body = core.status()
    assert body["processes"] == {"error": "RuntimeError: boom"}
    assert body["turns_running"] is None
    assert body["backup"] == "disabled"


def test_status_response_never_raises() -> None:
    def broken():
        raise RuntimeError("boom")

    response = status_response(broken)
    assert response.status_code == 500 and b"boom" in response.body


@pytest.mark.asyncio
async def test_a_damaged_archive_at_startup_shows_in_status(config, tmp_path) -> None:
    """Review focus 2, the /status half."""
    damage_archive(tmp_path / "data" / "claub.sqlite3")
    core = _core(
        config, tmp_path, integrity=check_databases(claub_databases(tmp_path / "data")),
        store_path=tmp_path / "elsewhere.sqlite3",
    )
    core.attach(FakeConnector(AGENTS))
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
    try:
        async with _client(core) as client:
            body = (await client.get("/status")).json()
    finally:
        await core.shutdown()
    assert body["health"]["integrity"]["ok"] is False
    assert body["health"]["integrity"]["error"].startswith("claub.sqlite3: ")


@pytest.mark.asyncio
async def test_healthz_without_a_status_and_old_paths_404(tmp_path) -> None:
    from claude_assistant.embedded_mcp import HarnessAuth
    app = combine_mcp_apps([], auth=HarnessAuth.load_or_create(tmp_path))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://claub") as client:
        assert (await client.get("/healthz")).json() == {"ok": True}
        assert (await client.get("/status")).status_code == 404
        assert (await client.get("/agents/main/mcp")).status_code == 404


def test_discord_connected_reflects_the_client(config, tmp_path) -> None:
    core = _core(config, tmp_path)
    discord = DiscordConnector(core, "token")
    assert discord.connected() is False
    with patch.object(discord._client, "is_ready", return_value=True):
        assert discord.connected() is True


@pytest.mark.asyncio
async def test_a_startup_notice_waits_for_discord_to_connect(config, tmp_path) -> None:
    core = _core(config, tmp_path)
    discord = DiscordConnector(core, "token")
    core.attach(discord)
    sent = []

    async def notify(agent, text):
        sent.append((agent, text))

    discord.notify = notify
    alert = asyncio.create_task(core.alert("Claub claub: integrity is failing: x"))
    await asyncio.sleep(0.02)
    assert sent == [] and not alert.done()
    discord._first_ready.set()  # on_ready
    await asyncio.wait_for(alert, 1)
    assert sent == [("main", "Claub claub: integrity is failing: x")]
