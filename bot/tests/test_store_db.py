"""The database layer: pragmas, the schema and its migrations, transactions, the change sequence, ids."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from claude_assistant.store import Database, SchemaTooNew, SchemaTooOld, Store
from claude_assistant.store.ids import new_id, ulid
from claude_assistant.store.schema import BASE_VERSION, MIGRATIONS

LATEST = BASE_VERSION + len(MIGRATIONS)

TABLES = {
    "meta", "topics", "conversations", "sessions", "connector_links", "changes", "turns", "messages",
    "messages_fts", "attachments", "notes", "notes_fts", "note_files", "schedules", "firings",
    "reminders", "devices", "settings", "topic_log", "deleted", "idempotency", "continuations",
}


def test_a_new_database_is_created_and_migrated(tmp_path: Path) -> None:
    path = tmp_path / "data" / "claub.sqlite3"
    db = Database(path)
    try:
        assert path.exists()
        assert db.schema_version == LATEST == 26
        tables = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert TABLES <= tables
    finally:
        db.close()


def test_version_4_takes_out_what_protocol_v1_left(tmp_path: Path) -> None:
    """v1's devices and app ids go, old activity rows show their summary or lose v1's markup, and the removed
    settings leave the rows (``MIGRATIONS[0]``)."""
    import json

    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=())
    assert db.schema_version == 3
    db.execute("INSERT INTO topics(id, title, created_at, updated_at) VALUES ('t_root', 'Inbox', 0, 0)")
    db.execute("INSERT INTO topics(id, parent_id, agent, title, settings, created_at, updated_at, folder)"
               " VALUES ('t_main', 't_root', 'main', 'Main', ?, 0, 0, 'main-x')",
               (json.dumps({"model": "opus", "tool_progress": False}),))
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES"
               " ('c_1', 't_main', 'chat', 0, 0)")
    db.execute("INSERT INTO connector_links(connector, external_id, conversation_id, created_at) VALUES"
               " ('app', 'app-0123456789ab', 'c_1', 0), ('discord', '42', 'c_1', 0)")
    for seq, (shown, activity) in enumerate((("-# \U0001F4D6 Read `a.md`", json.dumps({"items": [], "summary": "Read a.md"})),
                            ("-# \U0001F4D6 Read `b.md`\nThinking\n-# Edit", None),
                            ("Read c.md", json.dumps({"items": [], "summary": "Read c.md"}))), start=1):
        db.execute("INSERT INTO messages(conversation_id, role, kind, shown, notice, activity, at, seq) VALUES"
                   " ('c_1', 'notice', 'chat', ?, 'activity', ?, 0, ?)", (shown, activity, seq))
    db.execute("INSERT INTO messages(conversation_id, role, kind, shown, at, seq) VALUES"
               " ('c_1', 'agent', 'chat', '-# not an activity', 0, 9)")
    db.execute("INSERT INTO devices(device_id, fcm_token, name, updated_at, protocol) VALUES"
               " ('old', 'tok-1', 'S24', 0, 1), ('new', 'tok-2', 'Pixel', 0, 2)")
    db.execute("INSERT INTO settings(key, value) VALUES ('reach', ?)", (json.dumps(
        {"favorites": ["main"], "ceilings": {"t_main": "call"}, "quiet_hours": None, "default_ceiling": "nag"}),))
    db.execute("INSERT INTO meta(key, value) VALUES ('ceilings_moved', '1')")
    db.close()

    db = Database(path, migrations=MIGRATIONS[:2])
    try:
        assert db.schema_version == 5
        assert [r["device_id"] for r in db.all("SELECT * FROM devices")] == ["new"]
        assert "protocol" not in db.one("SELECT * FROM devices").keys()
        links = {r["connector"]: r["external_id"] for r in db.all("SELECT * FROM connector_links")}
        assert links == {"app": "c_1", "discord": "42"}
        assert [r["shown"] for r in db.all("SELECT shown FROM messages ORDER BY id")] == [
            "Read a.md", "\U0001F4D6 Read `b.md`\nThinking\nEdit", "Read c.md", "-# not an activity"]
        assert json.loads(db.one("SELECT settings FROM topics WHERE id='t_main'")[0]) == {"model": "opus"}
        assert json.loads(db.one("SELECT value FROM settings WHERE key='reach'")[0]) == {
            "quiet_hours": None, "default_ceiling": "nag"}
        assert db.one("SELECT 1 FROM meta WHERE key='ceilings_moved'") is None
    finally:
        db.close()


def test_version_6_makes_a_whole_connection_grant_star(tmp_path: Path) -> None:
    """A grant is the tools a topic may use now: ``[]`` (the whole connection, before) becomes ``["*"]``;
    lists and other settings stay (``MIGRATIONS[2]``)."""
    import json

    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:2])
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', ?, 0, 0)",
               (json.dumps({"grants": {}}),))
    rows = {"t_main": {"grants": {"hass": [], "notion": ["search"], "steam": ["*"]}, "model": "opus"},
            "t_coach": {"model": "haiku"}}
    for position, (topic_id, settings) in enumerate(rows.items()):
        db.execute("INSERT INTO topics(id, parent_id, title, settings, created_at, updated_at, folder, position)"
                   " VALUES (?, 't_root', ?, ?, 0, 0, ?, ?)", (topic_id, topic_id, json.dumps(settings), topic_id, position))
    db.close()

    db = Database(path, migrations=MIGRATIONS[:3])
    try:
        assert db.schema_version == 6
        settings = {r["id"]: json.loads(r["settings"]) for r in db.all("SELECT id, settings FROM topics")}
        assert settings == {"t_root": {"grants": {}}, "t_coach": {"model": "haiku"},
                            "t_main": {"grants": {"hass": ["*"], "notion": ["search"], "steam": ["*"]},
                                       "model": "opus"}}
    finally:
        db.close()


def test_v7_adds_the_conversation_start_dir(tmp_path: Path) -> None:
    """A conversation may start in its own directory (``MIGRATIONS[3]``); conversations from before have none."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:3])
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.close()
    db = Database(path, migrations=MIGRATIONS[:4])
    try:
        assert db.schema_version == 7
        assert db.one("SELECT start_dir FROM conversations WHERE id='c_1'")["start_dir"] is None
    finally:
        db.close()


