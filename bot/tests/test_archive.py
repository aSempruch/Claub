"""Each agent's memory view (archive.py) over the store's messages and notes.

Ported from the per-agent archive file's tests: the same searches and
listings, now over what the store holds. Conversations are named by a label
here; a label of digits is a conversation in that Discord thread.
"""
import os
from pathlib import Path

import pytest

from claude_assistant.archive import ArchiveRegistry, ConversationArchive, query_terms
from claude_assistant.store import Store
from tests.fakes import Said, make_topics


class Recorder(Said):
    """``Said`` called directly: ``record(label, kind, role, text, at)``."""

    def __call__(self, label: str, kind: str, role: str, text: str, at: float) -> None:
        self.record(label, kind, role, text, at=at)


@pytest.fixture
def archive(store: Store, tmp_path: Path) -> ConversationArchive:
    make_topics(store, tmp_path, ("main", "journalist"), channels={"main": "1", "journalist": "2"})
    return ArchiveRegistry(store).get("main")


@pytest.fixture
def record(store: Store, archive) -> Recorder:
    return Recorder(store)


def _chat(record: Recorder, conv: str, user: str, reply: str, at: float, kind: str = "chat") -> None:
    record(conv, kind, "user", user, at)
    record(conv, kind, "assistant", reply, at + 1)


def test_search_finds_stemmed_words_and_returns_one_hit_per_conversation(archive, record) -> None:
    _chat(record, "111", "I went running in Kyoto", "Kyoto runs are lovely", at=1000)
    _chat(record, "111", "More about kyoto", "Sure", at=2000)
    _chat(record, "222", "Plan a run in Osaka", "Osaka it is", at=3000)

    result = archive.search("run")

    assert {h.conversation.id for h in result.hits} == {record.ids["111"], record.ids["222"]}
    assert not result.broadened
    assert all("«" in h.snippet for h in result.hits)


def test_search_requires_every_word_before_falling_back_to_any(archive, record) -> None:
    _chat(record, "111", "Kyoto temples", "ok", at=1000)
    _chat(record, "222", "Osaka food", "ok", at=2000)

    both = archive.search("kyoto temples")
    assert [h.conversation.id for h in both.hits] == [record.ids["111"]] and not both.broadened

    either = archive.search("kyoto food")
    assert {h.conversation.id for h in either.hits} == {record.ids["111"], record.ids["222"]} and either.broadened


def test_search_ranks_claubs_own_wakeups_below_conversations_with_people(archive, record) -> None:
    _chat(record, "sched", "Weekly deals scan: deals deals deals", "deals found", at=1000, kind="schedule")
    _chat(record, "333", "any deals on headphones?", "one", at=2000)

    hits = archive.search("deals").hits

    assert [h.conversation.id for h in hits] == [record.ids["333"], record.ids["sched"]]


def test_quick_questions_are_recorded_and_rank_like_chat(archive, record) -> None:
    _chat(record, "sched", "Weekly deals scan: deals deals deals", "deals found", at=1000, kind="schedule")
    _chat(record, "quick", "any deals on headphones?", "one", at=2000, kind="quick")

    hits = archive.search("deals").hits

    assert [h.conversation.id for h in hits] == [record.ids["quick"], record.ids["sched"]]
    assert hits[0].conversation.kind == "quick"
    # Talk with people, so it counts towards a memory tidy-up like a chat does.
    assert archive.chars_since(0) > 0


def test_memory_tidy_ups_are_hidden_from_search_and_listings(archive, record) -> None:
    _chat(record, "tidy", "tidy your notes about kyoto", "updated kyoto note", at=1000, kind="memory")
    _chat(record, "111", "nothing here", "ok", at=2000)

    assert archive.search("kyoto").hits == []
    assert [c.id for c in archive.recent()] == [record.ids["111"]]
    assert [c.id for c in archive.conversations_since(0)] == [record.ids["111"]]
    assert archive.last_tidy_at() == 1000
    assert archive.chars_since(0) == len("nothing here") + len("ok")
    _chat(record, "s", "scan", "found", at=3000, kind="schedule")
    assert archive.chars_since(0) == len("nothing here") + len("ok")


def test_search_date_bounds(archive, record) -> None:
    _chat(record, "111", "kyoto early", "ok", at=1000)
    _chat(record, "222", "kyoto late", "ok", at=5000)

    assert [h.conversation.id for h in archive.search("kyoto", after=4000).hits] == [record.ids["222"]]
    assert [h.conversation.id for h in archive.search("kyoto", before=4000).hits] == [record.ids["111"]]


