"""A turn the subscription's usage limit stopped, and when that limit resets.

When the plan's limit is used up, Claude Code ends the turn with an API-error
assistant message instead of the model's reply. Three signs show it, and any
one is enough (``LimitWatch``):

- that assistant event's ``error`` is ``rate_limit`` (stream-json's
  ``SDKAssistantMessage.error``);
- a ``rate_limit_event`` whose status is ``rejected`` (its ``resetsAt`` is the
  reset), with no successful model reply after it (overage can let the turn
  go on after a rejection);
- the turn's last text is the CLI's notice, ``You've hit your session limit ·
  resets 6pm (America/New_York)`` (seen 2026-11-28, CLI 2.1.332), whose time
  is the reset when no event gave one (``notice_reset``).

The runtime has a stopped turn picked up after the reset
(``AgentRuntime.on_limited``): ``ClaubCore.continue_after_limit`` sets a
one-shot schedule that resumes the conversation (``Schedule.resumes``), due a
minute after the reset plus the scheduler's lognormal jitter. It is a schedule
like any other, so the user sees it and can cancel it.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# A resume one-shot's prompt (the user sees it in the schedules list).
RESUME_PROMPT = (
    "Continue after the usage limit: your last turn in this conversation stopped at the subscription's limit "
    "before it finished, and the limit has reset. Carry on from where the conversation stops. If nothing is "
    "left to do, say so in one line."
)
# When the turn is tried again if the limit named no reset.
LIMIT_RETRY_S = 30 * 60

# "You've hit your session limit · resets 6pm (America/New_York)"; also weekly ("resets Dec 2, 5pm (…)"),
# plus Antigravity/Gemini quota exhaustion notices.
_NOTICE = re.compile(
    r"^(?:You[’']ve hit your [^\n]*?limit\b|(?:quota|rate limit) exceeded\b|RESOURCE_EXHAUSTED\b)(?P<rest>[^\n]*)",
    re.IGNORECASE,
)
_RESETS = re.compile(
    r"resets\s+(?:(?P<month>[A-Z][a-z]{2,8})\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?\s*(?:\((?P<tz>[^)]+)\))?",
    re.IGNORECASE,
)


def is_notice(text: str) -> bool:
    """Whether *text* (a turn's last text) is the CLI's usage-limit notice."""
    return bool(_NOTICE.match(text.strip()))


def notice_reset(text: str, now: float) -> float | None:
    """When the notice in *text* says the limit resets (Unix seconds, after *now*), or None."""
    notice = _NOTICE.match(text.strip())
    found = _RESETS.search(notice.group("rest")) if notice else None
    if found is None:
        return None
    try:
        zone = ZoneInfo(found.group("tz").strip()) if found.group("tz") else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    current = datetime.fromtimestamp(now, zone) if zone else datetime.fromtimestamp(now).astimezone()
    hour, minute = int(found.group("hour")), int(found.group("minute") or 0)
    ampm = (found.group("ampm") or "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    try:
        if found.group("month"):
            month = datetime.strptime(found.group("month")[:3], "%b").month
            at = current.replace(month=month, day=int(found.group("day")), hour=hour, minute=minute,
                                 second=0, microsecond=0)
            if at.timestamp() <= now:
                at = at.replace(year=at.year + 1)
        else:
            at = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at.timestamp() <= now:
                at += timedelta(days=1)
    except ValueError:
        return None
    return at.timestamp()


def rejected_reset(event: dict) -> float | None | bool:
    """For a ``rate_limit_event``: False unless its status is ``rejected``; then its reset, or None if it names none."""
    if event.get("type") != "rate_limit_event":
        return False
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return False
    resets = info.get("resetsAt")
    if isinstance(resets, int | float) and not isinstance(resets, bool):
        return float(resets)
    windows = info.get("unifiedWindows")
    full = [w.get("resetsAt") for w in (windows.values() if isinstance(windows, dict) else ())
            if isinstance(w, dict) and isinstance(w.get("utilization"), int | float) and w["utilization"] >= 1
            and isinstance(w.get("resetsAt"), int | float)]
    return float(max(full)) if full else None


class LimitWatch:
    """Follows one turn's events (``feed``) and says at its end whether the limit stopped it (``stopped``)."""

    def __init__(self) -> None:
        self.rejected = False
        self.reset: float | None = None
        self.errored = False

    def feed(self, event: dict) -> None:
        resets = rejected_reset(event)
        if resets is not False:
            self.rejected = True
            if resets is not None:
                self.reset = resets
            return
        if event.get("type") != "assistant" or event.get("parent_tool_use_id"):
            return
        if event.get("error") == "rate_limit":
            self.errored = True
        elif not (event.get("error") or event.get("isApiErrorMessage")
                  or (event.get("message") or {}).get("model") == "<synthetic>"):
            # The model answered after a rejection (overage): the turn went on.
            self.rejected = self.errored = False

    def stopped(self, last_text: str, now: float) -> tuple[bool, float | None]:
        """Whether the turn that ended with *last_text* was stopped by the limit, and when it resets (None: unknown)."""
        if not (self.errored or self.rejected or is_notice(last_text)):
            return False, None
        return True, self.reset if self.reset is not None else notice_reset(last_text, now)
