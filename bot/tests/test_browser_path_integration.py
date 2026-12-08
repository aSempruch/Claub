"""The browser path end to end, with every real component and no browser.

The real bridge (scripts/playwright-bridge/bridge.py) runs as a subprocess
on a free port with a temp config and profiles root. It spawns the real
sleight-mcp from this checkout's venv. The real container-side MCP server
(mcps/browser/server.py) runs over stdio, driven by an MCP client, and
calls the bridge. Only tools that never open a page run (the tool list,
browser_handle_dialog, browser_file_upload with no chooser open, an
unknown tool), so Chrome never starts. Nothing here contacts the live
bridge.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

pytestmark = pytest.mark.timeout(180)

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = ROOT / "scripts" / "playwright-bridge" / "bridge.py"
SLEIGHT_MCP = ROOT / "scripts" / "playwright-bridge" / "sleight-mcp" / ".venv" / "bin" / "sleight-mcp"
BROWSER_SERVER = ROOT / "mcps" / "browser" / "server.py"
INSTANCE, SECRET, AGENT = "alpha", "integration-secret-alpha", "main"
UPLOAD_DESCRIPTION = ("Pick files in the file chooser that the last click opened. "
                      "Paths are absolute. No paths cancels the chooser.")

requires_sleight_mcp = pytest.mark.skipif(
    not SLEIGHT_MCP.exists(),
    reason="sleight-mcp venv not synced (cd scripts/playwright-bridge/sleight-mcp && uv sync --frozen)")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Bridge:
    """The real bridge as a subprocess; stop() and start() keep its port."""

    def __init__(self, tmp: Path):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.profiles = tmp / "profiles"
        (tmp / "sleight.json").write_text(json.dumps({"action_snapshots": False}))
        self.config = tmp / "bridge.json"
        self.config.write_text(json.dumps({
            "listen_host": "127.0.0.1", "listen_port": self.port,
            "profiles_root": str(self.profiles),
            "sleight_mcp_command": [str(SLEIGHT_MCP), "--config", str(tmp / "sleight.json")],
            "instances": {INSTANCE: {"secret": SECRET}},
        }))
        self.log = tmp / "bridge.log"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        with open(self.log, "a") as log:
            self.proc = subprocess.Popen([sys.executable, str(BRIDGE), "--config", str(self.config)],
                                         stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            assert self.proc.poll() is None, self.log.read_text()
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            time.sleep(0.05)
        raise AssertionError(f"bridge did not listen:\n{self.log.read_text()}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()  # the bridge stops its sleight-mcp children
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def get(self, path: str) -> tuple[int, object]:
        req = urllib.request.Request(self.url + path, headers={"X-Bridge-Secret": SECRET})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")


@pytest.fixture
def bridge(tmp_path):
    b = Bridge(tmp_path)
    b.start()
    yield b
    b.stop()


@pytest.fixture
def container(tmp_path):
    """The container paths the browser MCP uses, under tmp_path."""
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True)
    return {"ws": ws, "pw": tmp_path / "playwright", "att": tmp_path / "attachments" / AGENT,
            "cache": tmp_path / "data" / "browser-tools.json"}


def launcher(tmp: Path, container: dict) -> Path:
    """Runs server.main() with its roots and cache pointed at temp paths."""
    path = tmp / "launch_browser_mcp.py"
    container["cache"].parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('browser_server', {str(BROWSER_SERVER)!r})\n"
        "m = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(m)\n"
        f"m.CACHE_FILE = m.Path({str(container['cache'])!r})\n"
        f"m.OUTPUT_ROOTS = ({str(container['ws'])!r}, {str(container['pw'])!r})\n"
        f"m.UPLOAD_ROOTS = m.OUTPUT_ROOTS + ({str(container['att'])!r},)\n"
        "m.main()\n")
    return path


@contextlib.asynccontextmanager
async def browser_mcp(tmp: Path, container: dict, bridge_url: str, secret: str = SECRET):
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUB_AGENT_NAME", "CLAUB_WORKSPACE", "CLAUB_BROWSER_PROFILE",
                        "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET")}
    env.update({"CLAUB_AGENT_NAME": AGENT, "CLAUB_WORKSPACE": str(container["ws"]),
                "CLAUB_BROWSER_PROFILE": AGENT, "CLAUB_BROWSER_BRIDGE_URL": bridge_url,
                "BROWSER_BRIDGE_SECRET": secret})
    params = StdioServerParameters(command=sys.executable,
                                   args=[str(launcher(tmp, container))], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as session:
            await session.initialize()
            yield session


def text_of(result: types.CallToolResult) -> str:
    return "".join(c.text for c in result.content if c.type == "text")


def refs(node) -> list[str]:
    """Every $ref in a schema, and whether any $defs is present."""
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$defs", "definitions"):
                found.append(f"{key}={value!r}"[:80])
            found += refs(value)
    elif isinstance(node, list):
        for item in node:
            found += refs(item)
    return found


def no_chrome(bridge: Bridge) -> bool:
    """No Chrome uses the agent's profile (the tools that ran never open a page)."""
    needle = f"--user-data-dir={bridge.profiles / INSTANCE / AGENT} "
    commands = subprocess.run(["ps", "-A", "-ww", "-o", "command="], capture_output=True, text=True).stdout
    return not any(needle in line + " " for line in commands.splitlines() if "chrome" in line.lower())


