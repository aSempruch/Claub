"""The links to the host-side bridges: their health probes, and freeing a conversation's browser lease.

``BridgeLinks`` probes each configured bridge's ``/status`` (``LINKS``) and
reports it to ``Health`` (``browser_bridge``, ``exec_bridge``), and tells the
browser bridge when a conversation is done with its topic's browser profile.
The core owns one, as ``ClaubCore.bridges``.
"""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

from claude_assistant.health import Health

log = logging.getLogger(__name__)

# How often the bridges' status routes are probed, how long one probe may
# take, and how many failures in a row count as down (the tunnel to the Mac
# recovers in seconds).
LINK_PROBE_INTERVAL_S = 300
LINK_PROBE_TIMEOUT_S = 5
LINK_PROBE_FAILURES = 2
# Each bridge's (subsystem, URL env, secret env, secret header); its GET /status
# answers with the caller's instance only.
LINKS = (
    ("browser_bridge", "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET", "X-Bridge-Secret"),
    ("exec_bridge", "EXEC_BRIDGE_URL", "EXEC_BRIDGE_SECRET", "X-Exec-Secret"),
)


class BridgeLinks:
    """Probes the bridges and frees browser leases at the browser bridge."""

    def __init__(self, health: Health) -> None:
        self.health = health
        self._browser_releases: set[asyncio.Task] = set()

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

    def release_browser(self, profile: str, conv: str) -> None:
        """Free *conv*'s lease on the browser *profile* (its topic's) at the bridge, in the background.

        Called when a turn ends and when a conversation's process stops. An
        instance without a browser bridge does nothing; a failed release is
        only logged, since the lease lapses on its own.
        """
        url = (os.environ.get("CLAUB_BROWSER_BRIDGE_URL") or "").strip().rstrip("/")
        secret = os.environ.get("BROWSER_BRIDGE_SECRET") or ""
        if not url or not secret:
            return
        task = asyncio.create_task(self._post_release(url, secret, profile, conv))
        self._browser_releases.add(task)
        task.add_done_callback(self._browser_releases.discard)

    @staticmethod
    async def _post_release(url: str, secret: str, profile: str, conv: str) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=LINK_PROBE_TIMEOUT_S)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{url}/release/{profile}",
                    headers={"X-Bridge-Secret": secret, "X-Claub-Conversation": conv},
                ) as resp:
                    if resp.status != 200:
                        log.warning("Releasing the browser %s for %s answered %s", profile, conv, resp.status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Could not release the browser %s for %s: %s: %s", profile, conv, type(exc).__name__, exc)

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

    def cancel_releases(self) -> None:
        """Cancel the browser releases still in flight (at shutdown)."""
        for task in self._browser_releases:
            task.cancel()
