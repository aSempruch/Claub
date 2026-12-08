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


def test_the_bucket_is_needs_you_then_running_then_waiting_then_idle() -> None:
    pending = ("schedule", NOW + 60)
    assert _derive(run="running", unread=1, pending=pending).bucket == "needs_you"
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
