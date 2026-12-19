"""Group J: embeds (2.40). An embedding app finds or makes one conversation per key of its own in its embed's
topic, and sends into it; the conversation is an ordinary one, linked as `links[<embed>] = <key>`. A target holds
one embed after a reset (`GET /embeds`), in a top-level topic, with no context or replies endpoint."""
import uuid

import pytest

from client import Client, new_client_id


@pytest.mark.needs("embeds", "send", "run")
def test_an_embed_keeps_one_conversation_per_key_and_its_messages_route_starts_a_turn(client: Client) -> None:
    embeds = client.get("/embeds", expect=200).body["embeds"]
    assert embeds, "a target holds one embed after a reset"
    name, topic_id = embeds[0]["name"], embeds[0]["topic_id"]
    assert topic_id in {t["id"] for t in client.sync()["topics"]}
    key = f"obj-{uuid.uuid4().hex[:8]}"
    made = client.put(f"/embeds/{name}/conversations/{key}", {"title": "Object one"}, expect=201).body
    assert made["topic_id"] == topic_id and made["links"] == {name: key} and made["title"] == "Object one"
    again = client.put(f"/embeds/{name}/conversations/{key}", {"title": "Renamed?"}, expect=200).body
    assert again["id"] == made["id"] and again["title"] == "Object one"

    body = {"client_id": new_client_id(), "text": "new data arrived"}
    sent = client.post(f"/embeds/{name}/conversations/{key}/messages", body, expect=201).body
    assert sent["conversation"]["id"] == made["id"] and sent["message"]["source"] == "embed"
    assert sent["disposition"] in ("started", "queued")
    client.wait_idle(made["id"])
    messages = client.get(f"/conversations/{made['id']}/messages", expect=200).body["messages"]
    assert [m["text"] for m in messages if m["role"] == "agent"] == ["echo: new data arrived"]
    retry = client.post(f"/embeds/{name}/conversations/{key}/messages", body, expect=200).body
    assert retry["message"]["id"] == sent["message"]["id"]

    other = f"obj-{uuid.uuid4().hex[:8]}"
    first = client.post(f"/embeds/{name}/conversations/{other}/messages",
                        {"client_id": new_client_id(), "text": "hello"}, expect=201).body
    assert first["conversation"]["id"] != made["id"] and first["conversation"]["title"] == other
    assert first["conversation"]["links"] == {name: other}
    client.wait_idle(first["conversation"]["id"])


@pytest.mark.needs("embeds")
def test_an_unknown_embed_is_404(client: Client) -> None:
    r = client.put("/embeds/no-such-embed/conversations/k1", {})
    assert r.status == 404 and r["error"] == "unknown_embed"
    r = client.post("/embeds/no-such-embed/conversations/k1/messages", {"client_id": new_client_id(), "text": "x"})
    assert r.status == 404 and r["error"] == "unknown_embed"
