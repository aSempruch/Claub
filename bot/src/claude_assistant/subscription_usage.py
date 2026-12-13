"""How much of the subscription limits is used: five-hour and weekly windows across providers.

Claude Code reports its windows with every model response as a stream-json ``rate_limit_event``
whose ``rate_limit_info.unifiedWindows`` holds ``five_hour`` and ``seven_day`` ``utilization``
(a fraction) and ``resetsAt`` (Unix seconds).

Antigravity CLI (``agy``) reports its quota via ``agy usage --json``, whose ``command.data.groups``
holds ``5h`` and ``weekly`` buckets with ``remaining_fraction`` and ISO-8601 ``reset_time``.

Codex (``codex-acp``) answers ACP ``quota/status`` (and pushes ``quota/status_update``) with
``pools`` of ``meters``: ``usedPercent``, an ISO-8601 duration ``window`` (``PT5H``, ``P7D``) and
ISO-8601 ``resetsAt``; the ``codex`` pool is the plan's own allowance.

``UsageTracker`` keeps the newest per-provider reports in ``data/usage.json`` (surviving restarts)
and notifies listeners (the app's ``/events`` sockets, a ``usage`` frame) when anything changes.
Top-level ``five_hour`` / ``seven_day`` / ``observed_at`` stay backward-compatible for older clients,
while ``providers`` (protocol 2.20) carries each provider separately.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

WINDOWS = ("five_hour", "seven_day")
PROVIDER_LABELS = {"claude": "Claude", "gemini": "Gemini", "codex": "Codex"}

# ISO-8601 durations of Codex's meters, as Claub's window names.
_CODEX_WINDOWS = {"PT5H": "five_hour", "P7D": "seven_day", "P1W": "seven_day", "PT168H": "seven_day"}


@dataclass(frozen=True)
class Window:
    utilization: float  # a fraction, 0.0 to 1.0 (more past the limit)
    resets_at: float  # Unix seconds


@dataclass(frozen=True)
class ProviderUsage:
    label: str
    windows: dict[str, Window]
    observed_at: float

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"label": self.label, "observed_at": self.observed_at}
        for name in WINDOWS:
            window = self.windows.get(name)
            body[name] = None if window is None else {
                "utilization": window.utilization, "resets_at": window.resets_at,
            }
        return body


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


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def from_event(event: dict, now: float) -> SubscriptionUsage | None:
    """The usage a Claude ``rate_limit_event`` reports; None for any other event or one without windows."""
    if event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info")
    unified = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(unified, dict):
        return None
    windows: dict[str, Window] = {}
    for name in WINDOWS:
        raw = unified.get(name)
        if not isinstance(raw, dict):
            continue
        utilization, resets_at = _number(raw.get("utilization")), _number(raw.get("resetsAt"))
        if utilization is not None and resets_at is not None:
            windows[name] = Window(utilization, resets_at)
    return SubscriptionUsage(windows, now) if windows else None


def from_agy_usage(payload: dict, now: float) -> ProviderUsage | None:
    """Parse ``agy usage --json`` into a ``ProviderUsage`` for Gemini models; None when absent."""
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    gemini_group = next(
        (g for g in groups if isinstance(g, dict) and "gemini" in str(g.get("name", "")).lower()),
        None,
    )
    if gemini_group is None:
        return None
    windows: dict[str, Window] = {}
    for bucket in gemini_group.get("buckets") or ():
        if not isinstance(bucket, dict):
            continue
        win = str(bucket.get("window") or "").lower()
        target = "five_hour" if win == "5h" else "seven_day" if win == "weekly" else None
        if target is None:
            continue
        rem = _number(bucket.get("remaining_fraction"))
        resets = _iso_timestamp(bucket.get("reset_time"))
        if rem is None:
            continue
        utilization = max(0.0, min(1.0, round(1.0 - rem, 6)))
        # ``agy usage --json`` omits reset_time when a bucket is 100% unused; synthesize a far-future
        # reset only when reset_time is present, otherwise skip empty-without-reset buckets unless used.
        if resets is None:
            if utilization <= 0.0:
                continue
            resets = now + (5 * 3600 if target == "five_hour" else 7 * 86400)
        windows[target] = Window(utilization, resets)
    return ProviderUsage(PROVIDER_LABELS["gemini"], windows, now) if windows else None


def agy_quota_reset(payload: dict) -> float | None:
    """When ``agy usage --json`` shows a depleted Gemini bucket, return its reset timestamp."""
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    resets: list[float] = []
    for group in groups:
        if not isinstance(group, dict) or "gemini" not in str(group.get("name", "")).lower():
            continue
        for bucket in group.get("buckets") or ():
            if not isinstance(bucket, dict):
                continue
            rem = _number(bucket.get("remaining_fraction"))
            ts = _iso_timestamp(bucket.get("reset_time"))
            if rem is not None and rem <= 0.001 and ts is not None:
                resets.append(ts)
    return max(resets) if resets else None


def from_codex_quota(snapshot: dict, now: float) -> ProviderUsage | None:
    """Parse a ``codex-acp`` ``quota/status`` snapshot into a ``ProviderUsage``; None without the plan's pool."""
    pools = snapshot.get("pools")
    if not isinstance(pools, list):
        return None
    pool = next((p for p in pools if isinstance(p, dict) and p.get("poolId") == "codex"), None)
    if pool is None:
        return None
    windows: dict[str, Window] = {}
    for meter in pool.get("meters") or ():
        if not isinstance(meter, dict):
            continue
        target = _CODEX_WINDOWS.get(str(meter.get("window") or "").upper())
        used = _number(meter.get("usedPercent"))
        if target is None or used is None:
            continue
        resets = _iso_timestamp(meter.get("resetsAt"))
        if resets is None:
            resets = now + (5 * 3600 if target == "five_hour" else 7 * 86400)
        windows[target] = Window(max(0.0, round(used / 100.0, 6)), resets)
    return ProviderUsage(PROVIDER_LABELS["codex"], windows, now) if windows else None