@requires_sleight_mcp
@pytest.mark.asyncio
async def test_browser_path_end_to_end(tmp_path, bridge, container):
    upload = container["ws"] / "cv.pdf"
    upload.write_bytes(b"%PDF-1.4 integration\n")

    async with browser_mcp(tmp_path, container, bridge.url) as c:
        # No cache yet: the list comes live from sleight-mcp through the bridge.
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert {"browser_navigate", "browser_snapshot", "browser_handle_dialog",
                "browser_file_upload"} <= set(tools)
        up = tools["browser_file_upload"]
        assert up.description == UPLOAD_DESCRIPTION
        assert set(up.inputSchema["properties"]) == {"paths"}
        for tool in tools.values():
            assert refs(tool.inputSchema) == [], tool.name
            Draft202012Validator.check_schema(tool.inputSchema)
        validator = Draft202012Validator(up.inputSchema)
        assert validator.is_valid({"paths": [str(upload)]}) and validator.is_valid({})
        assert not validator.is_valid({"paths": "not-a-list"})
        cached = json.loads(container["cache"].read_text())
        assert [t["name"] for t in cached] == list(tools)

        # A call round-trips to sleight-mcp and back.
        result = await c.call_tool("browser_handle_dialog", {"accept": True})
        assert not result.isError, text_of(result)
        assert text_of(result) == ("The next dialog will be accepted. "
                                   "Repeat the action that opens it.")

        # Upstream tool errors reach the client as tool errors, with its text:
        # the file goes over as bytes, but no chooser is open.
        result = await c.call_tool("browser_file_upload", {"paths": [str(upload)]})
        assert result.isError and "No file chooser" in text_of(result), text_of(result)
        result = await c.call_tool("browser_file_upload", {})
        assert result.isError and "No file chooser" in text_of(result), text_of(result)

        # A tool the browser does not have.
        result = await c.call_tool("browser_nope", {})
        assert result.isError and "browser_nope" in text_of(result), text_of(result)

        # The bridge goes away: one clear failure, then the same server
        # process works again once the bridge is back.
        bridge.stop()
        result = await c.call_tool("browser_handle_dialog", {"accept": False})
        assert result.isError and text_of(result).startswith("Browser unavailable: "), \
            text_of(result)
        bridge.start()
        result = await c.call_tool("browser_handle_dialog", {"accept": False})
        assert not result.isError, text_of(result)
        assert text_of(result).startswith("The next dialog will be dismissed.")

    status, body = bridge.get("/status")
    assert status == 200 and set(body) == {AGENT} and body[AGENT]["alive"]
    assert (bridge.profiles / INSTANCE / AGENT).is_dir()
    assert no_chrome(bridge)


@requires_sleight_mcp
@pytest.mark.asyncio
async def test_wrong_secret_is_a_configuration_error(tmp_path, bridge, container):
    wrong = "not-the-secret-of-anyone"
    async with browser_mcp(tmp_path, container, bridge.url, secret=wrong) as c:
        # No cache and the bridge refuses: no tools, rather than a hang.
        assert (await c.list_tools()).tools == []
        result = await c.call_tool("browser_handle_dialog", {"accept": True})
    assert result.isError
    text = text_of(result)
    assert "BROWSER_BRIDGE_SECRET" in text and "401" in text, text
    assert wrong not in text and SECRET not in text
    assert not container["cache"].exists()
    # The refused requests never started a browser server.
    assert bridge.get("/status") == (200, {})
    assert not (bridge.profiles / INSTANCE).exists()
