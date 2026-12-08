"""Group B: pins (spec section 7, "Reminders, schedules, pins, settings")."""
import pytest

from client import Client, top_level


@pytest.mark.needs("pins", "send")
def test_a_pins_change_answers_with_what_it_flipped(client: Client) -> None:
    """PUT, POST and DELETE /pins answer with the pins and every topic and conversation whose `pinned` the change
    flipped, so a client without a live socket shows no stale pin."""
    topic = top_level(client.sync())[0]
    cid = client.start("pin me", topic["id"])["conversation"]["id"]
    added = client.post("/pins", {"kind": "conversation", "id": cid}, expect=200).body
    assert added["pins"]["items"] == [{"kind": "conversation", "id": cid}]
    assert [c["id"] for c in added["conversations"]] == [cid] and added["conversations"][0]["pinned"] is True
    assert added["topics"] == []
    again = client.post("/pins", {"kind": "conversation", "id": cid}, expect=200).body
    assert again["conversations"] == [] and again["topics"] == [], "pinning twice flips nothing"
    swapped = client.put("/pins", {"items": [{"kind": "topic", "id": topic["id"]}]}, expect=200).body
    assert [(c["id"], c["pinned"]) for c in swapped["conversations"]] == [(cid, False)]
    assert [(t["id"], t["pinned"]) for t in swapped["topics"]] == [(topic["id"], True)]
    removed = client.delete(f"/pins/topic/{topic['id']}", expect=200).body
    assert removed["pins"]["items"] == [] and [(t["id"], t["pinned"]) for t in removed["topics"]] == [(topic["id"], False)]