def codex_quota_reset(snapshot: dict) -> float | None:
    """When a ``quota/status`` snapshot shows used-up meters, the latest of their resets (each must reset)."""
    resets: list[float] = []
    for pool in snapshot.get("pools") or ():
        if not isinstance(pool, dict):
            continue
        for meter in pool.get("meters") or ():
            if not isinstance(meter, dict):
                continue
            used = _number(meter.get("usedPercent"))
            ts = _iso_timestamp(meter.get("resetsAt"))
            if used is not None and used >= 100 and ts is not None:
                resets.append(ts)
    return max(resets) if resets else None


def _windows_from_dict(data: dict) -> dict[str, Window]:
    return {
        name: Window(float(data[name]["utilization"]), float(data[name]["resets_at"]))
        for name in WINDOWS if isinstance(data.get(name), dict)
    }


def _load(path: Path) -> tuple[SubscriptionUsage | None, dict[str, ProviderUsage]]:
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return None, {}
        providers: dict[str, ProviderUsage] = {}
        raw_providers = data.get("providers")
        if isinstance(raw_providers, dict):
            for key, item in raw_providers.items():
                if isinstance(key, str) and isinstance(item, dict):
                    wins = _windows_from_dict(item)
                    if wins:
                        providers[key] = ProviderUsage(
                            str(item.get("label") or PROVIDER_LABELS.get(key, key.title())),
                            wins,
                            float(item["observed_at"]),
                        )
        windows = _windows_from_dict(data)
        if not windows and not providers:
            return None, {}
        if windows and "claude" not in providers and not raw_providers:
            providers["claude"] = ProviderUsage(PROVIDER_LABELS["claude"], windows, float(data["observed_at"]))
        usage = SubscriptionUsage(
            windows,
            float(data["observed_at"]),
            providers=providers if len(providers) > 1 or (providers and "claude" not in providers) else {},
        )
        return usage, providers
    except FileNotFoundError:
        return None, {}
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("Ignoring the unreadable usage file %s", path, exc_info=True)
        return None, {}


class UsageTracker:
    """The newest subscription usage across providers, kept in *path*; listeners hear each change."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self.latest, self._providers = _load(path)
        self._listeners: list[Callable[[SubscriptionUsage], None]] = []

    def listen(self, listener: Callable[[SubscriptionUsage], None]) -> None:
        self._listeners.append(listener)

    def _compose(self) -> SubscriptionUsage | None:
        if not self._providers:
            return None
        primary = self._providers.get("claude") or max(self._providers.values(), key=lambda p: p.observed_at)
        multi_or_non_claude = len(self._providers) > 1 or "claude" not in self._providers
        return SubscriptionUsage(
            windows=dict(primary.windows),
            observed_at=max(p.observed_at for p in self._providers.values()),
            providers=dict(self._providers) if multi_or_non_claude else {},
        )

    def observe(self, event: dict) -> None:
        """Observe a Claude ``rate_limit_event``, an ``agy_usage`` probe result or a ``codex_quota`` snapshot."""
        now = self._clock()
        event_type = event.get("type")
        if event_type == "agy_usage":
            payload = event.get("payload")
            if not isinstance(payload, dict):
                return
            prov = from_agy_usage(payload, now)
            if prov is None:
                return
            key = "gemini"
        elif event_type == "codex_quota":
            payload = event.get("payload")
            if not isinstance(payload, dict):
                return
            prov = from_codex_quota(payload, now)
            if prov is None:
                return
            key = "codex"
        else:
            parsed = from_event(event, now)
            if parsed is None:
                return
            prov = ProviderUsage(PROVIDER_LABELS["claude"], parsed.windows, parsed.observed_at)
            key = "claude"

        previous_prov = self._providers.get(key)
        self._providers[key] = prov
        usage = self._compose()
        assert usage is not None
        changed = previous_prov is None or previous_prov.windows != prov.windows
        self.latest = usage
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            body = usage.to_json()
            del body["type"]
            temporary.write_text(json.dumps(body))
            os.replace(temporary, self.path)
        except OSError:
            log.warning("Could not write the usage file %s", self.path, exc_info=True)
        if not changed:
            return
        for listener in list(self._listeners):
            try:
                listener(usage)
            except Exception:
                log.exception("A usage listener failed")
