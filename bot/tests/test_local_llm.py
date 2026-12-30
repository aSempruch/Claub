"""The local model proxy (``local_llm``): who may use it, what it sends on, waking the server's computer, and what
it tells a running turn (``turn_status``, protocol 2.42)."""
from __future__ import annotations

import asyncio
import json
import socket
import struct
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from claude_assistant import local_llm
from claude_assistant.app_activity import LiveTurn
from claude_assistant.local_llm import LocalModelProxy, client_label, describe

CONV = "c_01TEST"
TOKEN = "harness-token"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """A llama-swap gate: records requests, answers a streamed completion and the status endpoints."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.counted: list[dict] = []
        self.count_tokens: int | None = 4000
        # llama.cpp's /slots reports prompt.tokens.size() (only what has entered batches so far) as n_prompt_tokens,
        # NOT the request's full prompt length.
        self.slot = {"id": 0, "is_processing": True, "n_prompt_tokens": 2000, "n_prompt_tokens_processed": 1000,
                     "n_prompt_tokens_cache": 0, "next_token": [{"n_decoded": 0}]}
        self.health = {"ok": True, "current_client": client_label(CONV), "waiting_clients": [],
                       "gaming_hold_seconds": 0}

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/messages", self.messages)
        app.router.add_post("/v1/chat/completions", self.messages)
        app.router.add_post("/v1/responses", self.messages)
        app.router.add_get("/_llm_gate/health", lambda r: web.json_response(self.health))
        app.router.add_get("/running", lambda r: web.json_response({"running": [{"model": "qwen4", "state": "ready"}]}))
        app.router.add_get("/upstream/qwen4/slots", lambda r: web.json_response([self.slot]))
        app.router.add_post("/upstream/qwen4/v1/messages/count_tokens", self.count)
        app.router.add_post("/upstream/qwen4/v1/chat/completions/input_tokens", self.count)
        app.router.add_post("/upstream/qwen4/v1/responses/input_tokens", self.count)
        return app

    async def count(self, request: web.Request) -> web.Response:
        self.counted.append({"path": request.path, "auth": request.headers.get("Authorization"),
                             "client": request.headers.get("X-LLM-Client"), "body": await request.json()})
        if self.count_tokens is None:
            return web.Response(status=404)
        return web.json_response({"input_tokens": self.count_tokens})

    async def messages(self, request: web.Request) -> web.StreamResponse:
        self.seen.append({"auth": request.headers.get("Authorization"), "client": request.headers.get("X-LLM-Client"),
                          "api_key": request.headers.get("x-api-key"), "body": await request.json()})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await asyncio.sleep(1.5)  # long enough for the proxy to poll once
        await response.write(b"data: hello\n\n")
        await response.write_eof()
        return response


async def _start(server: FakeServer, port: int) -> web.AppRunner:
    runner = web.AppRunner(server.app())
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def _client(proxy: LocalModelProxy) -> TestClient:
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await proxy.close()

    route = Route("/llm/{conversation}/{path:path}", proxy.endpoint, methods=["GET", "POST"])
    return TestClient(Starlette(routes=[route], lifespan=lifespan))


def _local(port: int, **extra) -> dict:
    return {"url": f"http://127.0.0.1:{port}", "key": "${LLM_TEST_KEY}", "wake": None, "status": True,
            "models": {"qwen4": {"label": "Qwen4", "context": 110592, "output": 8192, "vision": False}}, **extra}


def test_describe_names_each_wait() -> None:
    me = client_label(CONV)
    assert describe({"current_client": "another-agent", "waiting_clients": [me]}, [], None, me, "Qwen4", None) == {
        "status": "Waiting for another-agent", "phase": "queued", "progress": None}
    assert describe({"current_client": "claub:c_other", "waiting_clients": [me]}, [], None, me, "Qwen4", None)[
        "status"] == "Waiting for another conversation"
    assert describe({"gaming_hold_seconds": 30}, [], None, me, "Qwen4", None)["phase"] == "queued"
    assert describe({}, [{"model": "qwen4", "state": "starting"}], None, me, "Qwen4", None) == {
        "status": "Loading Qwen4", "phase": "loading", "progress": None}
    # /slots's n_prompt_tokens is only the tokens queued into batches so far (e.g. 14,048), not the real total.
    slot = {"is_processing": True, "n_prompt_tokens": 14048, "n_prompt_tokens_processed": 2000,
            "n_prompt_tokens_cache": 10000, "next_token": [{"n_decoded": 0}]}
    assert describe({}, [], slot, me, "Qwen4", None, prompt_total=40000) == {
        "status": "Reading the prompt · 12,000 / 40,000", "phase": "prompt", "progress": 0.3}
    # Without a full prompt total, never show the moving n_prompt_tokens batch watermark as the denominator.
    assert describe({}, [], slot, me, "Qwen4", None) == {
        "status": "Reading the prompt · 12,000 tokens", "phase": "prompt", "progress": None}
    assert describe({}, [], {**slot, "n_prompt_tokens_processed": 0, "n_prompt_tokens_cache": 0}, me, "Qwen4", None) == {
        "status": "Reading the prompt", "phase": "prompt", "progress": None}
    slot["next_token"] = [{"n_decoded": 420}]
    assert describe({}, [], slot, me, "Qwen4", 37.6, prompt_total=40000) == {
        "status": "Generating · 420 tokens · 38 tok/s", "phase": "generating", "progress": None}
    assert describe({}, [], {"is_processing": False}, me, "Qwen4", None) is None


def test_a_wrong_token_or_conversation_is_refused(monkeypatch) -> None:
    proxy = LocalModelProxy(lambda: _local(1), lambda c: TOKEN if c == CONV else None, lambda c, s: None)
    with _client(proxy) as client:
        assert client.post(f"/llm/{CONV}/v1/messages", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert client.post("/llm/c_other/v1/messages", headers={"x-api-key": TOKEN}).status_code == 401


def test_without_local_models_it_answers_404() -> None:
    proxy = LocalModelProxy(lambda: None, lambda c: TOKEN, lambda c, s: None)
    with _client(proxy) as client:
        assert client.post(f"/llm/{CONV}/v1/messages", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 404


def test_a_request_goes_on_with_the_servers_key_and_label_and_reports_progress(monkeypatch) -> None:
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    monkeypatch.setattr(local_llm, "POLL_S", 0.2)
    port = _free_port()
    server = FakeServer()
    statuses: list = []
    proxy = LocalModelProxy(lambda: _local(port), lambda c: TOKEN, lambda c, s: statuses.append((c, s)))

    async def run() -> None:
        runner = await _start(server, port)
        try:
            with _client(proxy) as client:
                r = await asyncio.to_thread(
                    client.post, f"/llm/{CONV}/v1/messages", headers={"x-api-key": TOKEN},
                    json={"model": "qwen4", "messages": []})
                assert r.status_code == 200 and r.text == "data: hello\n\n"
        finally:
            await runner.cleanup()

    asyncio.run(run())
    (seen,) = server.seen
    assert seen["auth"] == "Bearer server-key" and seen["api_key"] is None  # the caller's token never goes on
    assert seen["client"] == client_label(CONV) and seen["body"]["model"] == "qwen4"
    # Token count ran once, with "model" stripped so the gate skips slot-restore prep.
    assert len(server.counted) == 1
    assert server.counted[0]["path"] == "/upstream/qwen4/v1/messages/count_tokens"
    assert server.counted[0]["auth"] == "Bearer server-key"
    assert server.counted[0]["client"] == client_label(CONV)
    assert "model" not in server.counted[0]["body"]
    shown = [s for c, s in statuses if s]
    assert {"status": "Reading the prompt · 1,000 / 4,000", "phase": "prompt", "progress": 0.25} in shown
    assert statuses[-1] == (CONV, None)  # cleared when the answer ends
    assert not local_llm.progressing(CONV, 60)  # no request open any more


@pytest.mark.parametrize("req_path,count_path", [
    ("/v1/chat/completions", "/upstream/qwen4/v1/chat/completions/input_tokens"),
    ("/v1/responses", "/upstream/qwen4/v1/responses/input_tokens"),
])
def test_prompt_total_stays_fixed_while_slots_watermark_climbs(monkeypatch, req_path, count_path) -> None:
    """As llama.cpp processes batches, /slots's n_prompt_tokens climbs; the reported total stays at input_tokens."""
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    monkeypatch.setattr(local_llm, "POLL_S", 0.1)
    port = _free_port()
    server = FakeServer()
    server.count_tokens = 10000
    server.slot = {"id": 0, "is_processing": True, "n_prompt_tokens": 5000, "n_prompt_tokens_processed": 4000,
                   "n_prompt_tokens_cache": 0, "next_token": [{"n_decoded": 0}]}
    statuses: list = []
    proxy = LocalModelProxy(lambda: _local(port), lambda c: TOKEN, lambda c, s: statuses.append(s))

    async def advance() -> None:
        await asyncio.sleep(0.35)
        server.slot["n_prompt_tokens_processed"] = 5000
        server.slot["n_prompt_tokens"] = 6000

    async def run() -> None:
        runner = await _start(server, port)
        try:
            with _client(proxy) as client:
                mover = asyncio.create_task(advance())
                r = await asyncio.to_thread(
                    client.post, f"/llm/{CONV}{req_path}", headers={"Authorization": f"Bearer {TOKEN}"},
                    json={"model": "qwen4", "messages": []})
                assert r.status_code == 200
                await mover
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert [c["path"] for c in server.counted] == [count_path]
    assert {"status": "Reading the prompt · 4,000 / 10,000", "phase": "prompt", "progress": 0.4} in statuses
    assert {"status": "Reading the prompt · 5,000 / 10,000", "phase": "prompt", "progress": 0.5} in statuses


