"""The embedded MCP app's mounts and the voice server."""
from __future__ import annotations

from unittest.mock import MagicMock

import fastmcp
import httpx
import pytest

from claude_assistant.embedded_mcp import HarnessAuth, combine_mcp_apps, create_voice_server


@pytest.fixture
def auth(tmp_path) -> HarnessAuth:
    return HarnessAuth.load_or_create(tmp_path / "data")


async def _tool_names(server) -> set[str]:
    async with fastmcp.Client(server) as client:
        return {t.name for t in await client.list_tools()}


def _client(app, auth, agent):
    transport = httpx.ASGITransport(app=app)
    return fastmcp.Client(fastmcp.client.transports.StreamableHttpTransport(
        "http://test/voice/mcp", headers=auth.headers(agent, "c1"),
        httpx_client_factory=lambda **kw: httpx.AsyncClient(transport=transport, **kw),
    ))


async def _serve(tmp_path, auth, voice_server):
    from claude_assistant.mcp_server import create_mcp_server
    from tests.fakes import schedule_state

    schedules = create_mcp_server(schedule_state(tmp_path / "claub.sqlite3")[0], MagicMock(), auth=auth)
    return combine_mcp_apps([("/", schedules.http_app(path="/mcp")), ("/voice", voice_server.http_app(path="/mcp"))],
                            auth=auth)


@pytest.mark.asyncio
async def test_without_a_voice_channel_the_server_has_no_tools(auth):
    """Still mounted, so a process whose config lists the server connects."""
    assert await _tool_names(create_voice_server({"main"}, auth=auth)) == set()


@pytest.mark.asyncio
async def test_combine_mcp_apps_mounts_schedules_and_the_voice_server(tmp_path, auth):
    """Schedules stays at /mcp, voice is at /voice/mcp; the removed /voice/{name}/mcp and /agents/{name}/mcp are gone."""
    app = await _serve(tmp_path, auth, create_voice_server({"main"}, auth=auth))
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # A bare GET is rejected by the MCP transport, but only a route
            # that exists gets far enough to reject it: 404 means unmounted.
            assert (await client.get("/mcp")).status_code != 404
            assert (await client.get("/voice/mcp")).status_code != 404
            assert (await client.get("/voice/main/mcp")).status_code == 404
            assert (await client.get("/agents/main/mcp")).status_code == 404


@pytest.mark.asyncio
async def test_voice_tools_come_from_one_mount_and_name_the_caller_by_header(tmp_path, auth):
    calls, texts = [], []

    async def join_voice(agent, prompt, conversation):
        calls.append((agent, prompt))
        assert conversation
        return "joined"

    async def text_self(agent, message, conversation):
        texts.append((agent, message))
        assert conversation
        return "queued"

    def text_status(agent, conversation):
        assert conversation
        return f"{agent} is idle"

    known = {"research", "inbox"}
    app = await _serve(tmp_path, auth, create_voice_server(known, join_voice, text_self, text_status, auth=auth))
    async with app.router.lifespan_context(app):
        async with _client(app, auth, "research") as c:
            tools = {t.name: t for t in await c.list_tools()}
            result = await c.call_tool("join_voice_channel", {"initial_prompt": "hi"})
            queued = await c.call_tool("message_text_self", {"message": "Write the notes up"})
            status = await c.call_tool("check_text_self", {})
        known.add("trips")  # a topic made while the bot runs
        async with _client(app, auth, "trips") as c:
            await c.call_tool("join_voice_channel", {"initial_prompt": "yo"})
        async with _client(app, auth, "nobody") as c:
            refused = await c.call_tool("join_voice_channel", {"initial_prompt": "x"}, raise_on_error=False)
    assert set(tools) == {"join_voice_channel", "message_text_self", "check_text_self"}
    assert status.content[0].text == "research is idle"
    assert "Read-only" in tools["check_text_self"].description
    assert "Not for call summaries or handoffs" in tools["message_text_self"].description
    assert result.content[0].text == "joined" and queued.content[0].text == "queued"
    assert calls == [("research", "hi"), ("trips", "yo")] and texts == [("research", "Write the notes up")]
    assert refused.is_error


def test_the_harness_entries_name_the_agent_and_its_conversation(auth) -> None:
    from claude_assistant.config import AssistantConfig
    from claude_assistant.embedded_mcp import harness_mcp_config
    from claude_assistant.features import default_features, harness_of

    def servers(**config):
        return harness_of(default_features(AssistantConfig(**config)))

    headers = {"X-Agent-Name": "main", "X-Claub-Conversation": "c_1",
               "Authorization": f"Bearer {auth.token('main', 'c_1')}"}
    assert auth.headers("main", "c_1") == headers
    assert harness_mcp_config(9400, auth, "main", "c_1", servers(app_enabled=True)) == {"mcpServers": {
        "schedules": {"type": "http", "url": "http://127.0.0.1:9400/mcp", "headers": headers},
        "restart": {"type": "http", "url": "http://127.0.0.1:9400/restart/mcp", "headers": headers},
        "memory": {"type": "http", "url": "http://127.0.0.1:9400/memory/mcp", "headers": headers},
        "voice": {"type": "http", "url": "http://127.0.0.1:9400/voice/mcp", "headers": headers},
        "topics": {"type": "http", "url": "http://127.0.0.1:9400/topics/mcp", "headers": headers},
        "reach": {"type": "http", "url": "http://127.0.0.1:9400/reach/mcp", "headers": headers},
        "passwords": {"type": "http", "url": "http://127.0.0.1:9400/passwords/mcp", "headers": headers},
        "subagents": {"type": "http", "url": "http://127.0.0.1:9400/subagents/mcp", "headers": headers},
    }}
    assert "reach" not in harness_mcp_config(9400, auth, "main", "c_1", servers())["mcpServers"]
    # schedules.enabled: false
    assert list(harness_mcp_config(9400, auth, "main", "c_1", servers(app_enabled=True, schedules_enabled=False))[
        "mcpServers"]) == [
        "memory", "voice", "topics", "passwords", "subagents"]


