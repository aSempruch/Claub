"""Tests for the container-side browser MCP (mcps/browser).

The MCP server talks to a fake bridge: a small stdlib HTTP server on a free
loopback port that serves the contract's two routes, `GET /tools/{agent}`
and `POST /call/{agent}`, refuses a missing or wrong `X-Bridge-Secret` with
401 and answers 404 for any other path. Its stand-in tools behave as the
Contracts say sleight-mcp's do (full content when `filename` is passed, the
image for screenshots, `files` payloads for uploads). The MCP side is driven
through a real MCP client session (in memory, and once over stdio).
Nothing here contacts the live bridge.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import importlib.util
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

pytestmark = pytest.mark.timeout(120)

_DIR = Path(__file__).resolve().parents[2] / "mcps" / "browser"
AGENT = "alice"
SECRET = "test-secret-alice"
HEAD = "URL: https://example.test/page\nTitle: Example page"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8
MIB = 1024 * 1024

_names = itertools.count()


def _load(name: str, path: Path | None = None):
    spec = importlib.util.spec_from_file_location(f"browser_{name}_{next(_names)}",
                                                  path or _DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up there
    spec.loader.exec_module(mod)
    return mod


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- fake bridge (bridge + sleight-mcp, per the Contracts) -----------------

def _schema(**props):
    return {"type": "object", "properties": {k: {"type": v} for k, v in props.items()}}


class FakeBridge:
    """The bridge's two routes with sleight-mcp's tool behaviour behind them."""

    def __init__(self, port: int, agent: str = AGENT, secret: str = SECRET):
        self.port, self.agent, self.secret = port, agent, secret
        self.calls: list[tuple[str, dict]] = []
        self.requests = 0
        self.tool_lists = 0
        self.snapshot_body = "snapshot body"
        self.eval_result = "42"
        self.tabs = "0: * https://example.test/page"
        self.rows = [f"200 GET https://example.test/api/{i}" for i in range(60)]
        self.allow_evaluate = True
        self.fail_next: list = []  # per call: an HTTP status, "drop" or ("sleep", s)
        self.on_call = None  # run in the handler before a call is answered
        self.conversations: list[str | None] = []  # X-Claub-Conversation of each request
        self.secrets: list[str | None] = []  # the "secret" beside each call
        self._httpd: ThreadingHTTPServer | None = None

    def tool_calls(self, name: str | None = None) -> list[dict]:
        return [a for n, a in self.calls if name is None or n == name]

    def tools(self) -> list[dict]:
        tools = [
            {"name": "browser_navigate", "description": "Open a URL in the current tab.",
             "inputSchema": {**_schema(url="string"), "required": ["url"]}},
            {"name": "browser_snapshot", "description": "Accessibility snapshot.",
             "inputSchema": _schema(filename="string")},
            {"name": "browser_take_screenshot", "description": "Screenshot.",
             "inputSchema": _schema(filename="string", fullPage="boolean")},
            {"name": "browser_network_requests", "description": "XHR/fetch responses.",
             "inputSchema": _schema(contains="string", filename="string")},
            {"name": "browser_file_upload", "description": "Pick files (payloads).",
             "inputSchema": {"type": "object", "properties": {"files": {
                 "anyOf": [{"type": "array", "items": {"type": "object"}},
                           {"type": "null"}], "default": None}}}},
            {"name": "browser_click", "description": "Click an element by ref.",
             "inputSchema": {**_schema(ref="string", element="string"),
                             "required": ["ref"]}},
        ]
        if self.allow_evaluate:
            tools.append({"name": "browser_evaluate", "description": "Evaluate JS.",
                          "inputSchema": _schema(function="string", filename="string")})
        return tools

    def call(self, name: str, args: dict) -> dict:
        self.calls.append((name, args))

        def text(t, error=False):
            return {"content": [{"type": "text", "text": t}], "isError": error}

        if name == "browser_navigate":
            return text(f"Navigated to {args['url']}\n\n{HEAD}")
        if name == "browser_snapshot":
            body = self.snapshot_body
            if not args.get("filename") and len(body) > 40_000:
                body = body[:40_000] + "\n… (truncated; pass filename to save the whole snapshot)"
            return text(f"{HEAD}\n\n{body}")
        if name == "browser_take_screenshot":
            return {"content": [{"type": "image", "mimeType": "image/png",
                                 "data": base64.b64encode(PNG).decode()}], "isError": False}
        if name == "browser_network_requests":
            rows = self.rows if args.get("filename") else self.rows[-50:]
            return text("\n".join(rows) or "(no xhr/fetch responses yet)")
        if name == "browser_file_upload":
            files = args.get("files")
            if not files:
                return text(f"Cancelled the file chooser\n\n{HEAD}")
            return text(f"Chose {', '.join(f['name'] for f in files)}\n\n{HEAD}")
        if name == "browser_click":
            if args["ref"] == "missing":
                return text("ref 'missing' not found — take a new snapshot", error=True)
            return text(f"Clicked {args['ref']}\n\n{HEAD}")
        if name == "browser_evaluate" and self.allow_evaluate:
            return text(self.eval_result)
        if name == "browser_tabs":
            return text(self.tabs)
        if name == "browser_type_secret":
            return text(f"Typed the user's {args['label']!r} into {args['ref']}\n\n{HEAD}")
        return None

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                fake.requests += 1
                fake.conversations.append(self.headers.get("X-Claub-Conversation"))
                given = self.headers.get("X-Bridge-Secret", "").encode()
                if not hmac.compare_digest(given, fake.secret.encode()):
                    self._send(401, {"error": "unauthorized"})
                    return False
                return True

            def do_GET(self):
                if not self._authorized():
                    return
                if self.path != f"/tools/{fake.agent}":
                    return self._send(404, {"error": "not found"})
                fake.tool_lists += 1
                self._send(200, {"tools": fake.tools()})

            def do_POST(self):
                if not self._authorized():
                    return
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                if self.path != f"/call/{fake.agent}":
                    return self._send(404, {"error": "not found"})
                try:
                    req = json.loads(raw)
                    name, args = req["name"], req["arguments"]
                    fake.secrets.append(req.get("secret"))
                except (ValueError, KeyError, TypeError):
                    return self._send(400, {"error": "malformed body"})
                if fake.fail_next:
                    mode = fake.fail_next.pop(0)
                    fake.calls.append((name, args))
                    if mode == "drop":
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    if isinstance(mode, tuple):
                        time.sleep(mode[1])
                        return self._send(200, {"content": [], "isError": False})
                    return self._send(mode, {"error": "child did not start"})
                if fake.on_call is not None:
                    fake.on_call(name, args)
                result = fake.call(name, args)
                if result is None:
                    return self._send(404, {"error": f"unknown tool {name}"})
                self._send(200, result)

        return Handler

    def start(self) -> "FakeBridge":
        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler())
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


# --- fixtures and helpers -------------------------------------------------

@pytest.fixture
def roots(tmp_path):
    ws_root = tmp_path / "instance"  # the workspace and, beside it, a folder outside it
    ws = ws_root / "workspace"
    ws.mkdir(parents=True)
    (ws_root / "other").mkdir()
    pw = tmp_path / "playwright"
    att = tmp_path / "attachments" / AGENT
    att.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    return SimpleNamespace(tmp=tmp_path, ws_root=ws_root, ws=ws, pw=pw, att=att,
                           outside=outside, cache=data / "browser-tools.json")


@pytest.fixture
def port():
    return free_port()


@pytest.fixture
def bridge(port):
    fake = FakeBridge(port).start()
    yield fake
    fake.stop()


def make_server(roots, port, secret=SECRET):
    m = _load("server")
    m.AGENT_NAME = AGENT
    m.PROFILE = AGENT
    m.BRIDGE_URL = f"http://127.0.0.1:{port}"
    m.BRIDGE_SECRET = secret
    m.CACHE_FILE = roots.cache
    m.OUTPUT_ROOTS = (str(roots.ws), str(roots.pw))
    m.UPLOAD_ROOTS = (str(roots.ws), str(roots.pw), str(roots.att))
    m.RETRY_DELAY = 0
    return m


@contextlib.asynccontextmanager
async def connected(m, notes: list | None = None):
    async def on_message(message):
        if notes is not None and isinstance(message, types.ServerNotification):
            notes.append(message.root)

    try:
        async with create_connected_server_and_client_session(
                m.server, message_handler=on_message) as client:
            yield client
    finally:
        task = getattr(m, "_retry_task", None)  # the process ends here
        if task is not None:
            task.cancel()


async def eventually(cond, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def list_changed(notes) -> int:
    return sum(isinstance(n, types.ToolListChangedNotification) for n in notes)


def text_of(result: types.CallToolResult) -> str:
    return "".join(c.text for c in result.content if c.type == "text")


CACHED_TOOLS = [
    {"name": "browser_navigate", "description": "Open a URL.",
     "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}},
                     "required": ["url"]}},
    {"name": "browser_snapshot", "description": "Snapshot.",
     "inputSchema": {"type": "object", "properties": {"filename": {"type": "string"}}}},
]


# --- tool list --------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_tools_uses_cache_without_network(roots, port):
    # Nothing listens on the bridge port: a network call would fail.
    roots.cache.write_text(json.dumps(CACHED_TOOLS))
    m = make_server(roots, port)
    async with connected(m) as c:
        listed = await c.list_tools()
    assert [t.name for t in listed.tools] == ["browser_navigate", "browser_snapshot"]
    assert listed.tools[0].inputSchema["required"] == ["url"]


@pytest.mark.asyncio
async def test_start_and_cached_list_never_contact_the_bridge(roots, bridge, port):
    roots.cache.write_text(json.dumps(CACHED_TOOLS))
    m = make_server(roots, port)
    async with connected(m) as c:
        await c.list_tools()
        await c.list_tools()
        assert bridge.requests == 0
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        assert not result.isError
        assert bridge.requests > 0


@pytest.mark.asyncio
async def test_list_tools_without_cache_and_bridge_down_is_empty(roots, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        listed = await c.list_tools()
    assert listed.tools == []
    assert not roots.cache.exists()


@pytest.mark.asyncio
async def test_list_tools_without_cache_gives_up_after_5_s(roots, port):
    # A bridge that accepts the connection and never answers.
    silent = socket.socket()
    silent.bind(("127.0.0.1", port))
    silent.listen()
    try:
        m = make_server(roots, port)
        async with connected(m) as c:
            started = time.monotonic()
            listed = await c.list_tools()
            elapsed = time.monotonic() - started
    finally:
        silent.close()
    assert listed.tools == []
    assert 4 < elapsed < 8


@pytest.mark.asyncio
async def test_list_tools_without_cache_fetches_live_and_writes_cache(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        listed = await c.list_tools()
    names = {t.name for t in listed.tools}
    assert names == {t["name"] for t in bridge.tools()}
    assert {t["name"] for t in json.loads(roots.cache.read_text())} == names


@pytest.mark.asyncio
async def test_the_bridge_is_asked_for_the_topics_profile_not_the_agent(roots, bridge, port):
    """The browser profile is a topic setting (CLAUB_BROWSER_PROFILE); the agent name only roots its files."""
    m = make_server(roots, port)
    m.AGENT_NAME = "some-agent"
    async with connected(m) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {t["name"] for t in bridge.tools()}
        assert not (await c.call_tool("browser_navigate", {"url": "https://example.test/"})).isError
    m = make_server(roots, port)
    m.PROFILE = "another-profile"
    m.CACHE_FILE = roots.cache.parent / "none.json"
    async with connected(m) as c:
        assert (await c.call_tool("browser_navigate", {"url": "https://example.test/"})).isError


@pytest.mark.asyncio
async def test_cache_written_after_first_call_with_upload_schema_rewritten(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        assert not result.isError
        await c.call_tool("browser_navigate", {"url": "https://example.test/2"})
        listed = await c.list_tools()
    assert bridge.tool_lists == 1  # refreshed once per process, not per call
    cached = {t["name"]: t for t in json.loads(roots.cache.read_text())}
    upload = cached["browser_file_upload"]
    assert set(upload["inputSchema"]["properties"]) == {"paths"}
    assert "files" not in json.dumps(upload["inputSchema"])
    assert upload["description"] == (
        "Pick files in the file chooser that the last click opened. Paths are "
        "absolute. No paths cancels the chooser.")
    assert cached["browser_navigate"] == bridge.tools()[0]
    listed_upload = next(t for t in listed.tools if t.name == "browser_file_upload")
    assert set(listed_upload.inputSchema["properties"]) == {"paths"}
    assert listed_upload.description == upload["description"]


@pytest.mark.asyncio
async def test_cache_replaced_when_upstream_list_changes(roots, bridge, port):
    roots.cache.write_text(json.dumps(CACHED_TOOLS))
    m = make_server(roots, port)
    async with connected(m) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"browser_navigate",
                                                                 "browser_snapshot"}
        await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        names = {t.name for t in (await c.list_tools()).tools}
    assert "browser_evaluate" in names and "browser_file_upload" in names
    assert {t["name"] for t in json.loads(roots.cache.read_text())} == names


@pytest.mark.asyncio
async def test_unreadable_cache_is_treated_as_missing(roots, port):
    roots.cache.write_text('{"not": "a list"}')
    m = make_server(roots, port)
    async with connected(m) as c:
        assert (await c.list_tools()).tools == []


def live_list(bridge) -> list[dict]:
    """What the cache holds once this bridge's list was fetched."""
    h = _load("helpers")
    return h.rewrite_tools(bridge.tools())