def test_missing_count_endpoint_falls_back_without_bogus_total_and_still_tracks_progress(monkeypatch) -> None:
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    monkeypatch.setattr(local_llm, "POLL_S", 0.05)
    port = _free_port()
    server = FakeServer()
    server.count_tokens = None  # 404
    statuses: list = []
    proxy = LocalModelProxy(lambda: _local(port), lambda c: TOKEN, lambda c, s: statuses.append(s))
    seen: list[bool] = []

    async def advance() -> None:
        await asyncio.sleep(0.4)
        server.slot["n_prompt_tokens_processed"] = 2000
        server.slot["n_prompt_tokens"] = 3000
        await asyncio.sleep(0.15)
        seen.append(local_llm.progressing(CONV, 0.35))
        await asyncio.sleep(0.55)  # stops advancing
        seen.append(local_llm.progressing(CONV, 0.35))

    async def run() -> None:
        runner = await _start(server, port)
        try:
            with _client(proxy) as client:
                mover = asyncio.create_task(advance())
                r = await asyncio.to_thread(
                    client.post, f"/llm/{CONV}/v1/messages", headers={"x-api-key": TOKEN},
                    json={"model": "qwen4", "messages": []})
                assert r.status_code == 200
                await mover
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert len(server.counted) == 1  # tried once, not hammered on every poll
    assert {"status": "Reading the prompt · 1,000 tokens", "phase": "prompt", "progress": None} in statuses
    assert {"status": "Reading the prompt · 2,000 tokens", "phase": "prompt", "progress": None} in statuses
    assert seen == [True, False]


