"""The change feed's stamps: every client-visible change draws a number, whoever writes it."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

from claude_assistant.store import Store
from claude_assistant.store.schema import WIRE_COLUMNS

# --- Stamps ---


def _stamped_since(store: Store, before: int) -> set[tuple[str, str]]:
    """Every (table, key) whose stamp is above *before*."""
    out = set()
    for table, key in (("topics", "id"), ("conversations", "id"), ("reminders", "id"), ("schedules", "id"),
                       ("settings", "key")):
        out |= {(table, r[0]) for r in store.db.all(f"SELECT {key} FROM {table} WHERE seq > ?", (before,))}
    return out


def test_stamps_leave_no_rows_in_changes(store: Store) -> None:
    """Review S1: a stamp or a drawn number (a message's) leaves no row (nothing reads them); a deletion keeps its row."""
    convs = _stamped_rows(store)
    for i in range(3):
        store.messages.record(convs["t_a"], "agent", "chat", shown=f"m{i}", said="x")
    store.db.execute("DELETE FROM reminders WHERE id='r_1'")
    kinds = dict(store.db.all("SELECT kind, count(*) FROM changes GROUP BY kind"))
    assert kinds == {"stamp.deleted": 1}
    assert store.last_seq() > 4 and _seq(store, "conversations", "id", convs["t_a"]) == store.last_seq()


def _seq(store: Store, table: str, key: str, value: str) -> int:
    return store.db.one(f"SELECT seq FROM {table} WHERE {key}=?", (value,))[0]


def _tree(store: Store) -> dict[str, str]:
    """root > main (agent) > a > a1, and main > b, with one conversation in each of main, a, a1, b."""
    now = time.time()
    x = store.db.execute
    x("INSERT INTO topics(id, parent_id, title, settings, created_at, updated_at) VALUES ('t_root', NULL, 'Inbox', '{}', ?, ?)",
      (now, now))
    x("INSERT INTO topics(id, parent_id, agent, title, created_at, updated_at) VALUES ('t_main', 't_root', 'main', 'Main', ?, ?)",
      (now, now))
    for tid, parent, pos in (("t_a", "t_main", 0), ("t_a1", "t_a", 0), ("t_b", "t_main", 1)):
        x("INSERT INTO topics(id, parent_id, title, position, folder, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
          (tid, parent, tid, pos, tid, now, now))
    return {tid: store.conversations.create(tid, "chat").id for tid in ("t_main", "t_a", "t_a1", "t_b")}


# (table, key column, a row's key, write that changes one wire column) for each wire column;
# then the writes to columns clients never see, which must not stamp.
WIRE_WRITES = [
    ("topics", "id", "t_a", f"UPDATE topics SET {c} = {v} WHERE id='t_a'") for c, v in (
        ("parent_id", "'t_b'"), ("title", "'Renamed'"), ("state", "'closed'"), ("locked", "1"), ("position", "5"),
        ("settings", "'{\"model\": \"opus\"}'"), ("updated_at", "updated_at + 1"), ("closed_at", "123"),
        ("touched", "touched + 1"))
] + [
    ("conversations", "id", None, f"UPDATE conversations SET {c} = {v} WHERE id=:cid") for c, v in (
        ("topic_id", "'t_b'"), ("origin", "'quick'"), ("title", "'T'"), ("title_provisional", "1"),
        ("state", "'running'"), ("hidden", "1"), ("model_override", "'opus'"), ("voice_model_override", "'sonnet'"),
        ("context_pct", "12.5"),
        ("closed_by", "'user'"), ("read_through", "99"), ("live", "1 - live"), ("last_activity_at", "5"),
        ("touched", "touched + 1"))
] + [
    ("reminders", "id", "r_1", f"UPDATE reminders SET {c} = {v} WHERE id='r_1'") for c, v in (
        ("text", "'Later'"), ("reminder", "0"), ("step", "'nag'"), ("top_step", "'call'"), ("state", "'snoozed'"),
        ("snoozed_until", "77"), ("next_escalation_at", "88"), ("updated_at", "99"), ("outcomes", "'[1]'"),
        ("paused_by", "'user'"))
] + [
    ("schedules", "id", "s_1", f"UPDATE schedules SET {c} = {v} WHERE id='s_1'") for c, v in (
        ("kind", "'once', fire_at = 5"), ("fire_at", "5"), ("cron", "'1 * * * *'"), ("next_fire_at", "9"), ("skip_chance", "0.5"),
        ("prompt", "'P2'"), ("state", "'paused'"), ("paused_by", "'user'"), ("touched", "touched + 1"))
] + [("settings", "key", "reach", "UPDATE settings SET value = '{\"x\": 2}' WHERE key='reach'")]

QUIET_WRITES = [
    ("topics", "id", "t_a", "UPDATE topics SET folder='elsewhere', closed_by='x' WHERE id='t_a'"),
    ("topics", "id", "t_a", "UPDATE topics SET title=title, settings=settings WHERE id='t_a'"),
    ("conversations", "id", None, "UPDATE conversations SET generation=generation+1, last_turn_at=4, pinned=1,"
     " updated_at=8, closed_at=3 WHERE id=:cid"),
    ("reminders", "id", "r_1", "UPDATE reminders SET call_attempts=2, last_delivered_step='nag', created_at=4 WHERE id='r_1'"),
    ("schedules", "id", "s_1", "UPDATE schedules SET created_by='x', updated_at=7 WHERE id='s_1'"),
    ("settings", "key", "reach", "UPDATE settings SET value=value WHERE key='reach'"),
]


def _stamped_rows(store: Store) -> dict[str, str]:
    convs = _tree(store)
    store.db.execute(
        "INSERT INTO reminders(id, topic_id, conversation_id, text, reminder, step, top_step, state, created_at,"
        " updated_at, outcomes, call_attempts) VALUES ('r_1', 't_a', ?, 'Water', 1, 'bubble', 'nag', 'open', 1, 1, '[]', 0)",
        (convs["t_a"],))
    store.schedules.create("t_a", kind="cron", cron="0 9 * * *", prompt="P", schedule_id="s_1")
    store.db.execute("INSERT INTO settings(key, value) VALUES ('reach', '{}')")
    return convs


@pytest.mark.parametrize("table,key,value,sql", WIRE_WRITES)
def test_every_wire_column_change_stamps(store: Store, table, key, value, sql) -> None:
    convs = _stamped_rows(store)
    value = value or convs["t_a"]
    before = store.last_seq()
    store.db.execute(sql, {"cid": convs["t_a"]})
    seq = _seq(store, table, key, value)
    assert seq > before and (table, value) in _stamped_since(store, before)


@pytest.mark.parametrize("table,key,value,sql", QUIET_WRITES)
def test_a_write_to_columns_clients_never_see_does_not_stamp(store: Store, table, key, value, sql) -> None:
    convs = _stamped_rows(store)
    before = store.last_seq()
    store.db.execute(sql, {"cid": convs["t_a"]})
    assert store.last_seq() == before


def test_raw_sql_from_a_second_connection_is_stamped(store: Store) -> None:
    convs = _tree(store)
    before = store.last_seq()
    other = sqlite3.connect(store.path, isolation_level=None)
    try:
        other.execute("UPDATE topics SET title='From outside' WHERE id='t_b'")
        other.execute("UPDATE conversations SET title='Outside too' WHERE id=?", (convs["t_b"],))
    finally:
        other.close()
    topic_seq, conv_seq = _seq(store, "topics", "id", "t_b"), _seq(store, "conversations", "id", convs["t_b"])
    assert before < topic_seq < conv_seq == store.last_seq()


def test_a_message_stamps_its_conversation_after_itself(store: Store) -> None:
    convs = _tree(store)
    cid = convs["t_a"]
    m = store.messages.record(cid, "agent", "chat", said="draft")
    conv = store.conversations.get(cid)
    assert m.seq < conv.seq == store.last_seq()
    assert conv.last_activity_at == pytest.approx(m.at)
    shown = store.messages.show(m.id, "Final")
    conv = store.conversations.get(cid)
    assert m.seq < shown.seq < conv.seq == store.last_seq()


def test_turns_stamp_their_conversation(store: Store) -> None:
    cid = _tree(store)["t_a"]
    for step in ("queue", "start", "end"):
        before = store.last_seq()
        if step == "queue":
            turn = store.turns.queue(cid, "chat")
        elif step == "start":
            store.turns.start(turn)
        else:
            store.turns.end(turn, "replied")
        assert _seq(store, "conversations", "id", cid) == store.last_seq() > before, step


def test_a_reminder_or_a_firing_stamps_what_shows_it(store: Store) -> None:
    convs = _stamped_rows(store)
    store.db.execute("UPDATE reminders SET state='done' WHERE id='r_1'")
    assert _seq(store, "reminders", "id", "r_1") < _seq(store, "conversations", "id", convs["t_a"]) == store.last_seq()
    store.db.execute("UPDATE schedules SET conversation_id=? WHERE id='s_1'", (convs["t_b"],))
    assert _seq(store, "conversations", "id", convs["t_b"]) == store.last_seq()
    store.firings.start(lane="schedule", topic_id="t_a", schedule_id="s_1")
    assert _seq(store, "schedules", "id", "s_1") < _seq(store, "conversations", "id", convs["t_b"]) == store.last_seq()


def test_a_settings_change_restamps_the_subtree_and_nothing_else(store: Store) -> None:
    convs = _tree(store)
    before = store.last_seq()
    store.topics.set_setting("t_a", "model", "opus", actor="test")
    stamped = {key for _, key in _stamped_since(store, before)}
    assert stamped == {"t_a", "t_a1", convs["t_a"], convs["t_a1"]}


def test_a_rename_restamps_the_conversations_below_not_the_topics(store: Store) -> None:
    convs = _tree(store)
    before = store.last_seq()
    store.topics.rename("t_a", "Alpha", actor="test")
    stamped = {key for _, key in _stamped_since(store, before)}
    assert stamped == {"t_a", convs["t_a"], convs["t_a1"]}


def test_close_and_reopen_set_closed_at_and_restamp(store: Store) -> None:
    convs = _tree(store)
    before = store.last_seq()
    closed = store.topics.close("t_a", actor="test")
    assert set(closed) == {"t_a", "t_a1"}
    a = store.topics.get("t_a")
    assert a.closed_at is not None and a.seq > before
    assert all(_seq(store, "conversations", "id", convs[t]) > before for t in ("t_a", "t_a1"))
    assert _seq(store, "conversations", "id", convs["t_b"]) <= before
    before = store.last_seq()
    store.topics.reopen("t_a", actor="test")
    assert store.topics.get("t_a").closed_at is None
    assert all(_seq(store, "conversations", "id", convs[t]) > before for t in ("t_a", "t_a1"))


def test_defaults_restamp_every_topic_only_when_they_change(store: Store) -> None:
    _tree(store)
    assert store.topics.ensure_defaults_stamped("one") is False  # the first start records them
    before = store.last_seq()
    assert store.topics.ensure_defaults_stamped("one") is False and store.last_seq() == before
    assert store.topics.ensure_defaults_stamped("two") is True
    assert {r[0] for r in store.db.all("SELECT id FROM topics WHERE seq > ?", (before,))} == {
        "t_root", "t_main", "t_a", "t_a1", "t_b"}


def test_delete_records_what_was_deleted(store: Store) -> None:
    convs = _stamped_rows(store)
    store.db.execute("DELETE FROM reminders WHERE id='r_1'")
    store.db.execute("DELETE FROM schedules WHERE id='s_1'")
    store.db.execute("DELETE FROM conversations WHERE id=?", (convs["t_a1"],))
    store.db.execute("DELETE FROM topics WHERE id='t_a1'")
    rows = [tuple(r) for r in store.db.all("SELECT kind, id FROM deleted ORDER BY seq")]
    assert rows == [("reminder", "r_1"), ("schedule", "s_1"), ("conversation", convs["t_a1"]), ("topic", "t_a1")]
    seqs = [r[0] for r in store.db.all("SELECT d.seq FROM deleted d JOIN changes c ON c.seq = d.seq")]
    assert len(seqs) == 4


def test_triggers_do_not_recurse(store: Store) -> None:
    """One stamp per row a statement changes, however many triggers it sets off."""
    convs = _tree(store)
    before = store.last_seq()
    store.db.execute("UPDATE topics SET locked=1 WHERE id IN ('t_a', 't_a1', 't_b')")
    assert store.last_seq() == before + 3
    before = store.last_seq()
    store.messages.record(convs["t_a"], "user", "chat", shown="hi", said="hi")
    assert store.last_seq() == before + 2  # the message's own seq, and its conversation's
    before = store.last_seq()
    store.db.execute("UPDATE topics SET title='Again' WHERE id='t_a'")
    assert store.last_seq() == before + 2  # the topic, and its one conversation's path


# --- The commit listener ---


def test_the_commit_listener_hears_commits_and_writes_not_reads(store: Store) -> None:
    heard: list[int] = []
    store.db.set_commit_listener(lambda: heard.append(store.db._depth))
    store.db.one("SELECT 1")
    assert heard == []
    store.db.execute("INSERT INTO settings(key, value) VALUES ('a', '1')")
    assert heard == [0]
    with store.transaction():
        store.db.execute("INSERT INTO settings(key, value) VALUES ('b', '1')")
        with store.transaction():
            store.db.execute("INSERT INTO settings(key, value) VALUES ('c', '1')")
        assert heard == [0]
    assert heard == [0, 0]
    with pytest.raises(RuntimeError), store.transaction():
        store.db.execute("INSERT INTO settings(key, value) VALUES ('d', '1')")
        raise RuntimeError
    assert heard == [0, 0]
    store.db.next_seq("event")
    assert heard == [0, 0, 0]
    store.db.set_commit_listener(None)
    store.db.execute("INSERT INTO settings(key, value) VALUES ('e', '1')")
    assert len(heard) == 3


def test_a_failing_commit_listener_costs_no_write(store: Store) -> None:
    store.db.set_commit_listener(lambda: 1 / 0)
    store.db.execute("INSERT INTO settings(key, value) VALUES ('a', '1')")
    assert json.loads(json.dumps(store.db.one("SELECT value FROM settings WHERE key='a'")[0])) == "1"


def test_the_v3_triggers_are_all_named_v3(store: Store) -> None:
    names = {r[0] for r in store.db.all("SELECT name FROM sqlite_master WHERE type='trigger'")}
    v3 = {n for n in names if n.startswith("v3_")}
    assert {"v3_topics_insert", "v3_conversations_update", "v3_messages_insert", "v3_topics_paths"} <= v3
    assert names - v3 == {"messages_ai", "messages_ad", "messages_au", "notes_ai", "notes_ad", "notes_au"}
    assert set(WIRE_COLUMNS) == {"topics", "conversations", "reminders", "schedules", "settings"}


def test_a_link_added_or_removed_restamps_its_conversation(store: Store) -> None:
    """Review note: v2 shows the conversations with an app link, and lists every link; gaining or losing one
    changes what a client sees, so it stamps."""
    cid = _tree(store)["t_a"]
    before = store.last_seq()
    store.conversations.link(cid, "app", "app-000000000001")
    assert _seq(store, "conversations", "id", cid) > before
    before = store.last_seq()
    store.db.execute("DELETE FROM connector_links WHERE conversation_id=?", (cid,))
    assert _seq(store, "conversations", "id", cid) > before
    before = store.last_seq()
