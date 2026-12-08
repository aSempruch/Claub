"""What the bot starts on: a fixed credential, as ``claude auth status --json`` reports it.

Many CLIs run at once (a process per conversation, one-shots), and only a
credential no CLI refreshes is safe for that; a refreshable ``/login`` is
refused. The probe makes no model call, and runs in exactly the environment
the agents get (``grants.process_env``), so a credential only the server
holds does not pass.

Observed with CLI 2.1.326 (``authMethod`` / ``apiProvider`` / ``loggedIn``;
it exits 1 when not logged in and still prints its status):

- ``CLAUDE_CODE_OAUTH_TOKEN`` (``claude setup-token``): ``oauth_token``, ``firstParty``.
- ``ANTHROPIC_API_KEY``: ``api_key``, ``firstParty`` (``apiKeySource: ANTHROPIC_API_KEY``).
- ``apiKeyHelper`` in settings.json: ``api_key_helper``, ``firstParty`` (``apiKeySource: apiKeyHelper``).
- ``CLAUDE_CODE_USE_BEDROCK=1``: ``third_party``, ``bedrock``.
- nothing: ``none``, ``loggedIn: false``.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from claude_assistant.config import AssistantConfig
from claude_assistant.grants import process_env

log = logging.getLogger(__name__)

ACCEPTED_METHODS = frozenset({"oauth_token", "api_key", "api_key_helper", "third_party"})


@dataclass(frozen=True)
class AuthStatus:
    method: str
    provider: str
    logged_in: bool


def probe(env: Mapping[str, str], timeout: float = 30) -> AuthStatus | None:
    """What ``claude auth status --json`` reports run with *env*; None when it cannot run or be read."""
    try:
        done = subprocess.run(
            ["claude", "auth", "status", "--json"], env=dict(env), capture_output=True, text=True, timeout=timeout,
        )
        data = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        log.warning("`claude auth status --json` failed", exc_info=True)
        return None
    if not isinstance(data, dict):
        return None
    return AuthStatus(str(data.get("authMethod", "")), str(data.get("apiProvider", "")), bool(data.get("loggedIn")))


def refusal(status: AuthStatus | None) -> str | None:
    """None when the bot may start on *status*; else why not, for the log."""
    if status is None:
        return ("Not starting: `claude auth status --json` could not be run or read. "
                "Check that `claude` is on PATH and runs.")
    if not status.logged_in:
        return ("Not starting: Claude Code is not logged in for the agents' environment. Give it a fixed credential: "
                "CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`, an API key, an apiKeyHelper or a cloud provider.")
    if status.method not in ACCEPTED_METHODS:
        return (f"Not starting: Claude Code authenticates with {status.method!r}, a refreshable login (/login), "
                "which many CLIs at once cannot share. Use a fixed credential instead: CLAUDE_CODE_OAUTH_TOKEN "
                "from `claude setup-token`, an API key, an apiKeyHelper or a cloud provider.")
    return None


def require_auth(config: AssistantConfig) -> None:
    """Exit 2 unless the agents' environment has a fixed credential; log the method it has."""
    status = probe(process_env(os.environ, config.pass_env))
    reason = refusal(status)
    if reason is not None:
        log.error("%s", reason)
        sys.exit(2)
    log.info("Claude Code authenticates with %s (provider %s)", status.method, status.provider)
