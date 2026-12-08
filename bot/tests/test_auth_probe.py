"""The bot starts on any fixed credential the CLI reports (``claude auth status --json``), never on a refreshable login."""
from __future__ import annotations

import json
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from claude_assistant import auth_probe
from claude_assistant.auth_probe import AuthStatus, probe, refusal, require_auth
from claude_assistant.config import AssistantConfig


def _ran(payload: dict | str, returncode: int = 0):
    """A stand-in for subprocess.run that prints *payload* (JSON) and records what it was given."""
    seen: dict = {}

    def run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        out = payload if isinstance(payload, str) else json.dumps(payload)
        return SimpleNamespace(returncode=returncode, stdout=out, stderr="")

    return run, seen


def _status(method: str, provider: str = "firstParty", logged_in: bool = True) -> dict:
    return {"loggedIn": logged_in, "authMethod": method, "apiProvider": provider}


def test_a_fixed_token_is_accepted() -> None:
    run, seen = _ran(_status("oauth_token"))
    with patch("subprocess.run", run):
        status = probe({"PATH": "/bin"})
    assert status == AuthStatus("oauth_token", "firstParty", True)
    assert seen["argv"] == ["claude", "auth", "status", "--json"]
    assert refusal(status) is None


@pytest.mark.parametrize("method, provider", [
    ("api_key", "firstParty"), ("api_key_helper", "firstParty"), ("third_party", "bedrock"), ("third_party", "vertex"),
])
def test_an_api_key_and_a_cloud_provider_are_accepted(method: str, provider: str) -> None:
    run, _ = _ran(_status(method, provider))
    with patch("subprocess.run", run):
        assert refusal(probe({})) is None


def test_a_refreshable_login_is_refused() -> None:
    run, _ = _ran(_status("claude.ai"))
    with patch("subprocess.run", run):
        reason = refusal(probe({}))
    assert reason is not None and "/login" in reason and "claude setup-token" in reason


def test_not_logged_in_is_refused() -> None:
    run, _ = _ran(_status("none", logged_in=False), returncode=1)  # the CLI exits 1, and still prints its status
    with patch("subprocess.run", run):
        status = probe({})
    assert status == AuthStatus("none", "firstParty", False)
    assert "not logged in" in refusal(status)


@pytest.mark.parametrize("run", [
    "missing", "timeout", "garbage", "not an object",
])
def test_a_missing_claude_or_unreadable_output_is_refused(run: str) -> None:
    def missing(*a, **k):
        raise FileNotFoundError("claude")

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("claude", 30)

    fakes = {"missing": missing, "timeout": timeout, "garbage": _ran("not json")[0], "not an object": _ran("[1]")[0]}
    with patch("subprocess.run", fakes[run]):
        status = probe({})
    assert status is None
    assert "claude auth status" in refusal(None)


def test_the_probe_sees_only_the_process_environment(monkeypatch) -> None:
    """A token only the server has must not pass the check: the probe runs in the agents' environment."""
    monkeypatch.setenv("SERVER_ONLY_SECRET", "x")
    monkeypatch.setenv("PASSED_ON", "y")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-test")
    run, seen = _ran(_status("oauth_token"))
    with patch("subprocess.run", run):
        require_auth(AssistantConfig(pass_env=["PASSED_ON"]))
    env = seen["kwargs"]["env"]
    assert "SERVER_ONLY_SECRET" not in env
    assert env["PASSED_ON"] == "y" and env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test"


def test_require_auth_logs_the_method_or_exits(caplog) -> None:
    run, _ = _ran(_status("third_party", "bedrock"))
    with patch("subprocess.run", run), caplog.at_level(logging.INFO, logger=auth_probe.log.name):
        require_auth(AssistantConfig())
    assert "third_party" in caplog.text and "bedrock" in caplog.text
    run, _ = _ran(_status("claude.ai"))
    with patch("subprocess.run", run), pytest.raises(SystemExit) as exited:
        require_auth(AssistantConfig())
    assert exited.value.code == 2
    assert "Not starting" in caplog.text and "/login" in caplog.text
