"""Pins (plan step 4, task 12): one ordered list, the flipped pinned flags restamped."""
from __future__ import annotations

import pytest

from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _conv(h: V2Harness) -> str:
    cid = h.store.conversations.create(h.topic(), "chat", link=("app", None), title="T").id
    h.store.messages.record(cid, "agent", "chat", shown="x", said="x")
    return cid


def _stamps(h: V2Harness, before: int) -> set[str]:
    return {r[0] for r in h.store.db.all("SELECT id FROM topics WHERE seq > ? UNION ALL SELECT id FROM conversations"
                                         " WHERE seq > ?", (before, before))}


def test_put_replaces_and_restamps_only_what_changed(h) -> None:
    a, b = _conv(h), _conv(h)
    research = h.topic("research")
    first = h.client.put("/app/v2/pins", headers=h.headers, json={"items": [
        {"kind": "conversation", "id": a}, {"kind": "topic", "id": research}]})
    assert first.status_code == 200
    v2_valid("PinsChange", first.json())
    assert {c["id"] for c in first.json()["conversations"]} == {a} and first.json()["conversations"][0]["pinned"]
    assert [t["id"] for t in first.json()["topics"]] == [research]
    before = h.store.last_seq()
    swapped = h.client.put("/app/v2/pins", headers=h.headers, json={"items": [
        {"kind": "topic", "id": research}, {"kind": "conversation", "id": b}]}).json()
    assert _stamps(h, before) == {a, b}, "the topic kept its pin and is not restamped"
    assert {(c["id"], c["pinned"]) for c in swapped["conversations"]} == {(a, False), (b, True)}
    assert h.get("/pins").json()["items"] == [{"kind": "topic", "id": research}, {"kind": "conversation", "id": b}]
    assert h.get(f"/conversations/{b}").json()["pinned"] is True
    assert h.get(f"/topics/{research}").json()["pinned"] is True


def test_pinning_twice_is_a_no_op_and_delete_unpins(h) -> None:
    cid = _conv(h)
    assert h.post("/pins", {"kind": "conversation", "id": cid}).json()["conversations"][0]["pinned"] is True
    before = h.store.last_seq()
    again = h.post("/pins", {"kind": "conversation", "id": cid}).json()
    assert again["conversations"] == [] and again["topics"] == [] and h.store.last_seq() == before
    gone = h.client.delete(f"/app/v2/pins/conversation/{cid}", headers=h.headers).json()
    assert gone["pins"]["items"] == [] and gone["conversations"][0]["pinned"] is False


def test_an_unknown_id_is_400(h) -> None:
    for body in ({"kind": "conversation", "id": "c_nosuch"}, {"kind": "galaxy", "id": h.topic()}):
        r = h.post("/pins", body)
        assert r.status_code == 400 and r.json()["error"] == "bad_request"
    r = h.client.put("/app/v2/pins", headers=h.headers, json={"items": [{"kind": "topic", "id": "t_nosuch"}]})
    assert r.status_code == 400
