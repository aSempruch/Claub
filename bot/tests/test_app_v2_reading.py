"""Read marks and the live list (plan step 4, task 11; spec section 6)."""
from __future__ import annotations

import time

import pytest

from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _conv(h: V2Harness, *texts: str, origin: str = "chat") -> tuple[str, list[int]]:
    cid = h.store.conversations.create(h.topic(), origin, link=("app", None), title="T").id
    ids = [h.store.messages.record(cid, "agent", "chat", shown=t, said=t).id for t in texts]
    return cid, ids


def test_read_never_moves_back(h) -> None:
    cid, ids = _conv(h, "one", "two", "three")
    r = h.post(f"/conversations/{cid}/read", {"through": f"m_{ids[2]}"})
    assert r.status_code == 200 and r.json()["unread"] == 0 and r.json()["read_through"] == f"m_{ids[2]}"
    v2_valid("Conversation", r.json())
    back = h.post(f"/conversations/{cid}/read", {"through": f"m_{ids[0]}"}).json()
    assert back["read_through"] == f"m_{ids[2]}"
    other, _ = _conv(h, "x")
    assert h.post(f"/conversations/{other}/read", {"through": f"m_{ids[0]}"}).status_code == 400


def test_unread_puts_the_mark_before_the_newest_agent_message(h) -> None:
    cid, ids = _conv(h, "one", "two")
    h.post(f"/conversations/{cid}/read", {"through": f"m_{ids[1]}"})
    h.store.messages.record(cid, "user", "chat", shown="thanks", said="thanks")
    r = h.post(f"/conversations/{cid}/unread").json()
    assert r["read_through"] == f"m_{ids[0]}" and r["unread"] == 1 and r["attention"] == "needs_you"


def _items_after(h: V2Harness, cursor: int, cid: str) -> list[dict]:
    items = h.get("/changes", params={"after": cursor}).json()["items"]
    return [i["conversation"] for i in items if i["type"] == "conversation" and i["conversation"]["id"] == cid]


def test_a_conversation_leaves_the_live_list_after_24_hours_as_a_feed_item_and_a_new_message_brings_it_back(h) -> None:
    cid, ids = _conv(h, "hello")
    h.post(f"/conversations/{cid}/read", {"through": f"m_{ids[0]}"})
    h.store.conversations.settle(time.time())
    assert h.get(f"/conversations/{cid}").json()["live"] is True
    cursor = h.get("/sync").json()["seq"]
    later = time.time() + 86400 + 60
    assert h.store.conversations.settle(later) == [cid]
    left = _items_after(h, cursor, cid)
    assert len(left) == 1, "leaving the list is announced"
    cursor = h.get("/sync").json()["seq"]
    h.store.messages.record(cid, "agent", "chat", shown="back", said="back")
    back = _items_after(h, cursor, cid)
    assert back and back[-1]["live"] is True


def test_a_pinned_or_pending_conversation_stays_live(h) -> None:
    pinned, ids = _conv(h, "keep")
    h.post(f"/conversations/{pinned}/read", {"through": f"m_{ids[0]}"})
    h.store.db.execute("INSERT INTO settings(key, value) VALUES ('pins', ?)",
                       ('{"items": [{"kind": "conversation", "id": "%s"}]}' % pinned,))
    pending, ids2 = _conv(h, "later")
    h.post(f"/conversations/{pending}/read", {"through": f"m_{ids2[0]}"})
    h.store.schedules.create(h.topic(), kind="once", fire_at=time.time() + 5 * 86400, next_fire_at=time.time() + 5 * 86400,
                             prompt="p", conversation_id=pending)
    later = time.time() + 2 * 86400
    h.store.conversations.settle(later)
    live = set(h.store.conversations.live_ids(later))
    assert {pinned, pending} <= live


def test_the_sweep_runs_on_the_app_connector_and_reports_health(h) -> None:
    cid, ids = _conv(h, "x")
    h.run(h.app.v2.sweep_once)
    assert h.store.conversations.get(cid).live is True
    assert h.core.health.snapshot()["sweep"]["ok"] is True


def test_restart_resets_run_state_and_announces_it(h) -> None:
    cid, _ = _conv(h, "x")
    h.store.conversations.set_state(cid, "running")
    cursor = h.get("/sync").json()["seq"]
    h.store.conversations.reset_states()
    assert [c["run"] for c in _items_after(h, cursor, cid)] == ["idle"]
def _topic_after(h: V2Harness, cursor: int, tid: str) -> list[dict]:
    items = h.get("/changes", params={"after": cursor}).json()["items"]
    return [i["topic"] for i in items if i["type"] == "topic" and i["topic"]["id"] == tid]


def test_a_topic_counts_its_conversations_outside_the_live_list_and_is_announced_when_that_changes(h) -> None:
    tid = h.topic()
    convs = [_conv(h, f"note {i}") for i in range(3)]
    for cid, ids in convs:
        h.post(f"/conversations/{cid}/read", {"through": f"m_{ids[0]}"})
    sync = h.get("/sync").json()
    assert next(t for t in sync["topics"] if t["id"] == tid)["older"] == 0
    assert next(t for t in sync["topics"] if t["root"])["older"] == 0
    cursor = sync["seq"]

    h.post(f"/conversations/{convs[0][0]}/trash")
    announced = _topic_after(h, cursor, tid)
    assert [(t["older"], t["trashed"]) for t in announced] == [(0, 1)], "the trash announces the topic, counted apart"
    v2_valid("Topic", announced[0])
    items = h.get("/changes", params={"after": cursor}).json()["items"]
    restamped = {i["conversation"]["id"] for i in items if i["type"] == "conversation"}
    assert restamped == {convs[0][0]}, "the topic's other conversations are not restamped"

    cursor = h.get("/sync").json()["seq"]
    assert set(h.store.conversations.settle(time.time() + 86400 + 60)) >= {c for c, _ in convs[1:]}
    assert [t["older"] for t in _topic_after(h, cursor, tid)] == [2], "the sweep announces the topic"
    assert next(t for t in h.get("/topics").json()["topics"] if t["id"] == tid)["older"] == 2

    cursor = h.get("/sync").json()["seq"]
    h.store.messages.record(convs[1][0], "agent", "chat", shown="back", said="back")
    assert [t["older"] for t in _topic_after(h, cursor, tid)] == [1], "a message brings it back at once"

    cursor = h.get("/sync").json()["seq"]
    h.store.conversations.restore(convs[0][0])
    assert [(t["older"], t["trashed"]) for t in _topic_after(h, cursor, tid)] == [(1, 0)], "a restore takes it out of the trash"
