import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from claude_assistant.reach import (
    Escalation,
    Outcome,
    QuietHours,
    ReachStore,
    Reminder,
    Settings,
    Step,
    due,
    lowered,
    schedule_next,
)

REMINDER_KEYS = {
    "id", "agent", "conversation_id", "text", "reminder", "step", "top_step", "state",
    "snoozed_until", "next_escalation_at", "created_at", "updated_at", "outcomes",
}
SETTINGS_KEYS = {"quiet_hours", "escalation", "default_ceiling", "pinned_models", "model_efforts", "tab_order"}
NY = ZoneInfo("America/New_York")
T0 = datetime(2026, 11, 9, 12, 0, tzinfo=NY).timestamp()  # a Monday noon, outside any quiet hours


def at_ny(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 11, day, hour, minute, tzinfo=NY).timestamp()


def reminder(step: Step = Step.BUBBLE, top: Step = Step.NAG, *, agent: str = "main", **kw) -> Reminder:
    fields = dict(
        id="r_51c0e2", agent=agent, conversation_id="app-77aa01b2c3d4", text="Unload the dishwasher?",
        reminder=True, step=step, top_step=top, state="open", snoozed_until=None,
        next_escalation_at=None, created_at=T0, updated_at=T0, outcomes=[],
    )
    fields.update(kw)
    return Reminder(**fields)


def test_steps_order_and_parse() -> None:
    assert Step.QUIET < Step.BUBBLE < Step.NAG < Step.CALL
    assert [Step.parse(s) for s in ("quiet", "bubble", "nag", "call")] == list(Step)
    assert Step.CALL.label == "call" and Step.parse("NAG") is Step.NAG
    with pytest.raises(ValueError):
        Step.parse("shout")


def test_default_ceiling_is_nag() -> None:
    assert Settings().default_ceiling is Step.NAG
    assert Settings().escalation == Escalation(
        bubble_to_nag_s=3600, nag_to_call_s=3600, nag_repeat_s=1800, snooze_s=1800, ring_s=45,
    )


def test_escalates_bubble_to_nag_after_delay() -> None:
    s = Settings()
    r = reminder(Step.BUBBLE, Step.NAG)
    schedule_next(r, s, T0)
    assert r.next_escalation_at == T0 + 3600
    assert due(r, s, T0 + 3599) is None
    assert due(r, s, T0 + 3600) is Step.NAG
    # A one-off message at a step never climbs.
    one_off = reminder(Step.BUBBLE, Step.NAG, reminder=False, next_escalation_at=T0)
    assert due(one_off, s, T0 + 7200) is None


def test_top_step_caps_escalation() -> None:
    s = Settings(default_ceiling=Step.CALL)
    r = reminder(Step.BUBBLE, Step.BUBBLE)
    schedule_next(r, s, T0)
    assert r.next_escalation_at is None
    assert due(r, s, T0 + 86400) is None
    # Top NAG under a CALL ceiling stops at NAG and repeats rather than calling.
    r = reminder(Step.NAG, Step.NAG, next_escalation_at=T0)
    assert due(r, s, T0) is Step.NAG


def test_ceiling_caps_escalation() -> None:
    s = Settings()
    r = reminder(Step.BUBBLE, Step.CALL, agent="bookworm", next_escalation_at=T0, ceiling=Step.BUBBLE)
    assert due(r, s, T0) is None
    # The default ceiling (nag) stops a top-CALL reminder at nag: it repeats, it never rings.
    r = reminder(Step.NAG, Step.CALL, agent="researcher")
    schedule_next(r, Settings(), T0)
    assert r.next_escalation_at == T0 + 1800
    assert due(r, Settings(), T0 + 1800) is Step.NAG


def test_quiet_hours_cap_escalation_and_resume() -> None:
    s = Settings(
        default_ceiling=Step.CALL,
        quiet_hours=QuietHours(start="23:00", end="07:00", ceiling=Step.BUBBLE, timezone="America/New_York"),
    )
    assert lowered(Step.CALL, s, datetime.fromtimestamp(at_ny(9, 23, 30), NY)) is Step.BUBBLE
    assert lowered(Step.CALL, s, datetime.fromtimestamp(at_ny(10, 6, 59), NY)) is Step.BUBBLE
    assert lowered(Step.CALL, s, datetime.fromtimestamp(at_ny(10, 7, 0), NY)) is Step.CALL

    # Sitting at nag, top call, its call due at 23:30: inside quiet hours nothing louder than bubble.
    r = reminder(Step.NAG, Step.CALL, next_escalation_at=at_ny(9, 23, 30))
    for night in (at_ny(9, 23, 30), at_ny(10, 2, 0), at_ny(10, 6, 59)):
        assert due(r, s, night) is None
    # After 07:00 it resumes and rings.
    assert due(r, s, at_ny(10, 7, 0)) is Step.CALL

    # Scheduled during quiet hours, it keeps checking at the repeat interval, not the call delay.
    schedule_next(r, s, at_ny(9, 23, 30))
    assert r.next_escalation_at == at_ny(10, 0, 0)

    # An unanswered call's retry, or a declined call's snooze ending, does not ring at night either.
    called = reminder(Step.CALL, Step.CALL, call_attempts=1, next_escalation_at=at_ny(9, 23, 0))
    assert due(called, s, at_ny(9, 23, 30)) is None
    assert due(called, s, at_ny(10, 7, 0)) is Step.CALL
    snoozed = reminder(Step.CALL, Step.CALL, state="snoozed", snoozed_until=at_ny(9, 23, 15), call_attempts=1)
    assert due(snoozed, s, at_ny(9, 23, 30)) is Step.BUBBLE
    assert due(snoozed, s, at_ny(10, 7, 0)) is Step.CALL