@pytest.mark.asyncio
async def test_list_changed_compares_with_what_this_process_served(roots, bridge, port):
    # This process served the old cached list; another agent process has
    # since written the new list to the cache file. The refresh must still
    # tell this process's client.
    roots.cache.write_text(json.dumps(CACHED_TOOLS))
    m = make_server(roots, port)
    notes: list = []
    async with connected(m, notes) as c:
        assert len((await c.list_tools()).tools) == 2
        roots.cache.write_text(json.dumps(live_list(bridge)))
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        assert not result.isError
        assert await eventually(lambda: list_changed(notes) == 1)
        assert {t.name for t in (await c.list_tools()).tools} == {
            t["name"] for t in bridge.tools()}


@pytest.mark.asyncio
async def test_no_list_changed_when_served_list_is_current(roots, bridge, port):
    roots.cache.write_text(json.dumps(live_list(bridge)))
    m = make_server(roots, port)
    notes: list = []
    async with connected(m, notes) as c:
        await c.list_tools()
        await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        await asyncio.sleep(0.3)
    assert bridge.tool_lists == 1 and list_changed(notes) == 0


@pytest.mark.asyncio
async def test_empty_list_recovers_in_the_background(roots, port):
    # No cache and the bridge down at start: the client got no tools. The
    # process keeps trying, and once the bridge answers it writes the cache
    # and tells the client, which then lists the tools.
    m = make_server(roots, port)
    m.RETRY_FIRST, m.RETRY_MAX = 0.2, 0.4
    fake = FakeBridge(port)
    notes: list = []
    try:
        async with connected(m, notes) as c:
            assert (await c.list_tools()).tools == []
            await asyncio.sleep(1.0)  # a few failed retries
            assert list_changed(notes) == 0
            fake.start()
            assert await eventually(lambda: list_changed(notes) == 1)
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == {t["name"] for t in fake.tools()}
            lists = fake.tool_lists
            await asyncio.sleep(1.0)
            assert fake.tool_lists == lists  # stopped once it succeeded
        assert {t["name"] for t in json.loads(roots.cache.read_text())} == names
    finally:
        await asyncio.to_thread(fake.stop)