def test_search_limit(archive, record) -> None:
    for i in range(8):
        _chat(record, str(100 + i), f"kyoto {i}", "ok", at=1000 + i)
    assert len(archive.search("kyoto", limit=3).hits) == 3


@pytest.mark.parametrize("query", ['kyoto(', '"unbalanced', 'NEAR(a b)', 'a* OR -b', "can't ^ stop", ""])
def test_search_never_passes_query_syntax_to_sqlite(archive, record, query: str) -> None:
    _chat(record, "111", "can't stop kyoto", "ok", at=1000)
    archive.search(query)  # must not raise


def test_query_terms_keeps_phrases_and_drops_operators() -> None:
    assert query_terms('"red bike" AND blue OR NOT green*') == ["red bike", "blue", "green"]


def test_a_conversation_is_found_by_its_id_or_its_thread(archive, record) -> None:
    _chat(record, "999", "kyoto", "ok", at=1000)
    c = archive.conversation(record.ids["999"])
    assert c is not None and c.thread_id == "999" and c.message_count == 2
    assert archive.conversation("999") == c  # older notes and replies name the thread
    assert c.started_at == 1000 and c.updated_at == 1001


def test_titles_previews_and_conversations_without_a_thread(archive, record, store) -> None:
    record("sched", "schedule", "assistant", "reply first", 1000)
    record("sched", "schedule", "user", "the prompt", 1001)
    store.conversations.set_title(record.ids["sched"], "Deal scan")

    c = archive.conversation(record.ids["sched"])
    assert c.title == "Deal scan" and c.preview == "the prompt" and c.thread_id is None


def test_what_was_only_shown_is_not_memory(archive, store) -> None:
    """Notices and reach messages have no said text: memory never lists or finds them."""
    conv = store.conversations.create(store.topics.id_of("main"), "reminder").id
    store.messages.record(conv, "agent", "reminder", shown="kyoto reminder")
    assert archive.conversation(conv) is None and archive.search("kyoto").hits == []
    assert archive.messages(conv) == []


def test_messages_are_said_text_with_the_memory_tools_roles(archive, record) -> None:
    _chat(record, "111", "question", "answer", at=1000)
    assert [(m.role, m.text) for m in archive.messages(record.ids["111"])] == [
        ("user", "question"), ("assistant", "answer"),
    ]


def test_last_message_at_counts_everything(archive, record) -> None:
    assert archive.last_message_at() is None
    _chat(record, "tidy", "tidy", "done", at=5000, kind="memory")
    assert archive.last_message_at() == 5001


def test_notes_are_indexed_by_section_and_follow_file_changes(archive, store, tmp_path: Path) -> None:
    layout = make_topics(store, tmp_path, ("main",))
    workspace = layout.agent_dir("main")
    (workspace / "memory" / "trips").mkdir(parents=True)
    note = workspace / "memory" / "trips" / "japan.md"
    note.write_text("# Japan\n\n## Kyoto\nStay near Gion.\n\n## Osaka\nEat okonomiyaki.\n")
    (workspace / "memory" / "outside.md").symlink_to(tmp_path / "secret.md")
    (tmp_path / "secret.md").write_text("kyoto secret")

    ArchiveRegistry(store).sync_notes(layout)
    hits = archive.search("gion").notes
    assert [(n.path, n.heading) for n in hits] == [("memory/trips/japan.md", "Kyoto")]
    assert archive.search("secret").notes == []

    note.write_text("## Kyoto\nStay near the station.\n")
    os.utime(note, ns=(1, 1))  # a different mtime even within one clock tick
    ArchiveRegistry(store).sync_notes(layout)
    assert archive.search("gion").notes == []
    assert archive.search("station").notes

    note.unlink()
    ArchiveRegistry(store).sync_notes(layout)
    assert archive.search("station").notes == []


def test_registry_keeps_agents_apart(store: Store, archive) -> None:
    registry = ArchiveRegistry(store)
    Recorder(store)("111", "chat", "user", "kyoto", 1000)
    assert registry.get("journalist").search("kyoto").hits == []
    assert len(registry.get("main").search("kyoto").hits) == 1
    with pytest.raises(ValueError):
        registry.get("../main")
    with pytest.raises(KeyError):
        registry.get("nobody")
    registry.close()


