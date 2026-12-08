"""Quiet hours: the nightly window in which nothing time-driven fires.

Schedules may not be set to fire inside it (``mcp_server.check_quiet_hours``),
and heartbeat beats drawn inside it move past its end. ``quiet_hours`` in
claub.yaml sets it; by default it is 2-6 AM on the container's clock (``TZ``).
Its ``timezone`` reads the window on another zone's clock while everything
else, schedules included, stays on local time.

Times passed in are naive local times, as everywhere else in Claub, or aware
ones; results come back in the same form.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class QuietHours:
    start: int = 2  # first quiet hour
    end: int = 6  # first hour after the window; below start, the window wraps past midnight
    timezone: str | None = None  # IANA zone whose clock the hours are on; None is local time

    def _clock(self, when: datetime) -> datetime:
        return when.astimezone(ZoneInfo(self.timezone) if self.timezone else None)

    def contains(self, when: datetime) -> bool:
        hour = self._clock(when).hour
        if self.start < self.end:
            return self.start <= hour < self.end
        return hour >= self.start or hour < self.end

    def displace(self, when: datetime, rng: random.Random = random) -> datetime:
        """Move a time inside the window to the window's end plus up to an hour of jitter."""
        if not self.contains(when):
            return when
        clock = self._clock(when)
        end = clock.replace(hour=self.end, minute=0, second=0, microsecond=0)
        if end <= clock:
            end += timedelta(days=1)
        moved = end + timedelta(seconds=rng.uniform(0, 3600))
        if when.tzinfo is None:
            return moved.astimezone().replace(tzinfo=None)
        return moved.astimezone(when.tzinfo)

    def describe(self, now: datetime | None = None) -> str:
        """The window as agents read it, with its local-time equivalent when zoned."""
        window = f"{self.start:02d}:00-{self.end:02d}:00"
        if not self.timezone:
            return window
        day = (now or datetime.now()).astimezone(ZoneInfo(self.timezone))
        start, end = (
            day.replace(hour=hour, minute=0, second=0, microsecond=0).astimezone()
            for hour in (self.start, self.end)
        )
        return f"{window} {self.timezone}, {start:%H:%M}-{end:%H:%M} local time"