def test_v8_adds_the_conversation_voice_model_and_stamps_its_changes(tmp_path: Path) -> None:
    """A conversation's own voice model (``MIGRATIONS[4]``): none for those from before; the feed sees it change."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:4])
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, model_override, created_at, updated_at)"
               " VALUES ('c_1', 't_root', 'chat', 'opus', 0, 0)")
    db.close()
    db = Database(path, migrations=MIGRATIONS[:5])
    try:
        assert db.schema_version == 8
        row = db.one("SELECT model_override, voice_model_override, seq FROM conversations WHERE id='c_1'")
        assert (row["model_override"], row["voice_model_override"]) == ("opus", None)
        db.execute("UPDATE conversations SET voice_model_override='sonnet' WHERE id='c_1'")
        after = db.one("SELECT seq FROM conversations WHERE id='c_1'")["seq"]
        assert after > row["seq"]
        db.execute("UPDATE conversations SET title='T' WHERE id='c_1'")
        assert db.one("SELECT seq FROM conversations WHERE id='c_1'")["seq"] > after, "the other columns still stamp"
    finally:
        db.close()


def test_pragmas(store: Store) -> None:
    db = store.db
    assert db.one("PRAGMA journal_mode")[0] == "wal"
    assert db.one("PRAGMA synchronous")[0] == 2  # FULL
    assert db.one("PRAGMA foreign_keys")[0] == 1
    assert db.one("PRAGMA busy_timeout")[0] == 5000


def test_reopening_keeps_data_and_runs_no_migration_twice(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    db = Database(path)
    db.execute("INSERT INTO settings(key, value) VALUES ('k', 'v')")
    db.close()
    db = Database(path)
    try:
        assert db.schema_version == LATEST
        assert db.one("SELECT value FROM settings WHERE key='k'")[0] == "v"
    finally:
        db.close()


def test_migrations_run_forward_from_the_stored_version(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    Database(path, migrations=MIGRATIONS).close()
    db = Database(path, migrations=(*MIGRATIONS, "CREATE TABLE extra (x INTEGER);"))
    try:
        assert db.schema_version == LATEST + 1
        assert db.one("SELECT name FROM sqlite_master WHERE name='extra'") is not None
    finally:
        db.close()


def test_a_failed_migration_leaves_the_previous_version(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    Database(path).close()
    bad = "CREATE TABLE half (x INTEGER); INSERT INTO nowhere VALUES (1);"
    with pytest.raises(sqlite3.OperationalError):
        Database(path, migrations=(*MIGRATIONS, bad))
    db = Database(path)
    try:
        assert db.schema_version == LATEST
        assert db.one("SELECT name FROM sqlite_master WHERE name='half'") is None
    finally:
        db.close()


def test_a_newer_database_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    Database(path, migrations=(*MIGRATIONS, "SELECT 1;")).close()
    with pytest.raises(SchemaTooNew):
        Database(path)


def test_a_database_older_than_the_base_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    db = Database(path)
    db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    db.close()
    with pytest.raises(SchemaTooOld):
        Database(path)


def test_transaction_commits_and_rolls_back(store: Store) -> None:
    db = store.db
    with db.transaction():
        db.execute("INSERT INTO settings(key, value) VALUES ('a', '1')")
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute("INSERT INTO settings(key, value) VALUES ('b', '2')")
            raise RuntimeError("boom")
    assert [r["key"] for r in db.all("SELECT key FROM settings")] == ["a"]


def test_nested_transactions_join_the_outer_one(store: Store) -> None:
    db = store.db
    with pytest.raises(RuntimeError):
        with store.transaction():
            with db.transaction():
                db.execute("INSERT INTO settings(key, value) VALUES ('inner', '1')")
            raise RuntimeError("outer fails")
    assert db.one("SELECT key FROM settings WHERE key='inner'") is None


def test_a_transaction_excludes_other_threads(store: Store) -> None:
    """A statement from another thread waits for the transaction instead of joining it."""
    db = store.db
    inside, done = threading.Event(), threading.Event()

    def other() -> None:
        inside.wait()
        db.execute("INSERT INTO settings(key, value) VALUES ('other', '1')")
        done.set()

    thread = threading.Thread(target=other)
    thread.start()
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.execute("INSERT INTO settings(key, value) VALUES ('mine', '1')")
            inside.set()
            assert not done.wait(0.2)
            raise RuntimeError("roll back mine only")
    thread.join(5)
    assert [r["key"] for r in db.all("SELECT key FROM settings")] == ["other"]


def test_foreign_keys_are_enforced(store: Store) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute(
            "INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c', 'nope', 'chat', 0, 0)"
        )


def test_next_seq_draws_one_increasing_sequence(store: Store) -> None:
    assert store.db.last_seq() == 0
    first = store.next_seq("message", "c_1")
    second = store.next_seq("turn")
    assert second == first + 1 == store.db.last_seq()


def test_seq_survives_a_reopen(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    store = Store.open(path)
    drawn = store.next_seq("a")
    store.close()
    store = Store.open(path)
    try:
        assert store.next_seq("b") == drawn + 1
    finally:
        store.close()


def test_messages_fts_indexes_said_only(store: Store) -> None:
    db = store.db
    now = 0.0
    db.execute("INSERT INTO topics(id, title, created_at, updated_at) VALUES ('t_root', 'root', ?, ?)", (now, now))
    db.execute(
        "INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c', 't_root', 'chat', ?, ?)",
        (now, now),
    )
    db.execute("INSERT INTO messages(seq, conversation_id, role, kind, shown, said, at) VALUES (1, 'c', 'user', 'chat', 'hello shown', 'apples said', 0)")
    db.execute("INSERT INTO messages(seq, conversation_id, role, kind, shown, at) VALUES (2, 'c', 'notice', 'chat', 'apples notice', 0)")
    hits = db.all("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'apples'")
    assert len(hits) == 1
    db.execute("UPDATE messages SET said='pears' WHERE seq=1")
    assert db.all("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'apples'") == []
    assert len(db.all("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'pears'")) == 1
    db.execute("DELETE FROM messages WHERE seq=1")
    assert db.all("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'pears'") == []
    assert db.one("PRAGMA integrity_check")[0] == "ok"


def test_ulids_sort_by_time_and_are_unique() -> None:
    ids = [ulid(1_700_000_000 + i) for i in range(50)]
    assert ids == sorted(ids)
    assert all(len(i) == 26 for i in ids)
    assert len({ulid() for _ in range(1000)}) == 1000
    assert ulid(0).startswith("0000000000")


def test_new_id_has_its_prefix() -> None:
    conversation = new_id("c")
    assert conversation.startswith("c_") and len(conversation) == 28


def test_a_full_disk_in_a_transaction_raises_its_own_error(store: Store) -> None:
    """SF10: SQLite rolls back by itself; our ROLLBACK must not replace "database or disk is full"."""
    db = store.db
    db.execute("CREATE TABLE big (x BLOB)")
    pages = db.one("PRAGMA page_count")[0]
    db.execute(f"PRAGMA max_page_count={pages + 2}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with db.transaction():
            for _ in range(50):
                db.execute("INSERT INTO big VALUES (randomblob(4096))")
    assert not db._conn.in_transaction
    with db.transaction():  # the next one starts cleanly
        db.execute("DELETE FROM big")


def test_version_10_adds_a_messages_summary(tmp_path: Path) -> None:
    """``MIGRATIONS[6]``: a database at version 9 keeps its messages, with no summary; new ones store theirs."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:6])
    assert db.schema_version == 9
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.close()
    store = Store(Database(path))
    try:
        assert store.db.schema_version == 26
        old = store.messages.record("c_1", "agent", "chat", shown="Plain.", said="Plain.")
        assert store.messages.get(old.id).summary is None
        new = store.messages.record("c_1", "agent", "chat", shown="The report.", summary="Short.")
        assert store.messages.get(new.id).summary == "Short."
        assert store.messages.show(old.id, "Report.", summary="Glance.").summary == "Glance."
    finally:
        store.close()


