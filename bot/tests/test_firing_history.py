from datetime import datetime, timedelta
from pathlib import Path

import pytest

from claude_assistant.firing_history import FiringHistory, FIRING_HISTORY_RETENTION_DAYS
from tests.fakes import schedule_state


def _history(path: Path, **kwargs) -> FiringHistory:
    return FiringHistory(schedule_state(path)[1].store, **kwargs)


@pytest.fixture
def history(tmp_path: Path) -> FiringHistory:
    return _history(tmp_path / "claub.sqlite3")


def test_all_empty(history: FiringHistory) -> None:
    assert history.all() == []


def test_record_appends_entry(history: FiringHistory) -> None:
    history.record(
        agent="main",
        schedule_id="abc123",
        cron="0 9 * * *",
        prompt="morning check",
        one_shot=False,
    )
    entries = history.all()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["agent"] == "main"
    assert entry["schedule_id"] == "abc123"
    assert entry["cron"] == "0 9 * * *"
    assert entry["prompt"] == "morning check"
    assert entry["one_shot"] is False
    assert "fired_at" in entry
    # fired_at should be parseable as ISO datetime
    datetime.fromisoformat(entry["fired_at"])


def test_record_multiple(history: FiringHistory) -> None:
    history.record("main", "aaa", "0 9 * * *", "first", False)
    history.record("journalist", "bbb", "0 10 * * *", "second", True)
    assert len(history.all()) == 2


def test_recent_filters_by_days(history: FiringHistory) -> None:
    history.record("main", "aaa", "0 9 * * *", "recent", False)
    history.record("main", "old", "0 9 * * *", "old entry", False, fired_at=datetime.now() - timedelta(days=10))
    assert len(history.all()) == 2
    recent = history.recent(days=7)
    assert len(recent) == 1
    assert recent[0]["schedule_id"] == "aaa"


def test_record_prunes_old_entries(tmp_path: Path) -> None:
    history = _history(tmp_path / "claub.sqlite3", retention_days=5)
    # A firing 10 days old, recorded as if kept from before
    history.store.firings.start(
        lane="schedule", topic_id=history.store.topics.id_of("main"), schedule_id="old", cron="0 9 * * *",
        prompt="stale", one_shot=False, started_at=(datetime.now() - timedelta(days=10)).timestamp(), outcome="fired",
    )
    # Recording a new entry should prune the old one
    history.record("main", "new", "0 10 * * *", "fresh", False)
    entries = history.all()
    assert len(entries) == 1
    assert entries[0]["schedule_id"] == "new"


def test_persistence(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    h1 = _history(path)
    h1.record("main", "aaa", "0 9 * * *", "test", False)
    h1.store.close()
    assert len(_history(path).all()) == 1


def test_default_retention_days() -> None:
    assert FIRING_HISTORY_RETENTION_DAYS == 30


def test_chain_wakes_are_their_own_lane_and_read_back_as_heartbeats(history) -> None:
    history.record("main", "chain", "", "rebuild it", one_shot=True, kind="heartbeat")
    [row] = history.store.firings.since(0)
    assert (row.lane, row.reason, row.outcome) == ("chain", "rebuild it", "fired")
    [e] = history.all()
    assert (e["kind"], e["schedule_id"], e["prompt"]) == ("heartbeat", "chain", "rebuild it")


def test_failed_and_missed_firings_count_for_nothing(history) -> None:
    topic = history.store.topics.id_of("main")
    for outcome in ("failed", "missed", "running", "replied"):
        history.store.firings.start(lane="schedule", topic_id=topic, schedule_id=outcome, outcome=outcome)
    assert sorted(e["schedule_id"] for e in history.recent_for_agent("main")) == ["replied", "running"]


def test_record_defaults_kind_schedule(tmp_path: Path) -> None:
    h = _history(tmp_path / "claub.sqlite3")
    h.record("main", "abc", "0 9 * * *", "p", one_shot=True)
    assert h.all()[0]["kind"] == "schedule"


def test_count_recent_kind_counts_only_matching(tmp_path: Path) -> None:
    h = _history(tmp_path / "claub.sqlite3")
    h.record("main", "heartbeat", "", "reason", one_shot=True, kind="heartbeat")
    h.record("main", "abc", "0 9 * * *", "p", one_shot=True)  # schedule kind
    h.record("other", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    assert h.count_recent_kind("main", "heartbeat", hours=24) == 1
    assert h.count_recent_kind("other", "heartbeat", hours=24) == 1
    assert h.count_recent_kind("main", "schedule", hours=24) == 1


def test_count_recent_kind_excludes_skipped_and_old(history) -> None:
    now = datetime.now()
    history.record("main", "s1", "", "p", one_shot=True, skipped=True, kind="heartbeat")
    history.record("main", "s2", "", "p", one_shot=True, kind="heartbeat", fired_at=now - timedelta(hours=30))
    assert history.count_recent_kind("main", "heartbeat", hours=24) == 0


def test_recent_for_agent_filters_agent_kind_skipped(tmp_path: Path) -> None:
    h = _history(tmp_path / "claub.sqlite3")
    h.record("main", "a1", "0 9 * * *", "p", one_shot=True)
    h.record("main", "a2", "0 9 * * *", "p", one_shot=False, skipped=True)
    h.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    h.record("other", "b1", "0 9 * * *", "p", one_shot=True)
    entries = h.recent_for_agent("main", days=7)
    assert [e["schedule_id"] for e in entries] == ["a1"]


def test_an_agents_firings_are_read_in_one_query_with_its_child_topics(history: FiringHistory) -> None:
    """The heartbeat asks for one agent's firings several times per check: one query over its subtree, with the
    same entries as filtering every agent's."""
    store = history.store
    main = store.topics.id_of("main")
    child = store.topics.create_child(main, "Trips", actor="test")
    grandchild = store.topics.create_child(child.id, "Japan", actor="test")
    history.record("main", "aaa", "0 9 * * *", "top", False)
    history.record("journalist", "bbb", "0 9 * * *", "other", False)
    store.firings.start(lane="schedule", topic_id=grandchild.id, schedule_id="ccc", prompt="deep", outcome="fired")
    store.firings.start(lane="heartbeat", topic_id=child.id, reason="wake", outcome="fired")
    expected = [e for e in history.all() if e["agent"] == "main" and e["kind"] == "schedule" and not e["skipped"]]
    assert {e["schedule_id"] for e in expected} == {"aaa", "ccc"}

    statements: list[str] = []
    store.db._conn.set_trace_callback(statements.append)
    try:
        assert history.recent_for_agent("main", days=7, kind="schedule") == expected
        assert history.count_recent_kind("main", "heartbeat", hours=24) == 1
    finally:
        store.db._conn.set_trace_callback(None)
    assert len(statements) == 2, statements
    assert all("agent" in e for e in history.recent(7)) and len(history.recent(7)) == 4
