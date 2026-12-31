"""Messages, attachments, turns and notes on the store."""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_assistant.store import Store
from tests.fakes import make_topics


@pytest.fixture
def conv(store: Store, tmp_path: Path) -> str:
    make_topics(store, tmp_path, ("main", "coach"))
    return store.conversations.create(store.topics.id_of("main"), "chat").id


def test_a_message_draws_its_seq_from_the_change_sequence(store: Store, conv: str) -> None:
    before = store.next_seq("turn")
    m = store.messages.record(conv, "user", "chat", shown="hi", said="hi\n\n[attachments]")
    assert m.seq == before + 1 and store.last_seq() == m.seq + 1  # then its conversation's stamp
    assert (m.shown, m.said, m.role, m.kind) == ("hi", "hi\n\n[attachments]", "user", "chat")
    assert store.conversations.get(conv).updated_at == m.at


def test_a_message_needs_some_text_a_known_role_and_conversation(store: Store, conv: str) -> None:
    before = store.last_seq()
    with pytest.raises(ValueError):
        store.messages.record(conv, "user", "chat")
    with pytest.raises(ValueError):
        store.messages.record(conv, "assistant", "chat", said="x")
    with pytest.raises(KeyError):
        store.messages.record("c_missing", "user", "chat", said="x")
    assert store.last_seq() == before


def test_attachments_are_claimed_with_the_message_or_roll_it_back(store: Store, conv: str) -> None:
    store.messages.add_attachment("f_1", "a.png", "image/png", 3, "/files/f_1/a.png")
    m = store.messages.record(conv, "user", "chat", shown="look", attachments=["f_1"])
    assert [a.id for a in m.attachments] == ["f_1"]
    assert store.messages.attachment("f_1", unclaimed=True) is None
    seq = store.last_seq()
    with pytest.raises(KeyError):
        store.messages.record(conv, "user", "chat", shown="again", attachments=["f_1"])
    assert store.last_seq() == seq and len(store.messages.list_for_client(conv)) == 1


def test_show_adds_the_shown_text_to_a_turns_reply_with_a_new_seq(store: Store, conv: str) -> None:
    reply = store.messages.record(conv, "agent", "chat", said="Looking.\n\nreply [FILE:/x]")
    assert store.messages.list_for_client(conv) == []
    notice = store.messages.record(conv, "notice", "chat", shown="activity", notice="activity")
    store.messages.add_attachment("f_2", "x", "text/plain", 1, "/f/x")
    shown = store.messages.show(reply.id, "reply", attachments=["f_2"], reminder_id="r_1")
    assert shown.id == reply.id and shown.seq > notice.seq
    assert (shown.shown, shown.said, shown.reminder_id) == ("reply", reply.said, "r_1")
    assert [m.shown for m in store.messages.list_for_client(conv)] == ["activity", "reply"]
    assert store.messages.last_shown(conv).id == reply.id
    assert [m.id for m in store.messages.list_for_client(conv, after_seq=notice.seq)] == [reply.id]


def test_said_in_skips_what_was_only_shown(store: Store, conv: str) -> None:
    store.messages.record(conv, "user", "chat", said="question", at=1.0)
    store.messages.record(conv, "notice", "chat", shown="failed", at=2.0, notice="failure")
    store.messages.record(conv, "agent", "chat", said="answer", at=3.0)
    assert [m.said for m in store.messages.said_in(conv)] == ["question", "answer"]


def test_search_reads_said_by_topic_and_demotes_wake_ups(store: Store, conv: str) -> None:
    main = store.topics.id_of("main")
    wake = store.conversations.create(main, "schedule").id
    tidy = store.conversations.create(main, "memory").id
    other = store.conversations.create(store.topics.id_of("coach"), "chat").id
    store.messages.record(wake, "user", "schedule", said="lisbon flights")
    store.messages.record(conv, "user", "chat", said="lisbon trip", shown="lisbon")
    store.messages.record(conv, "notice", "chat", shown="lisbon notice", notice="note")
    store.messages.record(tidy, "agent", "memory", said="lisbon noted")
    store.messages.record(other, "user", "chat", said="lisbon too")
    hits = store.messages.search(
        main, '"lisbon"', scan=10, exclude_origins=("memory",), demote_origins=("schedule", "heartbeat"),
    )
    assert [h.message.conversation_id for h in hits] == [conv, wake]
    assert "«lisbon»" in hits[0].snippet
    assert len(store.messages.search(None, '"lisbon"', scan=10)) == 4


