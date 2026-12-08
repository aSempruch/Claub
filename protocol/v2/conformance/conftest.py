"""Runs the cases against one target.

    --target fake     starts protocol/v2/fake/fake_claub.py on a free loopback port (default)
    --target server   starts `python -m claude_assistant.conformance_server` from bot/ (step 4, task 10)
    --target url      drives one already running: --base-url, --control-url, --token

Each case declares what it needs with `@pytest.mark.needs("feature", ...)`; a case whose
feature the target does not list in `GET /_test/features` is skipped, and
`--features-report <file>` writes which features were skipped, so a caller can check that
nothing is skipped by accident.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from client import Client  # noqa: E402

V2 = Path(__file__).resolve().parents[1]
REPO = V2.parents[1]
TOKEN = "conformance-token"
_skipped: set[str] = set()
_features: set[str] = set()


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("conformance")
    g.addoption("--target", choices=["fake", "server", "url"], default="fake")
    g.addoption("--base-url")
    g.addoption("--control-url")
    g.addoption("--token", default=TOKEN)
    g.addoption("--features-report", help="write the skipped features here, as JSON")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "needs(*features): the features of /_test/features this case needs")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(control: str, proc: subprocess.Popen | None, log: Path | None) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"the target exited with {proc.returncode}:\n{log.read_text() if log else ''}")
        try:
            if httpx.get(control + "/_test/features", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"the target did not answer within 60 s:\n{log.read_text() if log else ''}")


@pytest.fixture(scope="session")
def target(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict]:
    kind = request.config.getoption("--target")
    token = request.config.getoption("--token")
    if kind == "url":
        base = request.config.getoption("--base-url")
        control = request.config.getoption("--control-url") or base
        if not base:
            raise pytest.UsageError("--target url needs --base-url")
        _wait_ready(control, None, None)
        yield {"base": base, "control": control, "token": token}
        return
    port = _free_port()
    log = tmp_path_factory.mktemp("target") / "target.log"
    if kind == "fake":
        argv = [sys.executable, str(V2 / "fake" / "fake_claub.py"), "--port", str(port), "--token", token]
        cwd = V2 / "fake"
    else:
        argv = ["uv", "run", "--project", str(REPO / "bot"), "python", "-m", "claude_assistant.conformance_server",
                "--port", str(port), "--token", token, "--data", str(tmp_path_factory.mktemp("data"))]
        cwd = REPO / "bot"
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    with log.open("w") as out:
        proc = subprocess.Popen(argv, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_ready(base, proc, log)
        yield {"base": base, "control": base, "token": token}
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="session")
def features(target: dict) -> set[str]:
    r = httpx.get(target["control"] + "/_test/features", timeout=10)
    _features.update(r.json()["features"])
    return set(_features)


@pytest.fixture
def client(target: dict, features: set[str], request: pytest.FixtureRequest) -> Iterator[Client]:
    """A client on a freshly reset target; skips the case when the target lacks a feature it needs."""
    needed = {f for m in request.node.iter_markers("needs") for f in m.args}
    missing = needed - features
    if missing:
        _skipped.update(missing)
        pytest.skip(f"the target does not implement {sorted(missing)}")
    c = Client(target["base"], target["control"], target["token"])
    c.test("POST", "/reset", {}, expect=200)
    yield c
    c.close()


def pytest_sessionfinish(session: pytest.Session) -> None:
    path = session.config.getoption("--features-report")
    if path:
        Path(path).write_text(json.dumps({"skipped": sorted(_skipped), "target": sorted(_features)}))
