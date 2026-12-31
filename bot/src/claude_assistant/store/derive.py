"""What a conversation's state is, computed from stored facts (app protocol v2, section 6).

Plan step 4, decision 2: nothing derived is stored except ``live`` (what the
feed last announced), so a derived field can never disagree with the facts
it comes from. ``derive`` is pure: the facts and the time in, the fields out.
"""
from __future__ import annotations

from dataclasses import dataclass

# A conversation without anything else keeping it in the lists leaves them this long after its last activity.
LIVE_S = 86400.0
# Origins Alan starts himself: an unread reply there needs him even if he never wrote in it.
CHAT_ORIGINS = ("chat", "quick", "voice")


@dataclass(frozen=True)
class Facts:
    """What the store knows about one conversation that its derived fields depend on."""

    unread: int = 0  # shown agent messages after the read mark
    user_wrote: bool = False
    open_reminder: bool = False  # an open (not snoozed) reminder is attached
    failed_after_mark: bool = False  # the last outcome is a failure notice, after the read mark
    pending: tuple[str, float] | None = None  # ("snooze" | "schedule", at), the earliest
    topic_open: bool = True
    pinned: bool = False
    compaction: str | None = None
    turn_id: int | None = None  # the running turn, else the oldest queued one
    turn_started_at: float | None = None  # when that turn started running (or was queued)
    last_message_id: int | None = None  # the newest shown message


@dataclass(frozen=True)
class Derived:
    attention: str  # none | unread | needs_you
    reasons: tuple[str, ...]  # any of reply, reminder, failed
    pending: tuple[str, float] | None
    unread: int
    live: bool
    bucket: str | None  # needs_you | running | waiting | idle; None when not live
    quiet: bool = False  # its replies count for nothing; the apps leave it out of Recent (protocol 2.43)


def derive(*, origin: str, run: str, closed: bool, last_activity_at: float, facts: Facts, now: float,
           background: bool = False, quiet: bool = False) -> Derived:
    """The attention table, the live rule and the bucket order of the spec's section 6.

    A conversation whose process runs a *background* task is running too: it is live and in the Running bucket.
    A *quiet* one's unread replies count for nothing (its topic's ``quiet`` setting, or a subagent's; Alan,
    2026-12-15: quick commands to the Home Assistant topic should not badge the tabs or push; 2026-12-20: nor an
    embed's conversations, whose own app notifies): no ``reply`` reason, no ``unread`` attention. A reminder or a
    failure still needs him.
    """
    reasons: list[str] = []
    if facts.open_reminder:
        reasons.append("reminder")
    counted = facts.unread and not quiet
    if counted and (origin in CHAT_ORIGINS or facts.user_wrote):
        reasons.append("reply")
    if facts.failed_after_mark:
        reasons.append("failed")
    attention = "needs_you" if reasons else "unread" if counted else "none"
    running = run != "idle" or background
    live = (not closed and facts.topic_open and (
        facts.pinned or running or attention != "none" or facts.pending is not None
        or now - last_activity_at < LIVE_S))
    bucket = None
    if live:
        # A reply posted while it still works (narration mid-turn, a background task's progress) keeps it Running:
        # Alan sees it working, not a dot, until the work is over (Alan, 2026-12-12). A reminder or a failure
        # needs him even then. ``attention`` stays needs_you, so the turn's last reply still pushes as one.
        needs_you = attention == "needs_you" and (not running or reasons != ["reply"])
        bucket = ("needs_you" if needs_you else "running" if running
                  else "waiting" if facts.pending is not None else "idle")
    return Derived(attention, tuple(reasons), facts.pending, facts.unread, live, bucket, quiet)
