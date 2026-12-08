"""Cron expressions, with the semantics schedules have always had (croniter).

Schedules are written in standard 5-field cron, day of week 0 or 7 being
Sunday. When both day of month and day of week are restricted, *both* must
match (``0 9 1 * 1``: Mondays that are the 1st), as APScheduler's
``CronTrigger.from_crontab`` did before 2026-11-14; croniter's own default is
cron's OR, so every iterator is built here with ``day_or=False``. The
due-loop, the density projection, the quiet-hours check and the migration all
go through this module, so they agree on when a schedule fires.

Times are computed on an explicit zone (``zone()``: ``TZ``, as compose sets
it), never on naive local time, so a DST change cannot repeat or skip an
occurrence. Naive datetimes passed in are read as wall time in that zone and
come back naive; aware ones come back aware.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

# How many occurrences an iterator may pass over in a DST fold before giving up.
_MAX_STALLS = 200  # a minutely cron skips 60 in a repeated hour


def zone(name: str | None = None) -> ZoneInfo | timezone:
    """The zone schedules run on: *name*, else ``TZ``, else the system's, else UTC."""
    name = name or os.environ.get("TZ", "").strip() or None
    if name:
        return ZoneInfo(name.removeprefix(":"))
    localtime = Path("/etc/localtime")
    try:
        return ZoneInfo(str(localtime.resolve()).split("zoneinfo/", 1)[1])
    except (IndexError, OSError, ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _iter(cron: str, start: datetime) -> croniter:
    return croniter(cron, start, day_or=False)


def validate_cron(cron: str) -> None:
    """Raise ``ValueError`` for anything but a valid 5-field cron expression that ever fires."""
    if not isinstance(cron, str) or len(cron.split()) != 5:
        raise ValueError(f"expected 5-field cron expression, got {cron!r}")
    try:
        _iter(cron, datetime.now(timezone.utc)).get_next(datetime)
    except Exception as exc:  # croniter raises assorted types on bad input, and on a date that never comes
        raise ValueError(f"{cron!r} is not a cron expression that fires: {exc}") from exc


def _aware(when: datetime, tz) -> datetime:
    return when.replace(tzinfo=tz) if when.tzinfo is None else when.astimezone(tz)


def _repeated_wall_time(when: datetime, tz) -> bool:
    """Whether *when* is the later of two instants with the same wall time (after a fall-back)."""
    first = when.replace(tzinfo=None).replace(tzinfo=tz, fold=0)
    return first.utcoffset() != when.utcoffset() and first.timestamp() < when.timestamp()


def fires(cron: str, after: datetime, tz=None) -> Iterator[datetime]:
    """Every time *cron* fires strictly after *after*, in order (each strictly later than the last)."""
    tz = tz or zone()
    naive = after.tzinfo is None
    start = _aware(after, tz)
    it = _iter(cron, start)
    last = start.timestamp()
    stalls = 0
    while True:
        nxt = it.get_next(datetime)
        # The second pass through a wall time the clocks went back over is not
        # a new occurrence (cron fires on wall time, once): nor is croniter
        # stepping back across the fold.
        if nxt.timestamp() <= last or _repeated_wall_time(nxt, tz):
            stalls += 1
            if stalls > _MAX_STALLS:
                raise ValueError(f"{cron!r} does not advance past {nxt.isoformat()}")
            continue
        stalls = 0
        last = nxt.timestamp()
        yield nxt.replace(tzinfo=None) if naive else nxt


def next_fire(cron: str, after: datetime, tz=None) -> datetime:
    """The first time *cron* fires strictly after *after*."""
    return next(fires(cron, after, tz))


def next_fire_ts(cron: str, after_ts: float, tz=None) -> float:
    """``next_fire`` in Unix seconds."""
    tz = tz or zone()
    return next(fires(cron, datetime.fromtimestamp(after_ts, tz), tz)).timestamp()


def prev_fire_ts(cron: str, before_ts: float, tz=None) -> float:
    """The last time *cron* fired at or before *before_ts*, in Unix seconds."""
    tz = tz or zone()
    return _iter(cron, datetime.fromtimestamp(before_ts, tz)).get_prev(datetime).timestamp()