@pytest.mark.asyncio
async def test_retry_backs_off(roots, port):
    m = make_server(roots, port)
    m.RETRY_FIRST, m.RETRY_MAX = 0.1, 0.4
    attempts = []

    async def fetch(timeout):
        attempts.append(time.monotonic())
        raise m.Unavailable("down")

    m._fetch_tools = fetch
    async with connected(m) as c:
        await c.list_tools()  # the first, failed fetch
        await asyncio.sleep(2.0)
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert len(gaps) >= 4
    assert gaps[0] < 0.3  # first retry after RETRY_FIRST
    assert all(g < 0.6 for g in gaps) and max(gaps[2:]) >= 0.35  # doubling, capped


def test_call_timeout_outlasts_the_bridges():
    # The bridge answers 504 after its own 600 s; the container must still
    # be listening then, so the agent sees the bridge's answer.
    m = _load("server")
    bridge_mod = _load("bridge", _DIR.parents[1] / "scripts" / "playwright-bridge" / "bridge.py")
    assert m.CALL_TIMEOUT == 620.0
    assert m.CALL_TIMEOUT >= bridge_mod.CALL_TIMEOUT + 15


# --- calls --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_plain_call_passes_through(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
    assert not result.isError
    assert text_of(result) == f"Navigated to https://example.test/\n\n{HEAD}"
    assert bridge.tool_calls("browser_navigate") == [{"url": "https://example.test/"}]


