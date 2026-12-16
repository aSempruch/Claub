"""The agents' browser: profile checks, process environment, and bridge lease releases."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from claude_assistant import browser


def test_profile_validation_resolution_and_env() -> None:
    assert browser.check_profile("work_1-a") == "work_1-a"
    for bad in ("", "has space", "../x", "a/b", 123, None):
        with pytest.raises(ValueError, match="browser_profile"):
            browser.check_profile(bad)
    assert browser.profile_for("main", None) == "main"
    assert browser.profile_for("main", SimpleNamespace(browser_profile=None)) == "main"
    assert browser.profile_for("main", SimpleNamespace(browser_profile="shopping")) == "shopping"
    assert browser.env("main", None) == {browser.PROFILE_ENV: "main"}
    assert browser.env("main", "shopping") == {browser.PROFILE_ENV: "shopping"}
    assert browser.env(None, "shopping") == {browser.PROFILE_ENV: "shopping"}
    assert browser.env(None, None) == {}


@pytest.mark.asyncio
async def test_browser_leases_cancel_stops_inflight_releases(monkeypatch) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(url, secret, profile, conv):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    leases = browser.BrowserLeases()
    monkeypatch.setenv(browser.BRIDGE_URL_ENV, "http://127.0.0.1:9")
    monkeypatch.setenv(browser.BRIDGE_SECRET_ENV, "sec")
    monkeypatch.setattr(leases, "_post_release", slow)
    leases.release("main", "c_1")
    await started.wait()
    leases.cancel()
    await asyncio.gather(*list(leases._releases), return_exceptions=True)
    assert cancelled.is_set() and not leases._releases
