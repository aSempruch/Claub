"""How much of the Claude subscription's limits is used: the five-hour window and the week.

The CLI reports it with every model response, as a stream-json event (observed with CLI 2.1.332 on a
``claude setup-token`` credential)::

    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour", ...,
     "unifiedWindows": {"five_hour": {"utilization": 0.16, "resetsAt": 1795870200},
                        "seven_day": {"utilization": 0.58, "resetsAt": 1796025600}}}}

``utilization`` is a fraction (0.16 is 16 %), ``resetsAt`` Unix seconds. No call is made for it: the
numbers are those of the instance's last turn, so use elsewhere on the same subscription (another machine)
shows up only with the next one. A window whose reset has passed was emptied then, and is shown so.

``UsageTracker`` keeps the newest report in ``data/usage.json`` (it survives a restart) and tells its
listeners (the app's ``/events`` sockets, a ``usage`` frame) when it changes. Every process reports,
remote topics' too: their machine (the playground) runs on the same subscription.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

WINDOWS = ("five_hour", "seven_day")


@dataclass(frozen=True)
class Window:
    utilization: float  # a fraction, 0.0 to 1.0 (more past the limit)
    resets_at: float  # Unix seconds


@dataclass(frozen=True)
class SubscriptionUsage:
    windows: dict[str, Window]  # by name in ``WINDOWS``; a window the CLI did not report is absent
    observed_at: float

    def to_json(self) -> dict:
        """The protocol's ``UsageFrame`` (2.10)."""
        frame: dict = {"type": "usage", "observed_at": self.observed_at}
        for name in WINDOWS:
            window = self.windows.get(name)
            frame[name] = None if window is None else {"utilization": window.utilization,
                                                       "resets_at": window.resets_at}
        return frame


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def from_event(event: dict, now: float) -> SubscriptionUsage | None:
    """The usage a ``rate_limit_event`` reports; None for any other event or one without windows."""
    if event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info")
    unified = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(unified, dict):
        return None
    windows = {}
    for name in WINDOWS:
        raw = unified.get(name)
        if not isinstance(raw, dict):
            continue
        utilization, resets_at = _number(raw.get("utilization")), _number(raw.get("resetsAt"))
        if utilization is not None and resets_at is not None:
            windows[name] = Window(utilization, resets_at)
    return SubscriptionUsage(windows, now) if windows else None


def _load(path: Path) -> SubscriptionUsage | None:
    try:
        data = json.loads(path.read_text())
        windows = {name: Window(float(data[name]["utilization"]), float(data[name]["resets_at"]))
                   for name in WINDOWS if isinstance(data.get(name), dict)}
        return SubscriptionUsage(windows, float(data["observed_at"])) if windows else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("Ignoring the unreadable usage file %s", path, exc_info=True)
        return None


class UsageTracker:
    """The newest subscription usage, kept in *path*; listeners hear each change."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self.latest: SubscriptionUsage | None = _load(path)
        self._listeners: list[Callable[[SubscriptionUsage], None]] = []

    def listen(self, listener: Callable[[SubscriptionUsage], None]) -> None:
        self._listeners.append(listener)

    def observe(self, event: dict) -> None:
        """An agent process's stream-json event: a ``rate_limit_event`` replaces the usage held."""
        usage = from_event(event, self._clock())
        if usage is None:
            return
        changed = self.latest is None or usage.windows != self.latest.windows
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