def test_another_agents_history_changes_only_the_order_of_a_search(store: Store, archive, record) -> None:
    """SF11, accepted: one shared FTS index ranks with every topic's statistics (bm25's IDF).

    Before 2026-11-14 each agent had its own index. Now another agent's
    history can reorder an agent's hits, never add or remove one: every
    query is limited to the agent's own topic.
    """
    _chat(record, "111", "the kyoto lantern festival", "ok", at=1000)
    _chat(record, "222", "a lantern for the porch", "ok", at=2000)
    _chat(record, "333", "kyoto again", "ok", at=3000)
    alone = {h.conversation.id for h in archive.search("kyoto lantern").hits}
    journalist = Said(store, "journalist")
    for n in range(40):  # a big history full of one of the words
        journalist.record(f"9{n}", "chat", "user", f"lantern story {n}", at=5000 + n)
    beside = archive.search("kyoto lantern")
    assert {h.conversation.id for h in beside.hits} == alone == {record.ids["111"]}
    either = {h.conversation.id for h in archive.search("kyoto porch").hits}
    assert either == {record.ids["111"], record.ids["222"], record.ids["333"]}
    assert {h.conversation.id for h in archive.search("lantern", limit=50).hits} == {record.ids["111"], record.ids["222"]}


def test_sync_notes_reads_the_tree_once_and_reaches_every_topics_folder(store: Store, tmp_path: Path,
                                                                       monkeypatch) -> None:
    """Each topic's folder as ``Layout.folder_path`` has it (a machine's beside the workspace), from one read of
    the tree: no per-topic ``agent_of`` or chain walk."""
    layout = make_topics(store, tmp_path, ("main", "journalist"))
    child = store.topics.create_child(store.topics.id_of("main"), "Trips", actor="test")
    machine = store.topics.ensure_machine("box", "Box", actor="test")
    below = store.topics.create_child(machine.id, "Deploys", actor="test")
    topics = [store.topics.id_of("main"), child.id, store.topics.id_of("journalist"), machine.id, below.id]
    folders = {tid: layout.folder_path(tid) for tid in topics}
    for tid, folder in folders.items():
        (folder / "memory").mkdir(parents=True, exist_ok=True)
        (folder / "memory" / "index.md").write_text(f"## Marker\nmarker{tid[-6:].lower()}\n")
    seen: dict[str, Path] = {}
    monkeypatch.setattr(store.notes, "sync", lambda tid, folder: seen.__setitem__(tid, folder))
    monkeypatch.setattr(store.topics, "agent_of", lambda tid: pytest.fail("agent_of per topic"))
    monkeypatch.setattr(type(layout), "folder_path", lambda self, tid: pytest.fail("folder_path per topic"))
    ArchiveRegistry(store).sync_notes(layout)
    assert seen == folders
    seen.clear()
    ArchiveRegistry(store).sync_notes(layout, ["main"])
    assert set(seen) == {store.topics.id_of("main"), child.id}


def test_recent_pages_by_the_last_thing_said_and_describes_only_its_page(store: Store, archive, record) -> None:
    """``recent`` orders by rank, open before closed, then the last thing said (not the conversation's last
    activity), and computes the counts and previews of the rows it returns only."""
    for i in range(12):
        _chat(record, f"c{i}", f"question {i}", f"answer {i}", at=1000 + 10 * (i * 7 % 12))
    record("c3", "chat", "assistant", "late reply", 5000)
    # Activity without anything said (a turn, a shown-only message) does not move a conversation up.
    store.db.execute("UPDATE conversations SET last_activity_at=99999 WHERE id=?", (record.ids["c0"],))
    store.messages.record(record.ids["c1"], "notice", "chat", shown="Agent stalled", notice="failure", at=99999)
    everything = archive.recent(limit=100)
    assert [c.updated_at for c in everything] == sorted((c.updated_at for c in everything), reverse=True)
    assert everything[0].id == record.ids["c3"] and everything[0].message_count == 3
    assert everything[0].preview == "question 3" and everything[0].started_at == 1000 + 10 * (3 * 7 % 12)

    statements: list[str] = []
    store.db._conn.set_trace_callback(statements.append)
    try:
        page = archive.recent(limit=4)
    finally:
        store.db._conn.set_trace_callback(None)
    assert page == everything[:4]
    described = [s for s in statements if "count(*)" in s]
    assert len(described) == 1 and "c.id IN (" in described[0]  # the page's ids, not every conversation
