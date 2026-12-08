"""Conversations and their connector links."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from claude_assistant.store import LinkConflict, Store
from tests.fakes import make_topics


@pytest.fixture
def topic(store: Store, tmp_path: Path) -> str:
    make_topics(store, tmp_path, ("main",))
    return store.topics.id_of("main")


def test_create_assigns_a_core_id(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    assert conversation.id.startswith("c_") and len(conversation.id) == 28
    assert (conversation.topic_id, conversation.origin, conversation.generation) == (topic, "chat", 0)
    assert conversation.title is None and not conversation.hidden and conversation.state == "idle"
    assert store.conversations.get(conversation.id) == conversation
    assert store.conversations.links(conversation.id) == {}


def test_a_conversation_keeps_its_start_dir(store: Store, topic: str) -> None:
    assert store.conversations.create(topic, "chat").start_dir is None
    conversation = store.conversations.create(topic, "chat", start_dir="/srv/repo")
    assert conversation.start_dir == "/srv/repo"
    assert store.conversations.get(conversation.id).start_dir == "/srv/repo"


def test_memory_conversations_are_hidden(store: Store, topic: str) -> None:
    assert store.conversations.create(topic, "memory").hidden


def test_unknown_origin_is_refused(store: Store, topic: str) -> None:
    with pytest.raises(ValueError):
        store.conversations.create(topic, "nonsense")


def test_create_with_a_link(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat", link=("discord", "123"))
    assert store.conversations.by_link("discord", "123") == conversation
    assert store.conversations.external_id(conversation.id, "discord") == "123"
    assert store.conversations.external_id(conversation.id, "app") is None
    assert store.conversations.by_link("app", "123") is None


def test_link_later_and_repeat(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "schedule")
    store.conversations.link(conversation.id, "discord", 555)
    store.conversations.link(conversation.id, "discord", "555")  # a repeat is a no-op
    store.conversations.link(conversation.id, "app", "app-1")
    assert store.conversations.links(conversation.id) == {"discord": "555", "app": "app-1"}


def test_link_conflicts(store: Store, topic: str) -> None:
    first = store.conversations.create(topic, "chat", link=("discord", "1"))
    second = store.conversations.create(topic, "chat")
    with pytest.raises(LinkConflict):
        store.conversations.link(second.id, "discord", "1")
    with pytest.raises(LinkConflict):
        store.conversations.link(first.id, "discord", "2")
    assert store.conversations.links(second.id) == {}


def test_a_failed_link_rolls_back_the_create(store: Store, topic: str) -> None:
    store.conversations.create(topic, "chat", link=("discord", "1"))
    with pytest.raises(LinkConflict):
        store.conversations.create(topic, "chat", link=("discord", "1"))
    assert store.conversations.count() == 1


def test_get_or_create_by_link(store: Store, topic: str) -> None:
    made = store.conversations.get_or_create_by_link("discord", "9", topic_id=topic, origin="chat")
    again = store.conversations.get_or_create_by_link("discord", "9", topic_id=topic, origin="voice")
    assert again == made and made.origin == "chat"
    assert store.conversations.count() == 1


def test_racing_get_or_create_makes_one_conversation_and_one_link(tmp_path: Path, topic: str, store: Store) -> None:
    """Review focus 2, at the store: many threads asking for one brand-new thread's conversation."""
    barrier = threading.Barrier(8)
    got: list[str] = []

    def ask() -> None:
        barrier.wait()
        got.append(store.conversations.get_or_create_by_link("discord", "777", topic_id=topic, origin="chat").id)

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(set(got)) == 1 and len(got) == 8
    assert store.conversations.count() == 1
    assert store.db.one("SELECT COUNT(*) FROM connector_links")[0] == 1


def test_titles(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat", title="Draft", title_provisional=True)
    assert store.conversations.get(conversation.id).title_provisional
    store.conversations.set_title(conversation.id, "Real title")
    store.conversations.set_title(conversation.id, "Late provisional", provisional=True)
    got = store.conversations.get(conversation.id)
    assert (got.title, got.title_provisional) == ("Real title", False)


def test_a_provisional_title_fills_an_untitled_conversation(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    store.conversations.set_title(conversation.id, "Draft", provisional=True)
    got = store.conversations.get(conversation.id)
    assert (got.title, got.title_provisional) == ("Draft", True)


def test_touch_and_generation(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    store.conversations.touch(conversation.id, context_pct=42.0, model="claude-opus-5-5", at=1000.0)
    store.conversations.touch(conversation.id, at=1001.0)
    got = store.conversations.get(conversation.id)
    assert (got.context_pct, got.model, got.last_turn_at) == (42.0, "claude-opus-5-5", 1001.0)
    assert store.conversations.bump_generation(conversation.id) == 1
    got = store.conversations.get(conversation.id)
    assert got.generation == store.conversations.generation(conversation.id) == 1
    assert got.context_pct is None and got.model == "claude-opus-5-5"  # /clear keeps the model
    with pytest.raises(KeyError):
        store.conversations.bump_generation("c_missing")


def test_a_new_model_restamps_the_conversation(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    before = store.conversations.get(conversation.id).seq
    store.conversations.touch(conversation.id, model="claude-sonnet-5-5")
    assert store.conversations.get(conversation.id).seq > before


def test_model_override(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    store.conversations.set_model_override(conversation.id, "opus")
    assert store.conversations.get(conversation.id).model_override == "opus"
    store.conversations.set_model_override(conversation.id, None)
    assert store.conversations.get(conversation.id).model_override is None


def test_voice_model_override_is_apart_from_the_model(store: Store, topic: str) -> None:
    conversation = store.conversations.create(topic, "chat")
    assert conversation.voice_model_override is None
    store.conversations.set_voice_model_override(conversation.id, "sonnet")
    got = store.conversations.get(conversation.id)
    assert (got.voice_model_override, got.model_override) == ("sonnet", None)
    store.conversations.set_voice_model_override(conversation.id, None)
    assert store.conversations.get(conversation.id).voice_model_override is None


def test_a_conversation_needs_its_topic(store: Store, topic: str) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.conversations.create("t_missing", "chat")


def test_conversations_survive_a_reopen(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    first = Store.open(path)
    make_topics(first, tmp_path, ("main",))
    made = first.conversations.create(first.topics.id_of("main"), "chat", link=("discord", "5"))
    first.close()
    second = Store.open(path)
    try:
        assert second.conversations.by_link("discord", "5") == made
    finally:
        second.close()


def test_batched_reads_match_the_single_ones(store: Store, topic: str) -> None:
    """``get_many``, ``shown_many`` and ``links_many`` read many conversations in a query each, as ``get``,
    ``shown`` and ``links`` read one."""
    app = store.conversations.create(topic, "chat", link=("app", None)).id
    both = store.conversations.create(topic, "chat", link=("discord", "42")).id
    store.conversations.link(both, "app", both)
    plain = store.conversations.create(topic, "chat").id
    hidden = store.conversations.create(topic, "memory", link=("app", None)).id
    ids = [app, both, plain, hidden, "c_missing", app]
    assert store.conversations.get_many(ids) == {i: store.conversations.get(i) for i in ids if i != "c_missing"}
    assert store.conversations.shown_many(ids) == {
        i: store.conversations.shown(i) for i in ids if store.conversations.shown(i) is not None}
    assert set(store.conversations.shown_many(ids)) == {app, both}
    links = store.conversations.links_many(ids)
    assert links == {i: store.conversations.links(i) for i in ids}
    assert list(links[both]) == list(store.conversations.links(both)) == ["discord", "app"]
    assert links["c_missing"] == {} and store.conversations.get_many([]) == {}
