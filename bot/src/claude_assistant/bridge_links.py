"""The links to the host-side bridges: their health probes.

``BridgeLinks`` probes each configured bridge's ``/status`` (``LINKS``) and
reports it to ``Health`` (``browser_bridge``, ``exec_bridge``). The core owns
one, as ``ClaubCore.bridges``.
"""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

from claude_assistant import browser
from claude_assistant.health import Health

log = logging.getLogger(__name__)

# How often the bridges' status routes are probed, how long one probe may
# take, and how many failures in a row count as down (the tunnel to the host
# recovers in seconds).
LINK_PROBE_INTERVAL_S = 300
LINK_PROBE_TIMEOUT_S = 5
LINK_PROBE_FAILURES = 2
# Each bridge's (subsystem, URL env, secret env, secret header); its GET /status
# answers with the caller's instance only.
LINKS = (
    browser.BRIDGE_LINK,
    ("exec_bridge", "EXEC_BRIDGE_URL", "EXEC_BRIDGE_SECRET", "X-Exec-Secret"),
)


class BridgeLinks:
    """Probes the configured host-side bridges' ``/status`` routes."""

    def __init__(self, health: Health) -> None:
        self.health = health

    async def probe_links(self) -> None:
        """Every ``LINK_PROBE_INTERVAL_S``, GET each configured bridge's ``/status`` with its secret.

        ``LINK_PROBE_FAILURES`` failures in a row are a failure of
        ``browser_bridge`` or ``exec_bridge``; a bridge whose URL is not set
        is not probed.
        """
        misses: dict[str, int] = {}
        try:
            while True:
                await asyncio.sleep(LINK_PROBE_INTERVAL_S)
                for subsystem, url_env, secret_env, header in LINKS:
                    url = (os.environ.get(url_env) or "").strip().rstrip("/")
                    if not url:
                        continue
                    error = await self._probe(f"{url}/status", {header: os.environ.get(secret_env, "")})
                    if error is None:
                        misses[subsystem] = 0
                        self.health.ok(subsystem)
                        continue
                    misses[subsystem] = misses.get(subsystem, 0) + 1
                    log.warning("%s probe failed (%d in a row): %s", subsystem, misses[subsystem], error)
                    if misses[subsystem] >= LINK_PROBE_FAILURES:
                        self.health.fail(subsystem, error)
        except asyncio.CancelledError:
            return

    @staticmethod
    async def _probe(url: str, headers: dict[str, str]) -> str | None:
        """None when *url* answers 200 within ``LINK_PROBE_TIMEOUT_S``, else what went wrong."""
        try:
            timeout = aiohttp.ClientTimeout(total=LINK_PROBE_TIMEOUT_S)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status == 200:
                        return None
                    return f"GET /status answered {resp.status}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return f"GET /status failed: {type(exc).__name__}: {exc}".rstrip(": ")
