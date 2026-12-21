"""A conversation's derived fields: the attention table, the live rule and the bucket (protocol v2, section 6)."""
from __future__ import annotations

import pytest

from claude_assistant.store.derive import LIVE_S, Facts, derive

NOW = 1_800_000_000.0


def _derive(origin="chat", run="idle", closed=False, age=10.0, **facts):
    return derive(origin=origin, run=run, closed=closed, last_activity_at=NOW - age, facts=Facts(**facts), now=NOW)


# One row per line of the attention table: (origin, facts) -> (attention, reasons).
ATTENTION = [
    ("heartbeat", {"open_reminder": True}, "needs_you", ("reminder",)),
    ("chat", {"unread": 1}, "needs_you", ("reply",)),
    ("quick", {"unread": 2}, "needs_you", ("reply",)),
    ("voice", {"unread": 1}, "needs_you", ("reply",)),
    ("schedule", {"unread": 1, "user_wrote": True}, "needs_you", ("reply",)),
    ("schedule", {"failed_after_mark": True}, "needs_you", ("failed",)),
    ("schedule", {"unread": 1}, "unread", ()),
    ("heartbeat", {"unread": 3}, "unread", ()),
    ("chat", {}, "none", ()),
    ("schedule", {"user_wrote": True}, "none", ()),
    ("chat", {"open_reminder": True, "unread": 1, "failed_after_mark": True}, "needs_you", ("reminder", "reply", "failed")),
]


@pytest.mark.parametrize("origin,facts,attention,reasons", ATTENTION)
def test_derive_follows_the_attention_table(origin, facts, attention, reasons) -> None:
    d = _derive(origin=origin, **facts)
    assert (d.attention, d.reasons) == (attention, reasons)
    assert d.unread == facts.get("unread", 0)


def test_a_quiet_ones_unread_replies_count_for_nothing_but_a_reminder_or_failure_does() -> None:
    def eph(**facts):
        return derive(origin="chat", run="idle", closed=False, last_activity_at=NOW - 10, facts=Facts(**facts),
                      now=NOW, quiet=True)
    d = eph(unread=2, user_wrote=True)
    assert (d.attention, d.reasons, d.unread, d.bucket, d.quiet) == ("none", (), 2, "idle", True)
    assert (eph(unread=1, open_reminder=True).attention, eph(unread=1, open_reminder=True).reasons) == (
        "needs_you", ("reminder",))
    assert eph(failed_after_mark=True).reasons == ("failed",)


def test_the_bucket_is_needs_you_then_running_then_waiting_then_idle() -> None:
    pending = ("schedule", NOW + 60)
    assert _derive(run="running", open_reminder=True, pending=pending).bucket == "needs_you"
    assert _derive(run="running", failed_after_mark=True).bucket == "needs_you"
    assert _derive(run="running", pending=pending).bucket == "running"
    assert _derive(run="queued").bucket == "running"
    assert _derive(pending=pending).bucket == "waiting"
    assert _derive().bucket == "idle"


def test_live_is_any_reason_to_stay_and_never_closed_or_in_a_closed_topic() -> None:
    old = LIVE_S + 1
    assert _derive(age=LIVE_S - 1).live and not _derive(age=old).live
    for reason in ({"pinned": True}, {"unread": 1}, {"pending": ("snooze", NOW + 5)}, {"open_reminder": True}):
        assert _derive(age=old, **reason).live, reason
    assert _derive(age=old, run="running").live
    assert not _derive(closed=True, pinned=True, run="running").live
    assert not _derive(topic_open=False, unread=2).live
    d = _derive(age=old)
    assert d.bucket is None and d.attention == "none"


def test_a_reply_while_it_still_works_leaves_it_running() -> None:
    """Text an agent posts mid-turn or while a background task runs keeps the conversation Running, not
    Needs you (Alan, 2026-12-12); its attention stays needs_you so the turn's last reply pushes as one."""
    for run in ("running", "queued"):
        d = _derive(unread=1, run=run)
        assert (d.attention, d.reasons, d.bucket) == ("needs_you", ("reply",), "running"), run
    d = derive(origin="chat", run="idle", closed=False, last_activity_at=NOW, facts=Facts(unread=1), now=NOW,
               background=True)
    assert d.bucket == "running"
    assert _derive(unread=1, open_reminder=True, run="running").bucket == "needs_you"
    assert _derive(unread=1).bucket == "needs_you"