@pytest.mark.asyncio
async def test_screenshot_without_filename_passes_image_through(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_take_screenshot", {})
    assert not result.isError
    [image] = result.content
    assert image.type == "image" and image.mimeType == "image/png"
    assert base64.b64decode(image.data) == PNG


@pytest.mark.asyncio
async def test_upstream_tool_error_passes_through(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_click", {"ref": "missing"})
        assert result.isError
        assert text_of(result) == "ref 'missing' not found — take a new snapshot"
        again = await c.call_tool("browser_click", {"ref": "e1"})
    assert not again.isError
    assert len(bridge.tool_calls("browser_click")) == 2


@pytest.mark.asyncio
async def test_unknown_tool_is_a_tool_error(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_nope", {})
    assert result.isError
    assert "unknown tool browser_nope" in text_of(result)
    assert "Browser unavailable" not in text_of(result)


# --- filename ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_snapshot_filename_saves_all_100k_chars_and_returns_confirmation(roots, bridge, port):
    bridge.snapshot_body = ("abé中 \n" * 20_000)[:100_000]
    fn = str(roots.pw / "deep" / "snapshot.md")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": fn})
    assert not result.isError
    assert text_of(result) == f"Saved the snapshot (100000 chars) to {fn}\n{HEAD}"
    saved = Path(fn).read_text(encoding="utf-8")
    assert saved == f"{HEAD}\n\n{bridge.snapshot_body}\n"
    assert bridge.tool_calls("browser_snapshot") == [{"filename": fn}]


@pytest.mark.asyncio
async def test_snapshot_without_filename_is_inline(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {})
    assert text_of(result) == f"{HEAD}\n\nsnapshot body"


@pytest.mark.asyncio
async def test_screenshot_filename_writes_png_bytes(roots, bridge, port):
    fn = str(roots.ws / "shots" / "page.png")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_take_screenshot", {"filename": fn, "fullPage": True})
    assert not result.isError
    assert text_of(result) == f"Saved the screenshot to {fn}"
    assert Path(fn).read_bytes() == PNG
    assert bridge.tool_calls("browser_take_screenshot") == [{"filename": fn, "fullPage": True}]


@pytest.mark.asyncio
async def test_evaluate_filename_saves_result(roots, bridge, port):
    bridge.eval_result = "z" * 50_000
    fn = str(roots.ws / "eval.txt")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_evaluate", {"function": "() => 1", "filename": fn})
    assert text_of(result) == f"Saved the result (50000 chars) to {fn}"
    assert Path(fn).read_text() == "z" * 50_000


@pytest.mark.asyncio
async def test_network_filename_saves_all_rows(roots, bridge, port):
    fn = str(roots.ws / "net.txt")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_network_requests", {"filename": fn})
    assert text_of(result) == f"Saved 60 requests to {fn}"
    assert Path(fn).read_text() == "\n".join(bridge.rows) + "\n"


@pytest.mark.asyncio
async def test_filename_with_tool_error_writes_nothing(roots, bridge, port):
    bridge.fail_next = [503]
    fn = str(roots.ws / "s.md")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": fn})
    assert result.isError
    assert not Path(fn).exists()


def _escapes(roots):
    link = roots.ws / "link"
    link.symlink_to(roots.outside, target_is_directory=True)
    (roots.ws / "file-link").symlink_to(roots.outside / "target.md")
    return [
        "/etc/x",
        str(roots.ws_root / "other" / "x"),
        f"{roots.ws}/../other/x",
        str(link / "x"),
        str(roots.ws / "file-link"),
        "relative/x.md",
    ]


@pytest.mark.asyncio
async def test_filename_outside_roots_refused_before_upstream(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        for fn in _escapes(roots):
            for tool in ("browser_snapshot", "browser_take_screenshot"):
                result = await c.call_tool(tool, {"filename": fn})
                assert result.isError, fn
                assert fn in text_of(result)
    assert bridge.calls == []
    assert bridge.requests == 0
    assert list(roots.outside.iterdir()) == []
    assert not (roots.ws_root / "other" / "x").exists()


PROTECTED = (".git", ".claude", "skills", "subagents")


def _protected_targets(roots):
    (roots.ws / ".git").mkdir()
    (roots.ws / "notes").symlink_to(roots.ws / ".git", target_is_directory=True)
    paths = [str(roots.ws / "notes" / "hooks" / "pre-commit")]
    for name in (".git", ".claude"):
        paths += [str(roots.ws / name / "x.md"), str(roots.ws / "sub" / name / "x.md"),
                  str(roots.pw / name / "x.md")]
    for name in ("skills", "subagents"):
        paths += [str(roots.ws / name / "x.md"), str(roots.ws / "topics" / "dev" / name / "x.md"),
                  str(roots.pw / name / "x.md")]
    paths.append(str(roots.ws / ".git"))  # a gitfile is as live as the folder
    return paths


@pytest.mark.asyncio
async def test_filename_in_protected_folder_refused_before_upstream(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        for fn in _protected_targets(roots):
            result = await c.call_tool("browser_snapshot", {"filename": fn})
            assert result.isError, fn
            assert fn in text_of(result) and "protected" in text_of(result)
    assert bridge.requests == 0
    assert list((roots.ws / ".git").iterdir()) == []


@pytest.mark.asyncio
async def test_upload_from_protected_folder_refused_before_upstream(roots, bridge, port):
    paths = []
    for name in PROTECTED:
        f = roots.ws / name / "config"
        f.parent.mkdir()
        f.write_text("secret")
        paths.append(str(f))
    m = make_server(roots, port)
    async with connected(m) as c:
        for path in paths:
            result = await c.call_tool("browser_file_upload", {"paths": [path]})
            assert result.isError and path in text_of(result), path
            assert "protected" in text_of(result)
    assert bridge.requests == 0


@pytest.mark.asyncio
async def test_folder_swapped_for_symlink_during_the_call_is_not_followed(roots, bridge, port):
    deep = roots.ws / "deep"
    deep.mkdir()
    fn = str(deep / "s.md")

    def swap(name, args):  # after the check, while the browser works
        deep.rename(roots.ws / "deep-before")
        deep.symlink_to(roots.outside, target_is_directory=True)

    bridge.on_call = swap
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": fn})
    assert result.isError
    assert fn in text_of(result) and "symlink" in text_of(result)
    assert list(roots.outside.iterdir()) == []


@pytest.mark.asyncio
async def test_file_swapped_for_symlink_during_the_call_is_not_followed(roots, bridge, port):
    fn = roots.ws / "s.md"
    target = roots.outside / "target.md"
    target.write_text("keep")
    bridge.on_call = lambda name, args: fn.symlink_to(target)
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": str(fn)})
    assert result.isError
    assert str(fn) in text_of(result)
    assert target.read_text() == "keep"
    assert fn.is_symlink()


@pytest.mark.asyncio
async def test_missing_root_is_created_for_a_write(roots, bridge, port):
    assert not roots.pw.exists()
    fn = str(roots.pw / "a" / "b" / "s.md")
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": fn})
    assert not result.isError, text_of(result)
    assert Path(fn).read_text() == f"{HEAD}\n\nsnapshot body\n"
    assert [p.name for p in Path(fn).parent.iterdir()] == ["s.md"]  # no temp left


@pytest.mark.asyncio
async def test_overwrite_keeps_one_file(roots, bridge, port):
    fn = roots.ws / "s.md"
    fn.write_text("old " * 1000)
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_snapshot", {"filename": str(fn)})
    assert not result.isError
    assert fn.read_text() == f"{HEAD}\n\nsnapshot body\n"
    assert [p.name for p in roots.ws.iterdir()] == ["s.md"]


# --- upload --------------------------------------------------------------

@pytest.mark.asyncio
async def test_upload_sends_bytes(roots, bridge, port):
    pdf = roots.ws / "docs" / "a.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"%PDF-1.4 hello")
    roots.pw.mkdir()
    raw = roots.pw / "blob"
    raw.write_bytes(bytes(range(256)))
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_file_upload", {"paths": [str(pdf), str(raw)]})
    assert not result.isError
    assert text_of(result).startswith("Chose a.pdf, blob")
    [call] = bridge.tool_calls("browser_file_upload")
    assert set(call) == {"files"}
    first, second = call["files"]
    assert (first["name"], first["mime_type"]) == ("a.pdf", "application/pdf")
    assert base64.b64decode(first["data_b64"]) == b"%PDF-1.4 hello"
    assert (second["name"], second["mime_type"]) == ("blob", "application/octet-stream")
    assert base64.b64decode(second["data_b64"]) == bytes(range(256))


@pytest.mark.asyncio
async def test_upload_from_attachments_allowed(roots, bridge, port):
    img = roots.att / "msg123" / "photo.png"
    img.parent.mkdir()
    img.write_bytes(PNG)
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_file_upload", {"paths": [str(img)]})
    assert not result.isError
    [call] = bridge.tool_calls("browser_file_upload")
    assert call["files"][0]["mime_type"] == "image/png"
    assert base64.b64decode(call["files"][0]["data_b64"]) == PNG


@pytest.mark.asyncio
async def test_upload_without_paths_cancels(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        for args in ({}, {"paths": []}, {"paths": None}):
            result = await c.call_tool("browser_file_upload", args)
            assert text_of(result).startswith("Cancelled the file chooser")
    assert bridge.tool_calls("browser_file_upload") == [{"files": None}] * 3


@pytest.mark.asyncio
async def test_upload_missing_file_and_outside_root_refused(roots, bridge, port):
    (roots.outside / "secret.txt").write_text("no")
    (roots.ws / "leak.txt").symlink_to(roots.outside / "secret.txt")
    good = roots.ws / "ok.txt"
    good.write_text("fine")
    bad = [
        str(roots.ws / "missing.txt"),
        str(roots.outside / "secret.txt"),
        str(roots.ws / "leak.txt"),
        f"{roots.ws}/../other/x.txt",
        str(roots.ws),  # a directory
        "ok.txt",  # relative
    ]
    m = make_server(roots, port)
    async with connected(m) as c:
        for path in bad:
            result = await c.call_tool("browser_file_upload", {"paths": [str(good), path]})
            assert result.isError, path
            assert path in text_of(result)
    assert bridge.calls == [] and bridge.requests == 0


@pytest.mark.asyncio
async def test_upload_over_50_mib_refused(roots, bridge, port):
    big = roots.ws / "big.bin"
    with open(big, "wb") as f:
        f.truncate(50 * MIB + 1)  # sparse: nothing is written or read
    half_a, half_b = roots.ws / "a.bin", roots.ws / "b.bin"
    for half in (half_a, half_b):
        with open(half, "wb") as f:
            f.truncate(25 * MIB + 1)
    m = make_server(roots, port)
    async with connected(m) as c:
        for paths in ([str(big)], [str(half_a), str(half_b)]):
            result = await c.call_tool("browser_file_upload", {"paths": paths})
            assert result.isError
            assert "50 MiB" in text_of(result)
    assert bridge.calls == [] and bridge.requests == 0


def _swap_after_check(m, monkeypatch, swap):
    """Run `swap` right after the upload paths pass their check, before
    any file is opened: what another process could do in between."""
    helpers = m.upload_files.__globals__
    check = helpers["_place"]

    def checked_then_swapped(*args, **kw):
        place = check(*args, **kw)
        swap()
        return place

    monkeypatch.setitem(helpers, "_place", checked_then_swapped)


@pytest.mark.asyncio
async def test_upload_file_swapped_for_symlink_is_not_followed(roots, bridge, port, monkeypatch):
    secret = roots.outside / "secret.txt"
    secret.write_text("private")
    doc = roots.ws / "doc.txt"
    doc.write_text("public")

    def swap():
        doc.unlink()
        doc.symlink_to(secret)

    m = make_server(roots, port)
    _swap_after_check(m, monkeypatch, swap)
    async with connected(m) as c:
        result = await c.call_tool("browser_file_upload", {"paths": [str(doc)]})
    assert result.isError
    assert str(doc) in text_of(result) and "symlink" in text_of(result)
    assert bridge.requests == 0


@pytest.mark.asyncio
async def test_upload_folder_swapped_for_symlink_is_not_followed(roots, bridge, port, monkeypatch):
    (roots.outside / "a.txt").write_text("private")
    docs = roots.ws / "docs"
    docs.mkdir()
    (docs / "a.txt").write_text("public")

    def swap():
        docs.rename(roots.ws / "docs-before")
        docs.symlink_to(roots.outside, target_is_directory=True)

    m = make_server(roots, port)
    _swap_after_check(m, monkeypatch, swap)
    async with connected(m) as c:
        result = await c.call_tool("browser_file_upload", {"paths": [str(docs / "a.txt")]})
    assert result.isError
    assert "symlink" in text_of(result)
    assert bridge.requests == 0


@pytest.mark.asyncio
async def test_upload_reads_no_more_than_the_checked_size(roots, bridge, port, monkeypatch):
    # A file that grows after its size was taken is sent as it was.
    doc = roots.ws / "grow.txt"
    doc.write_bytes(b"a" * 10)
    m = make_server(roots, port)
    helpers = m.upload_files.__globals__
    fstat = helpers["os"].fstat
    grown = []

    def fstat_then_grow(fd):
        st = fstat(fd)
        if not grown and os.path.samestat(st, os.stat(doc)):
            grown.append(True)
            with open(doc, "ab") as f:
                f.write(b"b" * 10)
        return st

    monkeypatch.setattr(helpers["os"], "fstat", fstat_then_grow)
    async with connected(m) as c:
        result = await c.call_tool("browser_file_upload", {"paths": [str(doc)]})
    monkeypatch.undo()
    assert grown and not result.isError, text_of(result)
    [call] = bridge.tool_calls("browser_file_upload")
    assert base64.b64decode(call["files"][0]["data_b64"]) == b"a" * 10


# --- bridge failures and recovery ---------------------------------------

@pytest.mark.asyncio
async def test_bridge_down_then_up(roots, port):
    m = make_server(roots, port)
    fake = FakeBridge(port)
    async with connected(m) as c:
        down = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        assert down.isError
        assert text_of(down).startswith("Browser unavailable: ")
        fake.start()
        try:
            up = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
            assert not up.isError, text_of(up)
            assert text_of(up).startswith("Navigated to https://example.test/")
            # and again after the bridge goes away and comes back
            await asyncio.to_thread(fake.stop)
            again_down = await c.call_tool("browser_click", {"ref": "e1"})
            assert text_of(again_down).startswith("Browser unavailable: ")
            fake.start()
            assert not (await c.call_tool("browser_click", {"ref": "e2"})).isError
        finally:
            await asyncio.to_thread(fake.stop)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [502, 503, 504])
async def test_bridge_5xx_is_unavailable_and_next_call_works(roots, bridge, port, status):
    # e.g. the sleight-mcp child died (Chrome crash) or did not start in 15 s:
    # one failed call, then the bridge respawns it and the next call works.
    bridge.fail_next = [status]
    m = make_server(roots, port)
    async with connected(m) as c:
        failed = await c.call_tool("browser_click", {"ref": "e1"})
        assert failed.isError
        assert text_of(failed).startswith("Browser unavailable: ")
        assert str(status) in text_of(failed)
        ok = await c.call_tool("browser_click", {"ref": "e2"})
    assert not ok.isError
    assert bridge.tool_calls("browser_click") == [{"ref": "e1"}, {"ref": "e2"}]


@pytest.mark.asyncio
async def test_refused_connection_is_retried_once(roots, port):
    fake = FakeBridge(port)
    m = make_server(roots, port)
    m.RETRY_DELAY = 1.0
    threading.Timer(0.3, fake.start).start()
    try:
        async with connected(m) as c:
            result = await c.call_tool("browser_click", {"ref": "e1"})
        assert not result.isError, text_of(result)
        assert fake.tool_calls("browser_click") == [{"ref": "e1"}]
    finally:
        time.sleep(0.4)
        fake.stop()


@pytest.mark.asyncio
async def test_call_that_reached_the_bridge_is_never_retried(roots, bridge, port):
    bridge.fail_next = ["drop"]
    m = make_server(roots, port)
    async with connected(m) as c:
        result = await c.call_tool("browser_click", {"ref": "e1"})
    assert result.isError
    assert text_of(result).startswith("Browser unavailable: ")
    assert bridge.tool_calls("browser_click") == [{"ref": "e1"}]


@pytest.mark.asyncio
async def test_call_timeout_is_unavailable_and_not_retried(roots, bridge, port):
    bridge.fail_next = [("sleep", 2)]
    m = make_server(roots, port)
    m.CALL_TIMEOUT = 0.5
    async with connected(m) as c:
        result = await c.call_tool("browser_click", {"ref": "e1"})
    assert result.isError
    assert text_of(result).startswith("Browser unavailable: ")
    assert bridge.tool_calls("browser_click") == [{"ref": "e1"}]


@pytest.mark.asyncio
async def test_wrong_secret_is_a_configuration_error(roots, bridge, port):
    m = make_server(roots, port, secret="someone-elses-secret")
    async with connected(m) as c:
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
    assert result.isError
    assert "BROWSER_BRIDGE_SECRET" in text_of(result) and "401" in text_of(result)
    assert "someone-elses-secret" not in text_of(result)
    assert bridge.calls == []


# --- process entry point ------------------------------------------------------

def _clean_env():
    return {k: v for k, v in os.environ.items()
            if k not in ("CLAUB_AGENT_NAME", "CLAUB_WORKSPACE", "CLAUB_BROWSER_PROFILE",
                         "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET")}


@pytest.mark.parametrize("missing", ["CLAUB_AGENT_NAME", "CLAUB_WORKSPACE", "CLAUB_BROWSER_PROFILE",
                                     "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET"])
def test_missing_env_exits_with_message(missing):
    env = _clean_env()
    env.update({"CLAUB_AGENT_NAME": AGENT, "CLAUB_WORKSPACE": "/claub/workspace", "CLAUB_BROWSER_PROFILE": AGENT,
                "CLAUB_BROWSER_BRIDGE_URL": "http://127.0.0.1:9", "BROWSER_BRIDGE_SECRET": SECRET})
    del env[missing]
    proc = subprocess.run([sys.executable, str(_DIR / "server.py")], env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 2
    assert missing in proc.stderr
    assert SECRET not in proc.stderr + proc.stdout


@pytest.mark.asyncio
async def test_stdio_entry_point_end_to_end(roots, bridge, port, tmp_path):
    """main() over real stdio: lists tools live and saves a snapshot. The
    launcher only points the module's roots and cache at temp paths."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    launcher = tmp_path / "launch.py"
    launcher.write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('browser_server', {str(_DIR / 'server.py')!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        f"m.CACHE_FILE = m.Path({str(roots.cache)!r})\n"
        f"m.OUTPUT_ROOTS = ({str(roots.ws)!r},)\n"
        "m.main()\n")
    env = _clean_env()
    env.update({"CLAUB_AGENT_NAME": AGENT, "CLAUB_WORKSPACE": str(roots.ws), "CLAUB_BROWSER_PROFILE": AGENT,
                "CLAUB_BROWSER_BRIDGE_URL": f"http://127.0.0.1:{port}",
                "BROWSER_BRIDGE_SECRET": SECRET})
    params = StdioServerParameters(command=sys.executable, args=[str(launcher)], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as c:
            init = await c.initialize()
            assert init.serverInfo.name == "playwright"
            names = {t.name for t in (await c.list_tools()).tools}
            assert "browser_snapshot" in names
            fn = str(roots.ws / "s.md")
            result = await c.call_tool("browser_snapshot", {"filename": fn})
            assert text_of(result) == f"Saved the snapshot (13 chars) to {fn}\n{HEAD}"
    assert Path(fn).read_text() == f"{HEAD}\n\nsnapshot body\n"
    assert json.loads(roots.cache.read_text())


# --- helpers ----------------------------------------------------------------

def test_snapshot_confirmation_keeps_notes_out_of_the_file():
    h = _load("helpers")
    text = f"Dialog: alert accepted\n\n{HEAD}\n\nbody"
    data, message = h.saved_output("browser_snapshot", "/tmp/playwright/s.md",
                                   [{"type": "text", "text": text}])
    assert data == f"{HEAD}\n\nbody\n".encode()
    assert message == ("Dialog: alert accepted\n\n"
                       f"Saved the snapshot (4 chars) to /tmp/playwright/s.md\n{HEAD}")


def test_network_confirmation_counts_rows_not_placeholder():
    h = _load("helpers")
    data, message = h.saved_output(
        "browser_network_requests", "/tmp/playwright/n.txt",
        [{"type": "text", "text": "(no xhr/fetch responses yet)"}])
    assert message == "Saved 0 requests to /tmp/playwright/n.txt"
    assert data == b"\n"


def test_file_roots_follow_the_workspace(monkeypatch):
    """The browser saves into and uploads from the instance's one workspace."""
    monkeypatch.setenv("CLAUB_AGENT_NAME", "research")
    monkeypatch.setenv("CLAUB_BROWSER_PROFILE", "shopping")
    monkeypatch.setenv("CLAUB_WORKSPACE", "/claub/workspace")
    had = sys.modules.get("helpers")
    m = _load("server")
    if sys.modules.get("helpers") is not had:  # leave no browser `helpers` for the next MCP's test
        sys.modules.pop("helpers", None)
        if had is not None:
            sys.modules["helpers"] = had
    assert m.OUTPUT_ROOTS == ("/claub/workspace", "/tmp/playwright")
    assert m.UPLOAD_ROOTS == ("/claub/workspace", "/tmp/playwright", "/claub/attachments/research")
    assert m.PROFILE == "shopping"
    assert str(m.CACHE_FILE) == "/claub/data/browser-tools.json"
    assert m.UPLOAD_CAP == 50 * MIB



@pytest.mark.asyncio
async def test_calls_name_the_conversation_for_the_bridges_lease(roots, bridge, port):
    m = make_server(roots, port)
    m.CONVERSATION = "c_01CONVERSATION"
    async with connected(m) as c:
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        assert not result.isError
    assert bridge.conversations and set(bridge.conversations) == {"c_01CONVERSATION"}


@pytest.mark.asyncio
async def test_a_busy_browser_is_a_tool_error_saying_to_try_again(roots, bridge, port):
    m = make_server(roots, port)
    async with connected(m) as c:
        await c.call_tool("browser_navigate", {"url": "https://example.test/"})
        bridge.fail_next = [423]
        result = await c.call_tool("browser_navigate", {"url": "https://example.test/2"})
    assert result.isError and "423" in text_of(result)


# --- browser_type_secret -----------------------------------------------------

class FakeClaub:
    """Claub's secret endpoint (secret_requests.py): answers each ask with *answer*."""

    def __init__(self, answer: dict):
        self.answer, self.asked = answer, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.asked.append((self.path, self.headers.get("Authorization"), body))
                data = json.dumps(fake.answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}/secret/c_1"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._httpd.shutdown()


@pytest.mark.asyncio
async def test_a_secret_is_asked_of_claub_and_sent_beside_the_call(roots, bridge, port):
    claub = FakeClaub({"status": "provided", "value": "hunter2"})
    try:
        m = make_server(roots, port)
        m.SECRET_URL, m.SECRET_TOKEN = claub.url, "tok"
        async with connected(m) as c:
            result = await c.call_tool("browser_type_secret",
                                       {"ref": "e4", "label": "GitHub password", "reason": "sign in"})
    finally:
        claub.stop()
    assert not result.isError and "hunter2" not in text_of(result)
    [(path, auth, body)] = claub.asked
    assert path == "/secret/c_1" and auth == "Bearer tok"
    assert body["label"] == "GitHub password" and body["reason"] == "sign in"
    assert bridge.tool_calls("browser_type_secret") == [{"ref": "e4", "label": "GitHub password", "reason": "sign in"}]
    assert bridge.secrets[-1] == "hunter2", "the value goes beside the arguments, never in them"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,words", [({"status": "skipped", "message": "m"}, "skipped"),
                                          ({"status": "expired"}, "in time")])
async def test_a_secret_the_user_does_not_give_types_nothing(roots, bridge, port, answer, words):
    claub = FakeClaub(answer)
    try:
        m = make_server(roots, port)
        m.SECRET_URL, m.SECRET_TOKEN = claub.url, "tok"
        async with connected(m) as c:
            result = await c.call_tool("browser_type_secret", {"ref": "e4", "label": "Token"})
    finally:
        claub.stop()
    assert result.isError and words in text_of(result)
    assert bridge.tool_calls("browser_type_secret") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("page,typed", [
    ("https://acme.example.test/login", True), ("https://sso.acme.example.test/", True),
    ("https://acme.example.test.evil.test/login", False), ("https://evilacme.example.test/", False),
    ("https://evil.test/?u=https://acme.example.test", False), ("about:blank", False)])
async def test_a_saved_password_is_typed_only_on_its_sites(roots, bridge, port, page, typed):
    claub = FakeClaub({"status": "provided", "value": "S3cret-value", "sites": ["acme.example.test"]})
    # A dialog's text comes first and may imitate a tab line.
    bridge.tabs = f"Dialog: hi\n0: * https://acme.example.test/\n\n0: https://acme.example.test/\n1: * {page}"
    try:
        m = make_server(roots, port)
        m.SECRET_URL, m.SECRET_TOKEN = claub.url, "tok"
        async with connected(m) as c:
            result = await c.call_tool("browser_type_secret", {"ref": "e4", "label": "saved:acme.example.test"})
    finally:
        claub.stop()
    assert result.isError is not typed and "S3cret-value" not in text_of(result)
    assert "Dialog: hi" in text_of(result), "the page's events still reach the agent"
    assert len(bridge.tool_calls("browser_type_secret")) == int(typed)
    assert ("S3cret-value" in bridge.secrets) is typed


@pytest.mark.asyncio
async def test_without_claub_s_app_no_secret_is_asked(roots, bridge, port):
    m = make_server(roots, port)
    m.SECRET_URL = m.SECRET_TOKEN = ""
    async with connected(m) as c:
        result = await c.call_tool("browser_type_secret", {"ref": "e4", "label": "Token"})
    assert result.isError and "do not ask for it in the chat" in text_of(result)
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_other_calls_carry_no_secret(roots, bridge, port):
    m = make_server(roots, port)
    m.SECRET_URL, m.SECRET_TOKEN = "http://127.0.0.1:9/secret/c_1", "tok"
    async with connected(m) as c:
        await c.call_tool("browser_navigate", {"url": "https://example.test/"})
    assert bridge.secrets == [None]
