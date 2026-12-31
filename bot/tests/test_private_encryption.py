"""Server-side AES-256-GCM encryption and in-memory FTS5 search for private machines' database records."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from claude_assistant.archive import ArchiveRegistry
from claude_assistant.reach import ReachStore, Step
from claude_assistant.secret_requests import SecretRequests
from claude_assistant.secret_sealing import SecretIdentity
from claude_assistant.store import (
    DecryptionError, LockedError, MissingKeyError, PrivateCipher, Store, load_cipher_from_env,
)
from claude_assistant.store.crypto import ENC_PREFIX, encode_key, generate_key, is_encrypted, parse_key
from tests.fakes import make_topics

MACHINES = {
    "local": {"host": "local", "title": "Local", "private": True},
    "dev": {"host": "dev", "title": "Dev"},
}


def _setup_store(tmp_path: Path, *, with_key: bool = True):
    home = tmp_path / "claub"
    key = generate_key()
    cipher = PrivateCipher(key) if with_key else None
    store = Store.open(home / "data" / "claub.sqlite3", cipher=cipher)
    layout = make_topics(store, home, ("assistant",))
    local = store.topics.ensure_machine("local", "Local")
    dev = store.topics.ensure_machine("dev", "Dev")
    if with_key:
        store.configure_privacy(("local",), cipher)
    return home, store, layout, local, dev, key


def test_key_parsing_and_cipher_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = generate_key()
    assert parse_key(encode_key(key)) == key
    assert parse_key(key.hex()) == key
    assert parse_key("  " + encode_key(key) + "\n") == key
    with pytest.raises(ValueError):
        parse_key("")
    with pytest.raises(ValueError):
        parse_key("not-a-valid-key")

    key_file = tmp_path / "private.key"
    key_file.write_text(encode_key(key) + "\n")
    monkeypatch.setenv("CLAUB_PRIVATE_KEY", str(key_file))
    cipher = load_cipher_from_env()
    assert cipher is not None

    # Random nonce each time; even a plaintext starting with the prefix round-trips cleanly.
    plain = f"{ENC_PREFIX}user-typed-literal"
    c1, c2 = cipher.encrypt(plain), cipher.encrypt(plain)
    assert c1 != c2 and is_encrypted(c1) and is_encrypted(c2)
    assert cipher.decrypt(c1) == plain
    assert cipher.decrypt(c2) == plain
    assert cipher.decrypt("ordinary plaintext") == "ordinary plaintext"

    wrong = PrivateCipher(generate_key())
    with pytest.raises(DecryptionError):
        wrong.decrypt(c1)
    with pytest.raises(DecryptionError):
        cipher.decrypt(c1[:-2] + ("AA" if not c1.endswith("AA") else "BB"))


def test_fail_closed_when_key_is_missing(tmp_path: Path) -> None:
    home, store, _, local, _, key = _setup_store(tmp_path, with_key=False)
    with pytest.raises(MissingKeyError):
        store.configure_privacy(("local",), None)

    cipher = PrivateCipher(key)
    store.configure_privacy(("local",), cipher)
    conv = store.conversations.create(local.id, "chat", title="Top secret chat", link=("app", None))
    store.messages.record(conv.id, "user", "chat", shown="my secret message", said="my secret message")
    store.close()

    # Reopening without CLAUB_PRIVATE_KEY reads normal data, but refuses to read encrypted rows.
    locked = Store.open(home / "data" / "claub.sqlite3", cipher=None)
    try:
        assert locked.topics.by_agent("assistant").title == "assistant"
        assert locked.topics.machine_topic("local").title == "Local"
        with pytest.raises(LockedError):
            locked.conversations.get(conv.id)
        with pytest.raises(LockedError):
            locked.messages.shown_in(conv.id)
    finally:
        locked.close()


def test_all_private_tables_encrypted_on_disk_and_transparent_through_store(tmp_path: Path) -> None:
    home, store, layout, local, dev, _ = _setup_store(tmp_path)
    try:
        child = store.topics.create_child(local.id, "MedicalRecords", actor="user")
        child = store.topics.rename(child.id, "HealthVault", actor="user")
        assert child.title == "HealthVault"
        assert store.topics.find("HealthVault").id == child.id
        log_entries = store.topics.log(child.id)
        assert any(e["action"] == "rename" and e["before"] == "MedicalRecords" and e["after"] == "HealthVault"
                   for e in log_entries)

        # Conversations, background tasks, pinned links, title filter.
        conv = store.conversations.create(child.id, "chat", title="Doctor visit notes", link=("app", None))
        store.conversations.set_background(conv.id, [{"id": "b1", "description": "private bg job", "kind": "bash", "started_at": 1.0}])
        store.conversations.pin_link(conv.id, "https://example.com/chart", "Private Chart Link")
        assert store.conversations.get(conv.id).title == "Doctor visit notes"
        assert store.conversations.with_background() == [(conv.id, ({"id": "b1", "description": "private bg job", "kind": "bash", "started_at": 1.0},))]
        assert store.conversations.get(conv.id).pinned_links[0]["title"] == "Private Chart Link"
        found_page, _ = store.conversations.for_topic([child.id], scope="all", q="doctor visit")
        assert [c.id for c, _, _ in found_page] == [conv.id]

        # Messages: shown, said, summary, activity, secret, subagent.
        m1 = store.messages.record(
            conv.id, "user", "chat", shown="secretwordalpha shown", said="secretwordalpha said",
            summary="secret summary", activity='{"steps":["secret step"]}',
        )
        assert m1.shown == "secretwordalpha shown" and m1.said == "secretwordalpha said"
        assert m1.summary == "secret summary" and m1.activity == '{"steps":["secret step"]}'

        secret_json = json.dumps({"id": "sec1", "label": "bank", "reason": "login", "state": "pending", "expires_at": 9999999999})
        m_sec = store.messages.record(conv.id, "notice", "chat", shown="Need bank password", notice="secret", secret=secret_json)
        assert [m.id for m in store.messages.pending_secrets()] == [m_sec.id]
        assert store.messages.secret_state("sec1") == "pending"
        sr = SecretRequests(store, show=lambda *a, **k: None, identity=SecretIdentity.load(tmp_path))
        closed = sr._close(m_sec.id, "provided")
        assert closed is not None and json.loads(closed.secret)["state"] == "provided"
        assert store.messages.secret_state("sec1") == "provided"
        assert store.messages.pending_secrets() == []

        sub_json = json.dumps({"id": "sub1", "description": "private subagent", "status": "running"})
        m_sub = store.messages.record(conv.id, "notice", "chat", shown="Running sub", notice="subagent", subagent=sub_json)
        assert store.messages.subagent_card(conv.id, "sub1").id == m_sub.id
        assert [m.id for m in store.messages.subagent_cards(conv.id, status="running")] == [m_sub.id]
        store.messages.set_subagent(m_sub.id, json.dumps({"id": "sub1", "description": "private subagent", "status": "done"}), "Done sub")
        assert store.messages.subagent_cards(conv.id, status="running") == []
        assert [m.id for m in store.messages.subagent_cards(conv.id, status="done")] == [m_sub.id]

        # Turns, schedules, firings, reminders, continuations, notes.
        turn_id = store.turns.queue(conv.id, "chat")
        store.turns.end(turn_id, "failed", error="secret traceback detail")
        assert store.turns.get(turn_id)["error"] == "secret traceback detail"
        assert store.turns.for_conversation(conv.id)[0]["error"] == "secret traceback detail"

        sched = store.schedules.create(child.id, kind="once", prompt="secret schedule prompt", fire_at=time.time() + 3600)
        assert store.schedules.get(sched.id).prompt == "secret schedule prompt"
        fid = store.firings.start(lane="schedule", topic_id=child.id, schedule_id=sched.id,
                                  prompt="secret firing prompt", reason="secret reason")
        assert store.firings.get(fid).prompt == "secret firing prompt"
        assert store.firings.get(fid).reason == "secret reason"

        reach = ReachStore(store)
        rem = reach.create("local", conv.id, "secret reminder text", Step.BUBBLE, Step.NAG, True)
        assert reach.get(rem.id).text == "secret reminder text"

        cont, _ = store.continuations.set(conv.id, "secret continuation note", due_at=time.time() + 60)
        assert store.continuations.get(cont.id).message == "secret continuation note"

        note_dir = layout.folder_in(child.folder, "local")
        (note_dir / "memory").mkdir(parents=True, exist_ok=True)
        (note_dir / "memory" / "health.md").write_text("# Private Heading\n\nsecretwordbeta in private note\n")
        store.notes.sync(child.id, note_dir)

        # Also add a normal non-private message to confirm it stays plaintext and searchable on disk.
        pub_conv = store.conversations.create(dev.id, "chat", title="Public dev chat", link=("app", None))
        store.messages.record(pub_conv.id, "user", "chat", shown="publicwordgamma", said="publicwordgamma")

        # Raw SQLite verification: every private column starts with enc:v1: and zero plaintext in FTS!
        raw = sqlite3.connect(store.path)
        try:
            assert is_encrypted(raw.execute("SELECT title FROM topics WHERE id=?", (child.id,)).fetchone()[0])
            assert raw.execute("SELECT title FROM topics WHERE id=?", (local.id,)).fetchone()[0] == "Local"
            for row in raw.execute("SELECT before, after FROM topic_log WHERE topic_id=?", (child.id,)):
                if row[0] is not None:
                    assert is_encrypted(row[0])
                if row[1] is not None:
                    assert is_encrypted(row[1])
            crow = raw.execute("SELECT title, background, pinned_links FROM conversations WHERE id=?", (conv.id,)).fetchone()
            assert all(is_encrypted(v) for v in crow)
            mrow = raw.execute("SELECT shown, said, summary, activity FROM messages WHERE id=?", (m1.id,)).fetchone()
            assert all(is_encrypted(v) for v in mrow)
            assert is_encrypted(raw.execute("SELECT secret FROM messages WHERE id=?", (m_sec.id,)).fetchone()[0])
            assert is_encrypted(raw.execute("SELECT subagent FROM messages WHERE id=?", (m_sub.id,)).fetchone()[0])
            assert is_encrypted(raw.execute("SELECT error FROM turns WHERE id=?", (turn_id,)).fetchone()[0])
            assert is_encrypted(raw.execute("SELECT prompt FROM schedules WHERE id=?", (sched.id,)).fetchone()[0])
            frow = raw.execute("SELECT prompt, reason FROM firings WHERE id=?", (fid,)).fetchone()
            assert all(is_encrypted(v) for v in frow)
            assert is_encrypted(raw.execute("SELECT text FROM reminders WHERE id=?", (rem.id,)).fetchone()[0])
            assert is_encrypted(raw.execute("SELECT message FROM continuations WHERE id=?", (cont.id,)).fetchone()[0])
            nrow = raw.execute("SELECT heading, text FROM notes WHERE topic_id=?", (child.id,)).fetchone()
            assert all(is_encrypted(v) for v in nrow)

            # On-disk FTS5 has NO private words, only public words, and passes integrity-check.
            assert raw.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'secretwordalpha'").fetchall() == []
            assert raw.execute("SELECT rowid FROM notes_fts WHERE notes_fts MATCH 'secretwordbeta'").fetchall() == []
            assert len(raw.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'publicwordgamma'").fetchall()) == 1
            raw.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
            raw.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')")
        finally:
            raw.close()

        # In-memory private FTS5 search: private topic sees BOTH private & public; non-private sees only public.
        registry = ArchiveRegistry(store, lambda: ("local",))
        priv_arch = registry.for_conversation("local", conv.id)
        pub_arch = registry.for_conversation("dev", pub_conv.id)

        res_priv_msg = priv_arch.search("secretwordalpha")
        assert len(res_priv_msg.hits) == 1
        assert res_priv_msg.hits[0].conversation.title == "Doctor visit notes"
        assert res_priv_msg.hits[0].conversation.topic == "HealthVault"
        assert "«secretwordalpha»" in res_priv_msg.hits[0].snippet

        res_priv_note = priv_arch.search("secretwordbeta")
        assert len(res_priv_note.notes) == 1
        assert res_priv_note.notes[0].heading == "Private Heading"
        assert "«secretwordbeta»" in res_priv_note.notes[0].snippet

        res_priv_sees_pub = priv_arch.search("publicwordgamma")
        assert len(res_priv_sees_pub.hits) == 1

        assert pub_arch.search("secretwordalpha").hits == []
        assert pub_arch.search("secretwordbeta").notes == []
        assert len(pub_arch.search("publicwordgamma").hits) == 1

        # Deleting the private conversation removes its hits from in-memory search too.
        store.conversations.delete(conv.id)
        assert priv_arch.search("secretwordalpha").hits == []
    finally:
        store.close()


def test_migrate_existing_plaintext_private_rows_and_vacuum(tmp_path: Path) -> None:
    home, store, layout, local, dev, key = _setup_store(tmp_path, with_key=False)
    try:
        # Simulate pre-encryption data written in plaintext.
        child = store.topics.create_child(local.id, "LegacySecretTopic", actor="user")
        conv = store.conversations.create(child.id, "chat", title="LegacyPrivateTitle", link=("app", None))
        store.messages.record(conv.id, "user", "chat", shown="legacyuniqueplaintext99", said="legacyuniqueplaintext99")
        store.schedules.create(child.id, kind="once", prompt="legacyscheduleprompt99", fire_at=time.time() + 3600)
        note_dir = layout.folder_in(child.folder, "local")
        (note_dir / "memory").mkdir(parents=True, exist_ok=True)
        (note_dir / "memory" / "old.md").write_text("# OldHeading99\n\nlegacynotetext99\n")
        store.notes.sync(child.id, note_dir)

        pub_conv = store.conversations.create(dev.id, "chat", title="OrdinaryChat", link=("app", None))
        store.messages.record(pub_conv.id, "user", "chat", shown="ordinarypublictext99", said="ordinarypublictext99")

        # Confirm plaintext exists in raw DB/WAL bytes before migration.
        wal = Path(str(store.path) + "-wal")
        pre_bytes = store.path.read_bytes() + (wal.read_bytes() if wal.exists() else b"")
        assert b"legacyuniqueplaintext99" in pre_bytes

        # Enable encryption and migrate existing rows.
        cipher = PrivateCipher(key)
        store.configure_privacy(("local",), cipher)
        updated = store.migrate_private_data()
        assert updated > 0
        # Idempotent on second call.
        assert store.migrate_private_data() == 0

        # Raw database file + WAL contain ZERO plaintext of the private records after VACUUM!
        raw_bytes = store.path.read_bytes()
        wal = Path(str(store.path) + "-wal")
        if wal.exists():
            raw_bytes += wal.read_bytes()
        for needle in (b"LegacySecretTopic", b"LegacyPrivateTitle", b"legacyuniqueplaintext99",
                       b"legacyscheduleprompt99", b"OldHeading99", b"legacynotetext99"):
            assert needle not in raw_bytes, f"{needle!r} leaked into SQLite file after migration"
        # Public records remain plaintext.
        assert b"ordinarypublictext99" in raw_bytes

        # On-disk FTS5 is clean and passes integrity-check.
        raw = sqlite3.connect(store.path)
        try:
            assert raw.execute("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'legacyuniqueplaintext99'").fetchall() == []
            assert raw.execute("SELECT rowid FROM notes_fts WHERE notes_fts MATCH 'legacynotetext99'").fetchall() == []
            raw.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
            raw.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')")
        finally:
            raw.close()

        # Everything reads back and searches transparently via Store + ArchiveRegistry.
        assert store.topics.get(child.id).title == "LegacySecretTopic"
        assert store.conversations.get(conv.id).title == "LegacyPrivateTitle"
        assert store.messages.shown_in(conv.id)[0].shown == "legacyuniqueplaintext99"
        registry = ArchiveRegistry(store, lambda: ("local",))
        priv_arch = registry.for_conversation("local", conv.id)
        assert len(priv_arch.search("legacyuniqueplaintext99").hits) == 1
        assert len(priv_arch.search("legacynotetext99").notes) == 1
    finally:
        store.close()


def test_instance_build_refuses_private_machine_without_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_assistant import instance

    home = tmp_path / "claub"
    (home / "config").mkdir(parents=True)
    (home / "config" / "claub.yaml").write_text(
        "version: 1\n"
        "app:\n  enabled: true\n  auth: local\n  bind: 127.0.0.1\n  url: http://127.0.0.1:9420\n  push: false\n"
        "machines:\n  local:\n    host: local\n    private: true\n"
    )
    monkeypatch.setenv("CLAUB_HOME", str(home))
    monkeypatch.delenv("CLAUB_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(instance, "require_auth", lambda config: None)
    with pytest.raises(SystemExit) as exc:
        instance.build()
    assert exc.value.code == 2
