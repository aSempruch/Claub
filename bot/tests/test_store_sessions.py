"""Sessions on the store, and the start of an instance."""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_assistant.store import Store
from tests.fakes import make_topics


@pytest.fixture
def conversation(store: Store, tmp_path: Path) -> str:
    make_topics(store, tmp_path, ("main",))
    return store.conversations.create(store.topics.id_of("main"), "chat").id


def test_no_session_until_one_is_set(store: Store, conversation: str) -> None:
    assert store.sessions.current(conversation) is None
    assert store.sessions.current_id(conversation) is None


def test_set_and_replace(store: Store, conversation: str) -> None:
    store.sessions.set(conversation, "s1", "/claub/workspaces/main")
    first = store.sessions.current(conversation)
    assert (first.session_id, first.generation, first.cwd) == ("s1", 0, "/claub/workspaces/main")
    store.sessions.set(conversation, "s1")
    again = store.sessions.current(conversation)
    assert again.created_at == first.created_at and again.cwd == "/claub/workspaces/main"
    store.sessions.set(conversation, "s2")
    assert store.sessions.current_id(conversation) == "s2"


def test_clear_drops_the_current_session(store: Store, conversation: str) -> None:
    store.sessions.set(conversation, "s1")
    store.sessions.clear(conversation)
    assert store.sessions.current(conversation) is None


def test_a_new_generation_starts_without_a_session_and_keeps_the_old_one(store: Store, conversation: str) -> None:
    store.sessions.set(conversation, "s1")
    store.conversations.bump_generation(conversation)
    assert store.sessions.current(conversation) is None
    assert store.db.one("SELECT session_id FROM sessions WHERE generation=0")[0] == "s1"
    store.sessions.set(conversation, "s2")
    assert store.sessions.current(conversation).generation == 1


def test_a_turn_from_before_a_clear_records_in_its_own_generation(store: Store, conversation: str) -> None:
    store.conversations.bump_generation(conversation)
    store.sessions.set(conversation, "old-turn", generation=0)
    assert store.sessions.current(conversation) is None


def test_set_for_a_missing_conversation(store: Store) -> None:
    with pytest.raises(KeyError):
        store.sessions.set("c_missing", "s")


def test_a_crash_after_creating_a_conversation_leaves_it_without_a_session(tmp_path: Path) -> None:
    """Review focus 1: the conversation exists, there is no placeholder, and the next turn starts fresh."""
    path = tmp_path / "claub.sqlite3"
    first = Store.open(path)
    make_topics(first, tmp_path, ("main",))
    made = first.conversations.create(first.topics.id_of("main"), "schedule")
    first.db.close()  # the process dies before the turn reports its session id
    second = Store.open(path)
    try:
        assert second.conversations.get(made.id) == made
        assert second.sessions.current(made.id) is None
    finally:
        second.close()


def test_startup_of_a_new_instance_makes_an_empty_database(tmp_path: Path) -> None:
    from claude_assistant.instance import open_instance
    store, _layout = open_instance(tmp_path)
    try:
        assert store.db.schema_version == 26 and store.conversations.count() == 0
        assert {t.agent for t in store.topics.all()} == {None}
    finally:
        store.close()


def test_startup_refuses_a_database_it_cannot_open(tmp_path: Path) -> None:
    from claude_assistant.instance import StartupRefused, open_instance
    data = tmp_path / "data"
    data.mkdir()
    (data / "claub.sqlite3").write_bytes(b"not a database" * 500)
    with pytest.raises(StartupRefused, match="cannot open"):
        open_instance(tmp_path)
