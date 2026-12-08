"""A schedule's ``summary`` for protocol v2: when it runs, in a few words ("Weekdays 9:30").

The fake (``protocol/v2/fake/fake_claub.py``) has a copy of ``summary``; keep the two the same.
Times are the instance's clock (cron runs on it); an expression these words do not cover is
shown as it is (``Cron 5 4 * 2 *``).
"""
from __future__ import annotations

import time

DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _days(dow: str) -> str | None:
    if dow == "*":
        return "Daily"
    if dow in ("1-5", "mon-fri", "MON-FRI"):
        return "Weekdays"
    parts = dow.split(",")
    if not all(p.isdigit() and 0 <= int(p) <= 7 for p in parts):
        return None
    days = sorted({int(p) % 7 for p in parts})
    if days == [0, 6]:
        return "Weekends"
    if len(days) == 1:
        return DAYS[days[0]] + "s"
    return ", ".join(DAYS[d][:3] for d in days)


def summary(kind: str, cron: str | None, fire_at: float | None) -> str:
    if kind == "once":
        if fire_at is None:
            return "Once"
        t = time.localtime(fire_at)
        return f"Once, {time.strftime('%a %d %b', t)} {t.tm_hour}:{t.tm_min:02d}"
    fields = (cron or "").split()
    if len(fields) != 5:
        return f"Cron {cron}"
    minute, hour, dom, month, dow = fields
    if minute.isdigit() and hour.isdigit() and month == "*":
        at = f"{int(hour)}:{int(minute):02d}"
        if dom == "*":
            days = _days(dow)
            if days is not None:
                return f"{days} {at}"
        elif dom.isdigit() and dow == "*":
            return f"Monthly on the {_ordinal(int(dom))}, {at}"
    if (hour, dom, month, dow) == ("*", "*", "*", "*"):
        if minute.isdigit():
            return f"Hourly at :{int(minute):02d}"
        if minute.startswith("*/") and minute[2:].isdigit():
            return f"Every {int(minute[2:])} minutes"
    if minute.isdigit() and hour.startswith("*/") and hour[2:].isdigit() and (dom, month, dow) == ("*", "*", "*"):
        return f"Every {int(hour[2:])} hours"
    return f"Cron {cron}"