def test_nag_repeats() -> None:
    s = Settings()
    r = reminder(Step.NAG, Step.NAG)
    schedule_next(r, s, T0)
    assert r.next_escalation_at == T0 + 1800
    assert due(r, s, T0 + 1799) is None
    assert due(r, s, T0 + 1800) is Step.NAG
    # Able to climb, nag waits nag_to_call_s and then calls.
    s = Settings(default_ceiling=Step.CALL)
    r = reminder(Step.NAG, Step.CALL)
    schedule_next(r, s, T0)
    assert r.next_escalation_at == T0 + 3600
    assert due(r, s, T0 + 3600) is Step.CALL


def test_snooze_redelivers_same_step() -> None:
    s = Settings()
    r = reminder(Step.NAG, Step.NAG, state="snoozed", snoozed_until=T0 + 1800, next_escalation_at=T0)
    assert due(r, s, T0 + 1799) is None
    assert due(r, s, T0 + 1800) is Step.NAG
    schedule_next(r, s, T0)
    assert r.next_escalation_at is None  # a snoozed reminder waits on snoozed_until
    for state in ("done", "skipped", "replied"):
        assert due(replace(r, state=state), s, T0 + 86400) is None


def test_unanswered_call_retried_once() -> None:
    s = Settings(default_ceiling=Step.CALL)
    r = reminder(Step.CALL, Step.CALL, call_attempts=1)
    schedule_next(r, s, T0)
    assert r.next_escalation_at == T0 + 1800
    assert due(r, s, T0 + 1799) is None
    assert due(r, s, T0 + 1800) is Step.CALL
    r.call_attempts = 2
    schedule_next(r, s, T0 + 1800)
    assert r.next_escalation_at is None
    assert due(replace(r, next_escalation_at=T0 + 1800), s, T0 + 86400) is None
    assert r.state == "open" and r.step is Step.CALL

    # Its calls used up, a snooze ending (a declined call is a snooze) re-delivers as a nag, never a call.
    spent = reminder(Step.CALL, Step.CALL, state="snoozed", snoozed_until=T0, call_attempts=2)
    assert due(spent, s, T0) is Step.NAG
    assert due(spent, Settings(), T0) is Step.NAG


def test_declined_calls_never_ring_more_than_twice() -> None:
    """Ring, decline, wait out the snooze, again: two rings in total, however long it runs."""
    s = Settings(default_ceiling=Step.CALL)
    r = reminder(Step.CALL, Step.CALL, next_escalation_at=T0)
    rings, deliveries, t = 0, 0, T0
    while t < T0 + 2 * 86400:
        step = due(r, s, t)
        if step is Step.CALL:
            rings += 1
            r.call_attempts += 1
            r.state, r.snoozed_until = "snoozed", t + s.escalation.snooze_s  # declined
            schedule_next(r, s, t)
        elif step is not None:
            deliveries += 1
            r.state, r.snoozed_until = "open", None
            schedule_next(r, s, t)
        t += 60
    assert rings == 2
    # The last snooze ended in one nag; then it stays open at call, with nothing more scheduled.
    assert deliveries == 1
    assert r.state == "open" and r.step is Step.CALL and r.next_escalation_at is None


def test_settings_patch_merges_escalation() -> None:
    s = Settings(quiet_hours=QuietHours(start="23:00", end="07:00", ceiling=Step.BUBBLE, timezone="America/New_York"))
    m = s.merged({"escalation": {"nag_repeat_s": 600}, "default_ceiling": "call", "unknown": 1,
                  "favorites": ["main"], "ceilings": {"main": "call"}})  # v1's keys are unknown now
    assert m.escalation == replace(Escalation(), nag_repeat_s=600) and m.default_ceiling is Step.CALL
    assert m.quiet_hours == s.quiet_hours
    assert s.escalation == Escalation() and s.default_ceiling is Step.NAG  # the original is untouched
    assert s.merged({"quiet_hours": None}).quiet_hours is None

    j = m.to_json()
    assert set(j) == SETTINGS_KEYS
    assert j["quiet_hours"] == {"start": "23:00", "end": "07:00", "ceiling": "bubble", "timezone": "America/New_York"}
    assert j["escalation"] == {
        "bubble_to_nag_s": 3600, "nag_to_call_s": 3600, "nag_repeat_s": 600, "snooze_s": 1800, "ring_s": 45,
    }
    assert Settings.from_json(j) == m
    assert s.merged({"escalation": {"ring_s": 30.0}}).escalation.ring_s == 30
    assert type(s.merged({"escalation": {"ring_s": 30.0}}).escalation.ring_s) is int
    assert s.merged({"escalation": {"ring_s": None}}).escalation.ring_s == 45
    for bad in ({"escalation": None}, {"escalation": {"ring_s": 30.5}}, {"escalation": {"ring_s": 0}},
                {"default_ceiling": "shout"}, {"pinned_models": [1]}, {"model_efforts": ["high"]},
                {"model_efforts": {"opus": "turbo"}}):
        with pytest.raises(ValueError):
            s.merged(bad)
    with pytest.raises(ValueError):
        s.merged({"quiet_hours": {"start": "25:00", "end": "07:00", "ceiling": "bubble", "timezone": None}})