def test_version_11_adds_a_conversations_background(tmp_path: Path) -> None:
    """``MIGRATIONS[7]``: a database at version 10 keeps its conversations, with no background tasks; a change of
    them stamps the conversation (the feed announces it), and writing the same tasks again does not."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:7])
    assert db.schema_version == 10
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.close()
    store = Store(Database(path))
    try:
        assert store.db.schema_version == 26
        assert store.conversations.get("c_1").background == ()
        seq = store.conversations.get("c_1").seq
        task = {"id": "b1", "description": "npm run dev", "kind": "local_bash", "started_at": 5.0}
        store.conversations.set_background("c_1", [task])
        stamped = store.conversations.get("c_1")
        assert stamped.background == (task,) and stamped.seq > seq
        store.conversations.set_background("c_1", [task])
        assert store.conversations.get("c_1").seq == stamped.seq
        store.conversations.set_background("c_1", [])
        assert store.conversations.get("c_1").background == () and store.conversations.get("c_1").seq > stamped.seq
    finally:
        store.close()


def _plan(db: Database, sql: str, params: tuple = ()) -> str:
    return " | ".join(r["detail"] for r in db.all("EXPLAIN QUERY PLAN " + sql, params))


def test_versions_14_and_15_watch_the_columns_they_were_released_with() -> None:
    """Released migrations are frozen: a wire column added later must not reach the triggers 14 and 15 made."""
    from claude_assistant.store import schema

    assert ("CREATE TRIGGER v3_topics_update AFTER UPDATE OF parent_id, title, state, locked, position, settings,"
            " updated_at, closed_at, touched, machine ON topics") in schema._V14
    assert ("CREATE TRIGGER v3_conversations_update AFTER UPDATE OF topic_id, origin, title, title_provisional,"
            " state, hidden, model_override, context_pct, closed_by, read_through, live, last_activity_at, touched,"
            " voice_model_override, background, pinned_links, model ON conversations") in schema._V15
    assert "WIRE_COLUMNS" not in schema._V14 and "WIRE_COLUMNS" not in schema._V15  # (text, not names)


def test_version_16_indexes_the_hot_lookups_and_clears_drawn_numbers(tmp_path: Path) -> None:
    """``MIGRATIONS[12]``: the lookups the scheduler, reminders and deletions make use an index; the rows
    ``next_seq`` left in ``changes`` go (the sequence keeps counting), the deletions' rows stay."""
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:12])
    assert db.schema_version == 15
    drawn = [db.next_seq("message", "c_1") for _ in range(3)]
    db.execute("INSERT INTO changes(kind, ref, at) VALUES ('stamp.deleted', 'r_1', 0)")
    deleted = db.last_seq()
    assert deleted > drawn[-1]
    db.close()
    db = Database(path)
    try:
        assert db.schema_version == 26
        assert [tuple(r) for r in db.all("SELECT seq, kind FROM changes")] == [(deleted, "stamp.deleted")]
        assert db.next_seq("message") == deleted + 1
        plans = {
            "turns_by_firing": _plan(db, "SELECT id FROM turns WHERE firing_id=?", (1,)),
            "firings_by_schedule": _plan(db, "SELECT 1 FROM firings WHERE schedule_id=? AND outcome='running'", ("s",)),
            "firings_by_conversation": _plan(db, "SELECT id FROM firings WHERE conversation_id=?", ("c",)),
            "schedules_by_conversation": _plan(db, "SELECT id FROM schedules WHERE conversation_id=?", ("c",)),
            "reminders_by_conversation": _plan(db, "SELECT id FROM reminders WHERE conversation_id=?", ("c",)),
            "continuations_by_conversation": _plan(
                db, "SELECT id FROM continuations WHERE conversation_id=?", ("c",)),
            "messages_by_reminder": _plan(db, "SELECT min(id) FROM messages WHERE reminder_id=?", ("r",)),
        }
        plans["conversations_by_activity"] = _plan(
            db, "SELECT c.* FROM conversations c WHERE coalesce(c.last_activity_at, c.updated_at) <= ?"
                " ORDER BY coalesce(c.last_activity_at, c.updated_at) DESC, c.id DESC LIMIT 50", (1.0,))
        plans["messages_said_by_conversation"] = _plan(
            db, "SELECT max(m.at) FROM messages m WHERE m.conversation_id=? AND m.said IS NOT NULL", ("c",))
        for index, plan in plans.items():
            assert index in plan, (index, plan)
        last_for = _plan(db, "SELECT schedule_id, max(id) FROM firings WHERE lane='schedule'"
                             " AND schedule_id IN (?, ?) GROUP BY schedule_id", ("a", "b"))
        assert "firings_by_schedule" in last_for
    finally:
        db.close()


