"""How much of the subscription limits is used: five-hour and weekly windows across providers.

Each provider reports its plan's usage in its own event (``Provider.usage_event``), which it parses
(``Provider.read_usage``) into ``five_hour`` and ``seven_day`` windows.

``UsageTracker`` keeps the newest per-provider reports in ``data/usage.json`` (surviving restarts)
and notifies listeners (the app's ``/events`` sockets, a ``usage`` frame) when anything changes.
Top-level ``five_hour`` / ``seven_day`` / ``observed_at`` stay backward-compatible for older clients
(the fallback provider's, Claude's, when it reported), while ``providers`` (protocol 2.20) carries
each provider separately, with when the user last messaged it (``used_at``, 2.56), which orders the meters.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import providers as provider_registry
from .providers import FALLBACK, WINDOWS, Provider, ProviderUsage, Window

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubscriptionUsage:
    windows: dict[str, Window]  # by name in ``WINDOWS``; a window not reported is absent
    observed_at: float
    providers: dict[str, ProviderUsage] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """The protocol's ``UsageFrame`` (2.10; ``providers`` in 2.20)."""
        frame: dict[str, Any] = {"type": "usage", "observed_at": self.observed_at}
        for name in WINDOWS:
            window = self.windows.get(name)
            frame[name] = None if window is None else {
                "utilization": window.utilization, "resets_at": window.resets_at,
            }
        if self.providers:
            frame["providers"] = {key: prov.to_json() for key, prov in sorted(self.providers.items())}
        return frame


def _label(key: str) -> str:
    return next((p.usage_label for p in provider_registry.PROVIDERS if p.usage_key == key), key.title())


def _windows_from_dict(data: dict) -> dict[str, Window]:
    return {
        name: Window(float(data[name]["utilization"]), float(data[name]["resets_at"]))
        for name in WINDOWS if isinstance(data.get(name), dict)
    }


def _load(path: Path) -> tuple[dict[str, ProviderUsage], dict[str, float]]:
    """What the file holds: each provider's newest report, and when the user last messaged each provider."""
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return {}, {}
        providers: dict[str, ProviderUsage] = {}
        raw_providers = data.get("providers")
        if isinstance(raw_providers, dict):
            for key, item in raw_providers.items():
                if isinstance(item, dict):
                    wins = _windows_from_dict(item)
                    if wins:
                        providers[key] = ProviderUsage(
                            str(item.get("label") or _label(key)),
                            wins,
                            float(item["observed_at"]),
                        )
        windows = _windows_from_dict(data)
        if windows and not raw_providers:
            providers[FALLBACK.usage_key] = ProviderUsage(FALLBACK.usage_label, windows, float(data["observed_at"]))
        return providers, {key: float(at) for key, at in data.get("used", {}).items()}
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.warning("Ignoring the unreadable usage file %s", path, exc_info=True)
        return {}, {}


class UsageTracker:
    """The newest subscription usage across *providers* (the instance's), kept in *path*; listeners hear each
    change. What the file holds of another provider is dropped, and its events are ignored."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time,
                 providers: tuple[Provider, ...] | None = None) -> None:
        self.path = path
        self._clock = clock
        # None: every provider (``PROVIDERS``).
        providers = provider_registry.PROVIDERS if providers is None else providers
        self._enabled = providers
        self._providers, self._used = _load(path)
        if providers != provider_registry.PROVIDERS:
            enabled = {p.usage_key for p in providers}
            self._providers = {key: prov for key, prov in self._providers.items() if key in enabled}
        self.latest = self._compose()
        self._listeners: list[Callable[[SubscriptionUsage], None]] = []

    def listen(self, listener: Callable[[SubscriptionUsage], None]) -> None:
        self._listeners.append(listener)

    def _compose(self) -> SubscriptionUsage | None:
        if not self._providers:
            return None
        primary = self._providers.get(FALLBACK.usage_key) or max(self._providers.values(), key=lambda p: p.observed_at)
        multi_or_non_claude = len(self._providers) > 1 or FALLBACK.usage_key not in self._providers
        return SubscriptionUsage(
            windows=dict(primary.windows),
            observed_at=max(p.observed_at for p in self._providers.values()),
            providers={
                key: replace(prov, used_at=self._used.get(key)) for key, prov in self._providers.items()
            } if multi_or_non_claude else {},
        )

    def used(self, provider: Provider) -> None:
        """The user sent a message to a conversation on *provider*: its meter comes first. Listeners hear it only
        when another provider was the last one."""
        key = provider.usage_key
        was_last = key == max(self._used, key=self._used.__getitem__, default=None)
        self._used[key] = self._clock()
        self.latest = self._compose()
        self._save()
        if not was_last and key in self._providers:
            self._tell()

    def observe(self, event: dict) -> None:
        """Observe a provider's usage event (Claude's ``rate_limit_event``, an ``agy_usage`` probe result,
        a ``codex_quota`` snapshot); any other event is ignored."""
        now = self._clock()
        provider = next((p for p in self._enabled if p.usage_event == event.get("type")), None)
        if provider is None:
            return
        prov = provider.read_usage(event, now)
        if prov is None:
            return
        key = provider.usage_key

        previous_prov = self._providers.get(key)
        self._providers[key] = prov
        changed = previous_prov is None or previous_prov.windows != prov.windows
        self.latest = self._compose()
        self._save()
        if changed:
            self._tell()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            body = {} if self.latest is None else self.latest.to_json()
            body.pop("type", None)
            body["used"] = self._used
            temporary.write_text(json.dumps(body))
            os.replace(temporary, self.path)
        except OSError:
            log.warning("Could not write the usage file %s", self.path, exc_info=True)

    def _tell(self) -> None:
        assert self.latest is not None
        for listener in list(self._listeners):
            try:
                listener(self.latest)
            except Exception:
                log.exception("A usage listener failed")