def _reach(path: Path) -> ReachStore:
    """Reach state on the store at *path*, with main's and bookworm's topics and the conversations used here.

    Reminder conversation ids are opaque to the reach store; these tests name
    them as the app would.
    """
    from claude_assistant.store import Store
    from tests.fakes import make_topics

    db = Store.open(path)
    make_topics(db, path.parent, ("main", "bookworm"))
    for conversation in ("app-77aa01b2c3d4", "app-0123456789ab"):
        db.db.execute(
            "INSERT OR IGNORE INTO conversations(id, topic_id, origin, created_at, updated_at)"
            " VALUES (?, ?, 'reminder', 0, 0)", (conversation, db.topics.id_of("main")),
        )
    return ReachStore(db)


@pytest.fixture
def store(tmp_path: Path) -> ReachStore:
    s = _reach(tmp_path / "data" / "claub.sqlite3")
    yield s
    s.store.close()


def test_store_round_trip(store, tmp_path) -> None:
    r = store.create("main", "app-77aa01b2c3d4", "Unload it?", Step.BUBBLE, Step.NAG, reminder=True)
    assert r.id.startswith("r_") and len(r.id) == 8
    assert r.state == "open" and r.call_attempts == 0 and r.last_delivered_step is None
    assert r.next_escalation_at == pytest.approx(r.created_at + 3600)
    assert store.get(r.id) == r

    j = r.to_json()
    assert set(j) == REMINDER_KEYS
    assert j["step"] == "bubble" and j["top_step"] == "nag" and j["outcomes"] == []

    r.step = Step.NAG
    r.last_delivered_step = Step.NAG
    r.call_attempts = 1
    r.outcomes.append(Outcome(at=r.created_at + 3600, event="escalated", step=Step.NAG))
    store.update(r)
    got = store.get(r.id)
    assert got.step is Step.NAG and got.last_delivered_step is Step.NAG and got.call_attempts == 1
    assert got.to_json()["outcomes"] == [{"at": r.created_at + 3600, "event": "escalated", "step": "nag"}]
    assert got.updated_at >= r.created_at

    other = store.create("bookworm", "app-0123456789ab", "Note", Step.QUIET, Step.QUIET, reminder=False)
    done = store.create("main", "app-77aa01b2c3d4", "Done one", Step.NAG, Step.NAG, reminder=True)
    done.state = "done"
    store.update(done)
    assert {x.id for x in store.open()} == {r.id, other.id}
    assert {x.id for x in store.recent()} == {r.id, other.id, done.id}
    # A reminder belongs to its conversation's topic, whoever sent it.
    assert {x.id for x in store.for_agent("main")} == {r.id, done.id, other.id}
    assert store.get("r_nope") is None
    with pytest.raises(KeyError):
        store.update(replace(r, id="r_nope"))
    with pytest.raises(ValueError):
        store.create("main", "app-77aa01b2c3d4", "x", Step.NAG, Step.BUBBLE, reminder=True)

    assert store.settings() == Settings()
    s = Settings(default_ceiling=Step.CALL)
    store.save_settings(s)
    assert store.settings() == s
    assert store.store.db.one("SELECT topic_id FROM reminders WHERE id=?", (r.id,))[0] == store.store.topics.id_of("main")

    # A second store on the same file (as a restart would open it) sees the same state.
    store.store.close()
    again = _reach(tmp_path / "data" / "claub.sqlite3")
    try:
        assert again.get(r.id) == got
        assert again.settings() == s
    finally:
        again.store.close()


def test_create_with_a_reserved_id(tmp_path: Path) -> None:
    store = _reach(tmp_path / "claub.sqlite3")
    try:
        rid = store.new_id()
        assert rid.startswith("r_") and store.get(rid) is None
        r = store.create("main", "app-0123456789ab", "Bins", Step.BUBBLE, Step.NAG, reminder=True, reminder_id=rid)
        assert r.id == rid and store.get(rid).text == "Bins"
        with pytest.raises(sqlite3.IntegrityError):
            store.create("main", "app-0123456789ab", "Again", Step.BUBBLE, Step.NAG, reminder=True, reminder_id=rid)
        with pytest.raises(sqlite3.IntegrityError):  # a reminder belongs to a conversation that exists
            store.create("main", "c_missing", "Nowhere", Step.BUBBLE, Step.NAG, reminder=True)
    finally:
        store.store.close()
