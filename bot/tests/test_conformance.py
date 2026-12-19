"""The protocol v2 conformance suite (protocol/v2/conformance) against its targets.

The suite runs in its own uv project. Each target lists what it implements in
`GET /_test/features`; a case needing anything else is skipped, and the suite reports which
features it skipped, so a case can be neither silently skipped nor silently unimplemented.
The fake implements everything. The server (`claude_assistant.conformance_server`) implements
`EXPECTED_SERVER_FEATURES`; each server task adds what it builds, and the run asserts that what
it skipped is exactly the rest of what the cases need.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CONFORMANCE = Path(__file__).resolve().parents[2] / "protocol" / "v2" / "conformance"


def _run_suite(target: str, report: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    return subprocess.run(
        ["uv", "run", "--project", str(CONFORMANCE), "pytest", "-q", "-p", "no:cacheprovider",
         f"--target={target}", f"--features-report={report}"],
        cwd=CONFORMANCE, capture_output=True, text=True, env=env, timeout=600,
    )


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
@pytest.mark.timeout(620)
def test_the_fake_passes(tmp_path: Path) -> None:
    report = tmp_path / "features.json"
    result = _run_suite("fake", report)
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-3000:]
    assert json.loads(report.read_text())["skipped"] == [], "the fake lists every feature, so nothing is skipped"


# Group A on the server (plan step 4, slice 1), but creating topics (task 14); the test clock, the restart and
# the admin command as an outside writer, which the day case uses.
EXPECTED_SERVER_FEATURES = {
    "sync", "topics.read", "conversations.list", "messages.page", "send", "send.dispositions", "uploads",
    "changes", "events", "run", "interrupt", "send_now", "auth", "client_version", "clock", "restart", "admin", "read_marks",
    "attention", "pins", "activity", "reply_delta", "route", "schedules.summary",
    "topics.create", "topics.patch", "topics.log", "idempotency",
    "topics.move", "topics.close", "topics.reopen",
    "conversations.patch", "conversations.move", "conversations.promote", "conversations.trash", "conversations.clear", "conversations.compact",
    "top_level", "instructions",
    "devices", "presence", "pushes",
    "search", "schedules", "reminders", "calls", "ask", "speech", "dictate", "dictate_resume", "prepare",
    "embeds",
}


def _case_features() -> set[str]:
    """Every feature a case of the suite declares it needs."""
    found: set[str] = set()
    for path in (CONFORMANCE / "cases").glob("test_*.py"):
        for args in re.findall(r"needs\(([^)]*)\)", path.read_text()):
            found.update(re.findall(r'"([^"]+)"', args))
    return found


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
@pytest.mark.timeout(620)
def test_the_server_passes(tmp_path: Path) -> None:
    report = tmp_path / "features.json"
    result = _run_suite("server", report)
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-3000:]
    features = json.loads(report.read_text())
    assert set(features["target"]) == EXPECTED_SERVER_FEATURES
    assert set(features["skipped"]) == _case_features() - EXPECTED_SERVER_FEATURES, (
        "a case was skipped that the server should run, or the server lacks a feature it claims")


def test_a_normal_start_has_no_test_routes(tmp_path, monkeypatch) -> None:
    """/_test exists only in the conformance server: the connector a normal start builds has none."""
    from starlette.testclient import TestClient

    from tests.fakes import V2Harness

    h = V2Harness(tmp_path, monkeypatch)
    try:
        paths = [getattr(r, "path", "") for r in h.app.app.routes]
        assert not any(p.startswith("/_test") for p in paths)
        with TestClient(h.app.app) as client:
            assert client.post("/_test/reset", json={}).status_code == 404
            assert client.get("/_test/features").status_code == 404
    finally:
        h.close()
    from claude_assistant import app_connector, main

    for module in (app_connector, main):
        assert "/_test" not in Path(module.__file__).read_text()