def test_turns_are_logged(store: Store, conv: str) -> None:
    turn = store.turns.queue(conv, "chat")
    assert store.turns.get(turn)["state"] == "queued"
    store.turns.start(turn)
    store.turns.end(turn, "failed", "Agent stalled")
    row = store.turns.get(turn)
    assert (row["state"], row["error"], row["generation"]) == ("failed", "Agent stalled", 0)
    assert row["started_at"] is not None and row["ended_at"] >= row["started_at"]
    with pytest.raises(ValueError):
        store.turns.end(turn, "running")


# --- Notes ---


def _notes(workspace: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = workspace / "memory" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_notes_are_indexed_by_topic_and_path(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path, ("main", "coach"))
    main, coach = store.topics.id_of("main"), store.topics.id_of("coach")
    _notes(tmp_path / "main", {"profile.md": "# Home\nLives in Boston.\n"})
    _notes(tmp_path / "coach", {"profile.md": "# Home\nLives in Lisbon.\n"})
    store.notes.sync(main, tmp_path / "main")
    store.notes.sync(coach, tmp_path / "coach")
    assert [(n.path, n.heading) for n in store.notes.search(main, '"boston"')] == [("memory/profile.md", "Home")]
    assert store.notes.search(main, '"lisbon"') == []
    assert store.notes.paths(coach) == ["memory/profile.md"]


def test_notes_follow_their_files(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path, ("main",))
    main = store.topics.id_of("main")
    workspace = tmp_path / "main"
    _notes(workspace, {"a.md": "alpha", "b.md": "beta"})
    store.notes.sync(main, workspace)
    (workspace / "memory" / "a.md").write_text("gamma, longer now")
    (workspace / "memory" / "b.md").unlink()
    store.notes.sync(main, workspace)
    assert store.notes.paths(main) == ["memory/a.md"]
    assert store.notes.search(main, '"alpha"') == [] and store.notes.search(main, '"beta"') == []
    assert len(store.notes.search(main, '"gamma"')) == 1


def test_a_new_database_rebuilds_the_index_from_the_files(tmp_path: Path) -> None:
    """The index has nothing to migrate: the first sync reads every note file."""
    workspace = tmp_path / "main"
    _notes(workspace, {"x.md": "# Plans\nmove to Porto"})
    store = Store.open(tmp_path / "claub.sqlite3")
    try:
        make_topics(store, tmp_path, ("main",))
        store.notes.sync(store.topics.id_of("main"), workspace)
        assert [n.heading for n in store.notes.search(store.topics.id_of("main"), '"porto"')] == ["Plans"]
    finally:
        store.close()


def test_a_notice_says_its_kind_and_nothing_reads_it_from_the_text(store: Store, conv: str) -> None:
    # Text that looks like a failure or like Discord subtext is whatever kind its writer says.
    assert store.messages.record(conv, "notice", "chat", shown="Agent stalled: x", notice="note").notice == "note"
    assert store.messages.record(conv, "notice", "chat", shown="-# small", notice="note").notice == "note"
    with pytest.raises(ValueError):
        store.messages.record(conv, "notice", "chat", shown="no kind")
    with pytest.raises(ValueError):
        store.messages.record(conv, "agent", "chat", shown="not a notice", notice="note")
    with pytest.raises(ValueError):
        store.messages.record(conv, "notice", "chat", shown="x", notice="whatever")


def test_compaction_behind_chat_and_steer_receipt(store: Store, conv: str) -> None:
    chat = store.turns.queue(conv, "chat")
    store.turns.start(chat)
    compact = store.turns.queue(conv, "compact")
    facts = store.conversations.facts([conv])[conv]
    assert facts.turn_id == chat and facts.compaction == "queued"
    m = store.messages.record(conv, "user", "chat", shown="adjust")
    receipt = store.messages.taken(m.id, accepted_only=True)
    assert receipt.accepted_at and receipt.taken_at is None
    store.turns.end(chat, "replied")
    store.turns.start(compact)
    assert store.conversations.facts([conv])[conv].compaction == "running"
    store.turns.end(compact, "dropped")
    assert store.conversations.facts([conv])[conv].compaction is None