def test_progress_before_the_first_response_headers(monkeypatch) -> None:
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    monkeypatch.setattr(local_llm, "POLL_S", 0.05)
    port = _free_port()
    statuses = []

    class ColdServer(FakeServer):
        async def messages(self, request):
            await request.read()
            # A cold gate withholds even the response headers until the model is ready.
            for _ in range(100):
                if "loading" in statuses:
                    return web.Response(text="ok")
                await asyncio.sleep(0.02)
            return web.Response(status=504)

        def app(self):
            app = web.Application()
            app.router.add_post("/v1/chat/completions", self.messages)
            app.router.add_get("/_llm_gate/health", lambda r: web.json_response(self.health))
            app.router.add_get("/running", lambda r: web.json_response(
                {"running": [{"model": "qwen4", "state": "starting"}]}))
            return app

    async def run():
        runner = await _start(ColdServer(), port)
        proxy = LocalModelProxy(lambda: _local(port), lambda c: TOKEN,
                                lambda c, s: statuses.append(s["phase"] if s else None))
        try:
            with _client(proxy) as client:
                r = await asyncio.to_thread(client.post, f"/llm/{CONV}/v1/chat/completions",
                                            headers={"Authorization": f"Bearer {TOKEN}"}, json={"model": "qwen4"})
                assert r.status_code == 200
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert statuses[-1] is None


