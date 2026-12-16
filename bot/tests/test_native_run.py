"""Claub runs as a plain process, outside any container (README, "Running without Docker").

The bot is started the way the README says (``python -m claude_assistant.main`` is what ``uv run
claude-assistant`` runs) with an instance home in a temporary folder: the user's own Claude Code
setup (``runtime.claude_config: host``), the app on loopback with ``app.auth: local``, no push and
the repository's built web app if there is one. A stub ``claude`` on ``PATH`` answers only the
startup login check. The test reads the app API and the harness server's health over HTTP, so a
path that only exists in the image (``/app/...``, ``/claub``) fails it.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
START_TIMEOUT_S = 60


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"Host": "127.0.0.1"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


@pytest.fixture
def native(tmp_path):
    """A running bot on a fresh instance home; yields (app port, mcp port, home)."""
    home, bin_dir = tmp_path / "home", tmp_path / "bin"
    (home / "config").mkdir(parents=True)
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    status = {"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}
    claude.write_text(f"#!/bin/sh\necho '{json.dumps(status)}'\n")
    claude.chmod(0o755)
    app_port, mcp_port = _free_port(), _free_port()
    web = REPO / "web" / "dist"
    (home / "config" / "INSTRUCTIONS.md").write_text("Be helpful.\n")
    (home / "config" / "claub.yaml").write_text(
        "version: 1\n"
        "model: sonnet\n"
        "runtime:\n  claude_config: host\n"
        "app:\n"
        "  enabled: true\n"
        f"  url: http://127.0.0.1:{app_port}\n"
        "  bind: 127.0.0.1\n"
        "  auth: local\n"
        "  push: false\n"
        + (f"  web: {web}\n" if (web / "index.html").is_file() else "")
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUB_") and k != "DISCORD_BOT_TOKEN"}
    env.update(
        CLAUB_HOME=str(home), CLAUB_APP_PORT=str(app_port), CLAUB_MCP_PORT=str(mcp_port),
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
    )
    log = tmp_path / "bot.log"
    with log.open("wb") as out:
        bot = subprocess.Popen(
            [sys.executable, "-c", "from claude_assistant.main import main; main()"],
            env=env, stdout=out, stderr=subprocess.STDOUT, cwd=tmp_path,
        )
    try:
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            if bot.poll() is not None:
                pytest.fail(f"the bot exited {bot.returncode}:\n{log.read_text()[-4000:]}")
            try:
                if _get(f"http://127.0.0.1:{app_port}/app/v2/sync")[0] == 200:
                    break
            except OSError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"the app API did not answer within {START_TIMEOUT_S} s:\n{log.read_text()[-4000:]}")
            time.sleep(0.5)
        yield app_port, mcp_port, home
    finally:
        bot.terminate()
        try:
            bot.wait(timeout=20)
        except subprocess.TimeoutExpired:
            bot.kill()
            bot.wait()


def test_it_runs_outside_a_container_on_the_users_own_claude_setup(native) -> None:
    app_port, mcp_port, home = native
    status, body = _get(f"http://127.0.0.1:{app_port}/app/v2/sync")
    assert status == 200
    assert any(topic["root"] for topic in json.loads(body)["topics"])
    assert _get(f"http://127.0.0.1:{mcp_port}/healthz") == (200, b'{"ok": true}')
    assert (home / "data" / "claub.sqlite3").is_file()
    assert (home / "workspace" / "topics").is_dir()


def test_the_web_app_is_served_from_the_repository(native) -> None:
    if not (REPO / "web" / "dist" / "index.html").is_file():
        pytest.skip("web/dist is not built (cd web && npm ci && npm run build)")
    app_port, _, _ = native
    status, body = _get(f"http://127.0.0.1:{app_port}/")
    assert status == 200 and b"<html" in body.lower()