def _request(headers: dict):
    from types import SimpleNamespace
    return SimpleNamespace(headers={key.lower(): value for key, value in headers.items()})


def test_a_harness_call_needs_the_token_of_its_agent_and_conversation(auth) -> None:
    assert auth.caller(_request(auth.headers("main", "c_1"))) == ("main", "c_1")
    assert auth.caller(_request(auth.headers("main", "c_1")), {"main"}) == ("main", "c_1")
    other = {**auth.headers("main", "c_1"), "Authorization": f"Bearer {auth.token('main', 'c_2')}"}
    with pytest.raises(ValueError, match="token"):
        auth.caller(_request(other))
    with pytest.raises(ValueError, match="token"):
        auth.caller(_request({"X-Agent-Name": "main", "X-Claub-Conversation": "c_1"}))
    with pytest.raises(ValueError, match="token"):
        auth.caller(_request({**auth.headers("main", "c_1"), "Authorization": "Bearer nonsense"}))
    with pytest.raises(ValueError, match="X-Claub-Conversation"):
        auth.caller(_request({"X-Agent-Name": "main"}))
    with pytest.raises(ValueError, match="X-Agent-Name"):
        auth.caller(_request(auth.headers("other", "c_1")), {"main"})


def test_the_key_is_private_and_kept(tmp_path) -> None:
    import stat
    first = HarnessAuth.load_or_create(tmp_path / "data")
    key = tmp_path / "data" / "harness.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert len(key.read_text().strip()) == 64
    assert HarnessAuth.load_or_create(tmp_path / "data").token("main", "c_1") == first.token("main", "c_1")
    assert first.token("main", "c_1") != first.token("main", "c_2") != first.token("other", "c_2")


def test_the_debug_cli_token_matches_the_bots(tmp_path) -> None:
    """Review Focus 5: the debug CLI is another OS process; its token derives from the same key file."""
    bot = HarnessAuth.load_or_create(tmp_path / "data")
    debug_cli = HarnessAuth.load_or_create(tmp_path / "data")
    assert debug_cli.token("main", "debug") == bot.token("main", "debug")
    assert bot.caller(_request(debug_cli.headers("main", "debug"))) == ("main", "debug")


@pytest.mark.asyncio
async def test_status_needs_the_instance_key(auth, tmp_path) -> None:
    app = combine_mcp_apps([], status=lambda: {"ok": 1}, auth=auth)
    key = (tmp_path / "data" / "harness.key").read_text().strip()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://claub") as client:
        assert (await client.get("/status")).status_code == 401
        assert (await client.get("/status", headers={"Authorization": "Bearer wrong"})).status_code == 401
        token = auth.token("main", "c_1")  # a conversation's token is not the key
        assert (await client.get("/status", headers={"Authorization": f"Bearer {token}"})).status_code == 401
        answered = await client.get("/status", headers={"Authorization": f"Bearer {key}"})
        assert answered.status_code == 200 and answered.json() == {"ok": 1}


@pytest.mark.asyncio
async def test_healthz_stays_open(auth) -> None:
    app = combine_mcp_apps([], status=lambda: {}, auth=auth)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://claub") as client:
        assert (await client.get("/healthz")).json() == {"ok": True}


@pytest.mark.parametrize("content", ["", "abc", "zz" * 32, "ab" * 33, "ab" * 31 + "éé"])
def test_a_damaged_key_is_refused_with_its_path(tmp_path, content) -> None:
    (tmp_path / "harness.key").write_text(content)
    with pytest.raises(ValueError, match="harness.key") as refused:
        HarnessAuth.load_or_create(tmp_path)
    assert "64 hex" in str(refused.value)


def test_a_new_key_is_synced_before_it_is_linked_into_place(tmp_path, monkeypatch) -> None:
    import os
    order: list[str] = []
    real_fsync, real_link = os.fsync, os.link
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "link", lambda a, b: (order.append("link"), real_link(a, b))[1])
    HarnessAuth.load_or_create(tmp_path)
    assert order[:2] == ["fsync", "link"]


@pytest.mark.asyncio
async def test_a_non_ascii_bearer_is_a_refusal_not_an_error(auth) -> None:
    bad = {**auth.headers("main", "c_1"), "Authorization": "Bearer café"}
    with pytest.raises(ValueError, match="token"):
        auth.caller(_request(bad))
    assert auth.status_allowed(_request({"Authorization": "Bearer café"})) is False
    app = combine_mcp_apps([], status=lambda: {}, auth=auth)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://claub") as client:
        answered = await client.get("/status", headers={"Authorization": "Bearer café".encode("latin-1")})
        assert answered.status_code == 401