def test_an_open_request_counts_as_progress_only_while_it_advances(monkeypatch) -> None:
    """The stall watchdogs' view: an open request progresses while the prompt read grows, then not once it stops."""
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    monkeypatch.setattr(local_llm, "POLL_S", 0.05)
    port = _free_port()
    server = FakeServer()
    proxy = LocalModelProxy(lambda: _local(port), lambda c: TOKEN, lambda c, s: None)
    seen: list[tuple[bool, bool]] = []

    async def sample() -> None:
        await asyncio.sleep(0.5)
        server.slot["n_prompt_tokens_processed"] = 2000  # advancing
        await asyncio.sleep(0.15)
        seen.append((local_llm.progressing(CONV, 0.4), local_llm.stall_cause(CONV).startswith("its local model")))
        await asyncio.sleep(0.6)  # the slot stays at 2,000 / 4,000: no progress
        seen.append((local_llm.progressing(CONV, 0.4), local_llm.stall_cause(CONV).startswith("its local model")))

    async def run() -> None:
        runner = await _start(server, port)
        try:
            with _client(proxy) as client:
                sampler = asyncio.create_task(sample())
                r = await asyncio.to_thread(client.post, f"/llm/{CONV}/v1/messages", headers={"x-api-key": TOKEN},
                                            json={"model": "qwen4"})
                assert r.status_code == 200
                await sampler
        finally:
            await runner.cleanup()

    asyncio.run(run())
    assert seen == [(True, True), (False, True)]
    assert local_llm.stall_cause(CONV) == "likely stuck on a tool call or MCP child"


@pytest.mark.parametrize("relay_reset", [False, True])
def test_a_sleeping_server_is_woken_and_waited_for(monkeypatch, relay_reset) -> None:
    monkeypatch.setenv("LLM_TEST_KEY", "server-key")
    port, wake_port = _free_port(), _free_port()
    server = FakeServer()
    woken: list[dict] = []
    statuses: list = []

    async def run() -> None:
        runners: list[web.AppRunner] = []

        async def reset(reader, writer):
            await reader.read(1)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            writer.transport.abort()

        relay = await asyncio.start_server(reset, "127.0.0.1", port) if relay_reset else None

        async def wake(request: web.Request) -> web.Response:
            woken.append(await request.json())
            if relay:
                relay.close()
                await relay.wait_closed()
            runners.append(await _start(server, port))  # the computer comes up
            return web.Response(text="ok")

        wake_app = web.Application()
        wake_app.router.add_post("/wake", wake)
        wake_runner = web.AppRunner(wake_app)
        await wake_runner.setup()
        await web.TCPSite(wake_runner, "127.0.0.1", wake_port).start()
        proxy = LocalModelProxy(lambda: _local(port, wake=f"http://127.0.0.1:{wake_port}/wake", status=False),
                                lambda c: TOKEN, lambda c, s: statuses.append(s))
        try:
            with _client(proxy) as client:
                r = await asyncio.to_thread(client.post, f"/llm/{CONV}/v1/messages",
                                            headers={"Authorization": f"Bearer {TOKEN}"}, json={"model": "qwen4"})
                assert r.status_code == 200
        finally:
            if relay:
                relay.close()
            for runner in [wake_runner, *runners]:
                await runner.cleanup()

    asyncio.run(run())
    assert woken == [{"reason": client_label(CONV)}]
    assert statuses[0] == {"status": "Waking the PC", "phase": "waking", "progress": None}
    assert statuses[-1] is None


class _Hub:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    def ephemeral(self, frame: dict) -> None:
        self.frames.append(frame)


def test_a_live_turn_sends_its_status_once_per_change_and_clears_it_at_the_end() -> None:
    hub = _Hub()
    live = LiveTurn(hub, CONV)
    live.turn(7)
    waking = {"status": "Waking the PC", "phase": "waking", "progress": None}
    live.status(waking)
    live.status(waking)
    assert hub.frames == [{"type": "turn_status", "conversation_id": CONV, "turn_id": "u_7", **waking}]
    assert live.status_frame()["status"] == "Waking the PC"
    live.close()
    assert hub.frames[-1] == {"type": "turn_status", "conversation_id": CONV, "turn_id": "u_7", "status": None}
    assert json.dumps(hub.frames)  # plain JSON, as the sockets send it
