"""The agents' browser: profile settings, process environment, output root, and bridge lease releases.

Each topic inherits a ``browser_profile`` (defaulting to its top-level topic's
agent label), which Claub passes to agent processes and their stdio servers as
``CLAUB_BROWSER_PROFILE``. Local processes may also read the browser MCP's
output directory (``OUTPUT_DIR``). ``BrowserLeases`` tells the host browser
bridge when a conversation is done with its profile; the core owns one as
``ClaubCore.browser``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

# Where the browser MCP writes its screenshots and downloads (every local agent may read them).
OUTPUT_DIR = Path("/tmp/playwright")
# Environment variable naming the browser profile for a process and its stdio servers.
PROFILE_ENV = "CLAUB_BROWSER_PROFILE"
PROFILE_RE = re.compile(r"[A-Za-z0-9_-]+\Z")

# Host browser bridge configuration (shared between health probes and lease release).
BRIDGE_URL_ENV = "CLAUB_BROWSER_BRIDGE_URL"
BRIDGE_SECRET_ENV = "BROWSER_BRIDGE_SECRET"
BRIDGE_SECRET_HEADER = "X-Bridge-Secret"
BRIDGE_LINK = ("browser_bridge", BRIDGE_URL_ENV, BRIDGE_SECRET_ENV, BRIDGE_SECRET_HEADER)
RELEASE_TIMEOUT_S = 5


def check_profile(value: Any) -> str:
    """Validate a topic's ``browser_profile`` setting."""
    if not isinstance(value, str) or not PROFILE_RE.fullmatch(value):
        raise ValueError("browser_profile: letters, digits, '-' and '_' only")
    return value


def profile_for(agent: str, settings: Any = None) -> str:
    """The browser profile a process uses: its topic's (inherited), else the agent's name."""
    return (settings.browser_profile if settings else None) or agent


def env(agent_name: str | None, browser_profile: str | None = None) -> dict[str, str]:
    """The browser environment variable Claub adds to a process (empty when neither name is known)."""
    profile = browser_profile or agent_name
    return {PROFILE_ENV: profile} if profile else {}


class BrowserLeases:
    """Frees a conversation's lease on its topic's browser profile at the browser bridge."""

    def __init__(self) -> None:
        self._releases: set[asyncio.Task] = set()

    def release(self, profile: str, conv: str) -> None:
        """Free *conv*'s lease on the browser *profile* (its topic's) at the bridge, in the background.

        Called when a turn ends and when a conversation's process stops. An
        instance without a browser bridge does nothing; a failed release is
        only logged, since the lease lapses on its own.
        """
        url = (os.environ.get(BRIDGE_URL_ENV) or "").strip().rstrip("/")
        secret = os.environ.get(BRIDGE_SECRET_ENV) or ""
        if not url or not secret:
            return
        task = asyncio.create_task(self._post_release(url, secret, profile, conv))
        self._releases.add(task)
        task.add_done_callback(self._releases.discard)

    @staticmethod
    async def _post_release(url: str, secret: str, profile: str, conv: str) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=RELEASE_TIMEOUT_S)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{url}/release/{profile}",
                    headers={BRIDGE_SECRET_HEADER: secret, "X-Claub-Conversation": conv},
                ) as resp:
                    if resp.status != 200:
                        log.warning("Releasing the browser %s for %s answered %s", profile, conv, resp.status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Could not release the browser %s for %s: %s: %s", profile, conv, type(exc).__name__, exc)

    def cancel(self) -> None:
        """Cancel the browser releases still in flight (at shutdown)."""
        for task in self._releases:
            task.cancel()
