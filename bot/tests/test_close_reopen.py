"""Closing and reopening a topic (review S2): what closing did is recorded, so reopening undoes exactly that."""
from __future__ import annotations

from pathlib import Path

import pytest

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.reach import ReachStore, Step
from claude_assistant.store import Store
from tests.fakes import _fake_build, make_topics


@pytest.fixture
def tree(store: Store, tmp_path: Path):
    make_topics(store, tmp_path)
    main = store.topics.id_of("main")
    trips = store.topics.create_child(main, "Trips", actor="test")
    japan = store.topics.create_child(trips.id, "Japan", actor="test")
    return main, trips, japan


def _schedule(store: Store, sid: str, topic_id: str, state: str = "active") -> None:
    store.db.execute(
        "INSERT INTO schedules(id, topic_id, kind, cron, prompt, state, next_fire_at, fire_at, created_at, updated_at)"
        " VALUES (?, ?, 'cron', '0 9 * * *', 'p', ?, 1, 1, 0, 0)", (sid, topic_id, state))


def test_closing_keeps_its_marks_apart_from_direct_ones_and_reopen_restores_exactly_those(store: Store, tree) -> None:
    main, trips, japan = tree
    in_japan = store.conversations.create(japan.id, "chat", link=("app", None)).id
    _schedule(store, "aaaaaa", japan.id)
    _schedule(store, "bbbbbb", trips.id, state="paused")  # paused directly, before the close
    reach = ReachStore(store)
    reminder = reach.create("main", in_japan, "pack", Step.BUBBLE, Step.NAG, True)
    store.topics.close(trips.id, actor="admin")

    conversation = store.conversations.get(in_japan)
    assert conversation.closed_by == f"close:{trips.id}" and conversation.state == "idle"
    assert store.schedules.get("aaaaaa").state == "paused"
    assert store.db.one("SELECT paused_by FROM schedules WHERE id='aaaaaa'")[0] == f"close:{trips.id}"
    assert store.db.one("SELECT paused_by FROM schedules WHERE id='bbbbbb'")[0] is None
    assert reminder.id not in [r.id for r in reach.open()]  # escalation leaves it alone

    reopened = store.topics.reopen(trips.id, actor="admin")
    assert set(reopened) == {trips.id, japan.id}
    assert store.topics.get(japan.id).state == "open"
    assert store.conversations.get(in_japan).closed_by is None
    assert store.schedules.get("aaaaaa").state == "active"
    assert store.schedules.get("aaaaaa").next_fire_at > 1  # re-armed at its next time
    assert store.schedules.get("bbbbbb").state == "paused"  # what the close did not pause stays paused
    assert reminder.id in [r.id for r in reach.open()]
    assert [e["action"] for e in store.topics.log(trips.id)][:2] == ["reopen", "close"]


def test_a_closed_conversation_stays_closed_through_a_turn_and_leaves_the_app_list(store: Store, tree, tmp_path) -> None:
    main, trips, japan = tree
    conv = store.conversations.create(japan.id, "chat", link=("app", None)).id
    kept = store.conversations.create(main, "chat", link=("app", None)).id
    store.topics.close(trips.id, actor="admin")
    listed = store.conversations.linked_to("app", topic_ids=store.topics.subtree(main), include_closed=False)
    assert [c.id for c, _ in listed] == [kept]
    store.conversations.set_state(conv, "running")
    store.conversations.set_state(conv, "idle")  # what the runtime writes at a turn's end
    assert store.conversations.get(conv).closed_by is not None
    assert kept


@pytest.mark.asyncio
async def test_a_message_in_a_closed_conversation_reopens_it_and_logs_it(store: Store, tree, tmp_path) -> None:
    from unittest.mock import patch
    main, trips, japan = tree
    conv = store.conversations.create(japan.id, "chat").id
    store.topics.close(trips.id, actor="admin")
    runtime = AgentRuntime(config=AssistantConfig(), layout=make_topics(store, tmp_path), store=store,
                           config_dir=None, mcp_config=None, all_skills=[])
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "hello again", conv=conv, kind="chat")
    assert store.conversations.get(conv).closed_by is None
    entry = store.topics.log(japan.id)[0]
    assert (entry["action"], entry["key"]) == ("reopen", f"conversation {conv}")


def test_new_values_need_no_table_rebuild(store: Store, tree) -> None:
    """Review S2d: states, origins and log actions are checked in Python, not by SQL CHECK lists."""
    main, _, _ = tree
    conv = store.conversations.create(main, "chat").id
    store.db.execute("UPDATE conversations SET state='pinned-for-step-4', origin='future' WHERE id=?", (conv,))
    store.db.execute("INSERT INTO topic_log(topic_id, at, actor, action) VALUES (?, 0, 'x', 'move')", (main,))
    with pytest.raises(ValueError):
        store.conversations.set_state(conv, "nonsense")
    with pytest.raises(ValueError):
        store.conversations.create(main, "nonsense")
