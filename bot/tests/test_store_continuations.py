"""Continuations in the store: one pending per conversation, replaced or cancelled, claimed once."""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_assistant.store import Database, Store
from claude_assistant.store.schema import MIGRATIONS
from tests.fakes import make_topics


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    make_topics(store, tmp_path, ("main",))
    yield store
    store.close()


def _conv(store: Store) -> str:
    return store.conversations.create(store.topics.id_of("main"), "chat").id


def test_set_records_a_pending_continuation(store: Store) -> None:
    conv = _conv(store)
    c, replaced = store.continuations.set(conv, "check the deploy", due_at=1600.0, now=1000.0)
    assert replaced is None
    assert (c.conversation_id, c.message, c.created_at, c.due_at, c.state) == (conv, "check the deploy", 1000.0,
                                                                               1600.0, "pending")
    assert (c.fired_at, c.fired_by) == (None, None)
    assert store.continuations.pending(conv) == c


def test_a_new_one_replaces_the_pending_one(store: Store) -> None:
    conv = _conv(store)
    first, _ = store.continuations.set(conv, "first", due_at=1600.0, now=1000.0)
    second, replaced = store.continuations.set(conv, "second", due_at=1700.0, now=1100.0)
    assert replaced == first
    assert store.continuations.pending(conv) == second
    assert store.continuations.get(first.id).state == "cancelled"
    assert store.continuations.count_pending() == 1


def test_each_conversation_has_its_own(store: Store) -> None:
    a, b = _conv(store), _conv(store)
    store.continuations.set(a, "a", due_at=1600.0, now=1000.0)
    store.continuations.set(b, "b", due_at=1600.0, now=1000.0)
    assert store.continuations.count_pending() == 2


def test_cancel(store: Store) -> None:
    conv = _conv(store)
    c, _ = store.continuations.set(conv, "x", due_at=1600.0, now=1000.0)
    assert store.continuations.cancel(conv) == c
    assert store.continuations.pending(conv) is None
    assert store.continuations.get(c.id).state == "cancelled"
    assert store.continuations.cancel(conv) is None


def test_awaiting_restart_lists_only_pending_rows_from_before_that_wait_for_one(store: Store) -> None:
    a, b, c, d = _conv(store), _conv(store), _conv(store), _conv(store)
    store.continuations.set(d, "a timer", due_at=5000.0, now=1000.0)
    old, _ = store.continuations.set(a, "old", due_at=5000.0, after_restart=True, now=1000.0)
    store.continuations.set(b, "new", due_at=5000.0, after_restart=True, now=2000.0)
    store.continuations.set(c, "cancelled", due_at=5000.0, after_restart=True, now=1000.0)
    store.continuations.cancel(c)
    assert store.continuations.awaiting_restart(1500.0) == [old]


def test_due_and_next_due(store: Store) -> None:
    a, b = _conv(store), _conv(store)
    assert store.continuations.next_due() is None
    soon, _ = store.continuations.set(a, "soon", due_at=1600.0, now=1000.0)
    store.continuations.set(b, "later", due_at=1900.0, now=1000.0)
    assert store.continuations.next_due() == 1600.0
    assert store.continuations.due(1599.0) == []
    assert store.continuations.due(1600.0) == [soon]


def test_claim_marks_it_done_exactly_once(store: Store) -> None:
    conv = _conv(store)
    c, _ = store.continuations.set(conv, "x", due_at=1600.0, now=1000.0)
    assert store.continuations.claim(c.id, "restart", at=1200.0) is True
    assert store.continuations.claim(c.id, "deadline", at=1600.0) is False
    done = store.continuations.get(c.id)
    assert (done.state, done.fired_by, done.fired_at) == ("done", "restart", 1200.0)
    assert store.continuations.pending(conv) is None
    assert store.continuations.due(2000.0) == []


def test_claim_refuses_a_cancelled_one(store: Store) -> None:
    conv = _conv(store)
    c, _ = store.continuations.set(conv, "x", due_at=1600.0, now=1000.0)
    store.continuations.cancel(conv)
    assert store.continuations.claim(c.id, "deadline", at=1700.0) is False


def test_claim_knows_only_restart_and_deadline(store: Store) -> None:
    conv = _conv(store)
    c, _ = store.continuations.set(conv, "x", due_at=1600.0, now=1000.0)
    with pytest.raises(ValueError):
        store.continuations.claim(c.id, "whim", at=1200.0)


def test_v9_adds_the_continuations_table(tmp_path: Path) -> None:
    """``MIGRATIONS[5]``: a database at version 8 gets the table, empty; its conversations stay."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:5])
    assert db.schema_version == 8
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.close()
    store = Store(Database(path))
    try:
        assert store.db.schema_version == 26
        assert store.continuations.count_pending() == 0
        c, _ = store.continuations.set("c_1", "after the migration", due_at=60.0, now=0.0)
        assert store.continuations.pending("c_1") == c
    finally:
        store.close()


def test_v26_rows_from_before_wait_for_a_restart(tmp_path: Path) -> None:
    """The deploy that brings the column is itself waited for with a row from before it."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:22])
    assert db.schema_version == 25
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.execute("INSERT INTO continuations(conversation_id, message, created_at, due_at) VALUES ('c_1', 'verify', 0, 60)")
    db.close()
    store = Store(Database(path))
    try:
        assert [c.message for c in store.continuations.awaiting_restart(1.0)] == ["verify"]
    finally:
        store.close()