def test_a_drawn_number_leaves_no_row(store: Store) -> None:
    """``next_seq`` draws from ``changes`` and deletes its row at once, as the triggers' stamps do."""
    before = store.db.last_seq()
    seq = store.next_seq("message", "c_1")
    assert seq == before + 1 == store.db.last_seq()
    assert store.db.one("SELECT count(*) FROM changes")[0] == 0
    with store.db.transaction():
        inside = store.next_seq("turn")
    assert inside == seq + 1 and store.db.one("SELECT count(*) FROM changes")[0] == 0


def test_v25_gives_a_topic_that_sets_ephemeral_quiet_too(tmp_path: Path) -> None:
    """``quiet`` (protocol 2.43) took over the unread half of ``ephemeral`` (``MIGRATIONS[21]``): a topic that set
    ``ephemeral: true`` itself gets ``quiet: true``, so it behaves as before; nothing else changes."""
    import json

    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:21])
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    rows = {"t_home": {"ephemeral": True, "model": "haiku"}, "t_off": {"ephemeral": False},
            "t_set": {"ephemeral": True, "quiet": False}, "t_none": {}}
    for position, (topic_id, settings) in enumerate(rows.items()):
        db.execute("INSERT INTO topics(id, parent_id, title, settings, created_at, updated_at, folder, position)"
                   " VALUES (?, 't_root', ?, ?, 0, 0, ?, ?)", (topic_id, topic_id, json.dumps(settings), topic_id, position))
    db.close()
    db = Database(path, migrations=MIGRATIONS[:22])
    try:
        assert db.schema_version == 25
        settings = {r["id"]: json.loads(r["settings"]) for r in db.all("SELECT id, settings FROM topics")}
        assert settings == {"t_root": {}, "t_home": {"ephemeral": True, "model": "haiku", "quiet": True},
                            "t_off": {"ephemeral": False}, "t_set": {"ephemeral": True, "quiet": False}, "t_none": {}}
    finally:
        db.close()
