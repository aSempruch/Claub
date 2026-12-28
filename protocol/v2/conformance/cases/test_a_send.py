"""Group A: sending once, and what a send did (spec sections 7 "Messages" and 8)."""
import time

import pytest

from client import Client, new_client_id, open_topic


def _agent_replies(client: Client, cid: str) -> list[dict]:
    return [m for m in client.messages(cid, limit=200)["messages"] if m["role"] == "agent"]


@pytest.mark.needs("send")
def test_a_new_conversation_is_201_with_its_first_message(client: Client) -> None:
    topic = open_topic(client.sync())
    body = {"topic_id": topic["id"], "client_id": new_client_id(), "text": "Compare index funds"}
    first = client.post("/conversations", body, expect=201).body
    assert first["conversation"]["topic_id"] == topic["id"]
    assert first["message"]["client_id"] == body["client_id"]
    assert first["message"]["role"] == "user" and first["message"]["text"] == body["text"]
    assert first["message"]["conversation_id"] == first["conversation"]["id"]
    assert first["disposition"] in ("started", "queued")


@pytest.mark.needs("send")
def test_a_retried_new_conversation_returns_the_first_conversation_and_starts_nothing(client: Client) -> None:
    """For POST /conversations, client_id names the conversation and its first message: a retry is 200 with them."""
    topic = open_topic(client.sync())
    body = {"topic_id": topic["id"], "client_id": new_client_id(), "text": "Only once"}
    first = client.post("/conversations", body, expect=201).body
    cid = first["conversation"]["id"]
    client.wait_idle(cid)
    again = client.post("/conversations", body, expect=200).body
    assert again["conversation"]["id"] == cid
    assert again["message"] == first["message"]
    assert again["disposition"] == first["disposition"]
    client.wait_idle(cid)
    users = [m for m in client.messages(cid)["messages"] if m["role"] == "user"]
    assert len(users) == 1
    assert len(_agent_replies(client, cid)) == 1
    listed = client.get("/conversations", params={"topic": topic["id"], "scope": "all"}, expect=200)["conversations"]
    assert [c["id"] for c in listed].count(cid) == 1 and len(listed) == 1


@pytest.mark.needs("send")
def test_a_retried_message_is_200_with_the_first_body_and_starts_no_turn(client: Client) -> None:
    topic = open_topic(client.sync())
    cid = client.start("hello", topic["id"])["conversation"]["id"]
    client.wait_idle(cid)
    body = {"client_id": new_client_id(), "text": "once more"}
    first = client.post(f"/conversations/{cid}/messages", body, expect=201).body
    client.wait_idle(cid)
    again = client.post(f"/conversations/{cid}/messages", body, expect=200).body
    assert again == first
    time.sleep(0.5)
    client.wait_idle(cid)
    assert len(_agent_replies(client, cid)) == 2
    assert [m["client_id"] for m in client.messages(cid)["messages"]].count(body["client_id"]) == 1


@pytest.mark.needs("send")
def test_the_same_client_id_with_other_text_or_another_conversation_is_409(client: Client) -> None:
    topic = open_topic(client.sync())
    a = client.start("first", topic["id"])["conversation"]["id"]
    b = client.start("second", topic["id"])["conversation"]["id"]
    body = {"client_id": new_client_id(), "text": "original"}
    client.post(f"/conversations/{a}/messages", body, expect=201)
    other_text = client.post(f"/conversations/{a}/messages", {**body, "text": "changed"})
    assert other_text.status == 409 and other_text["error"] == "client_id_reused"
    other_conv = client.post(f"/conversations/{b}/messages", body)
    assert other_conv.status == 409 and other_conv["error"] == "client_id_reused"
    as_new = client.post("/conversations", {"topic_id": topic["id"], **body})
    assert as_new.status == 409 and as_new["error"] == "client_id_reused"


@pytest.mark.needs("send")
def test_a_send_to_an_unknown_conversation_is_404(client: Client) -> None:
    r = client.post("/conversations/c_nosuchconversation/messages", {"client_id": new_client_id(), "text": "hi"})
    assert r.status == 404


@pytest.mark.needs("send")
def test_the_feed_item_for_a_sent_message_carries_its_client_id(client: Client) -> None:
    """A client replaces its pending row by client_id, whichever of the response and the feed comes first."""
    topic = open_topic(client.sync())
    cursor = client.sync()["seq"]
    sent = client.start("tracked", topic["id"])
    items, _ = client.drain(cursor)
    mine = [i for i in items if i["type"] == "message" and i["message"]["id"] == sent["message"]["id"]]
    assert len(mine) == 1 and mine[0]["message"]["client_id"] == sent["message"]["client_id"]


@pytest.mark.needs("send", "send.dispositions")
def test_an_idle_conversation_starts_a_turn(client: Client) -> None:
    topic = open_topic(client.sync())
    cid = client.start("hello", topic["id"])["conversation"]["id"]
    client.wait_idle(cid)
    sent = client.send(cid, "again")
    assert sent["disposition"] == "started"
    assert sent["message"]["steered"] is False
    assert sent["turn_id"] and sent["message"]["turn_id"] == sent["turn_id"]


@pytest.mark.needs("send", "send.dispositions")
def test_a_message_to_a_running_turn_is_steered_into_it(client: Client) -> None:
    """`steered`: it joined the turn already running here, which answers it; the message has steered: true."""
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 2.0}]}, expect=200)
    first = client.start("long one", topic["id"])
    cid = first["conversation"]["id"]
    running = client.wait_conversation(cid, lambda c: c["run"] == "running")
    sent = client.send(cid, "and this too")
    assert sent["disposition"] == "steered"
    assert sent["message"]["steered"] is True
    assert sent["turn_id"] == running["turn_id"] == first["message"]["turn_id"]
    assert sent["message"].get("taken_at") is None  # 2.52: it waits until the agent reads it
    client.wait_idle(cid)
    assert len(_agent_replies(client, cid)) == 1
    stored = next(m for m in client.messages(cid)["messages"] if m["id"] == sent["message"]["id"])
    assert stored["taken_at"] >= stored["at"] and stored["seq"] > sent["message"]["seq"]


@pytest.mark.needs("send", "send.dispositions")
def test_a_send_with_every_slot_taken_is_queued_and_runs_after(client: Client) -> None:
    """With every process slot busy, a new turn is queued; run says queued, then running, then idle."""
    client.test("POST", "/reset", {"process_slots": 1}, expect=200)
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 1.5}]}, expect=200)
    busy = client.start("occupy the slot", topic["id"])
    client.wait_conversation(busy["conversation"]["id"], lambda c: c["run"] == "running")
    waiting = client.start("wait for it", topic["id"])
    assert waiting["disposition"] == "queued"
    cid = waiting["conversation"]["id"]
    queued = client.conversation(cid)
    assert queued["run"] == "queued" and queued["turn_id"] == waiting["message"]["turn_id"]
    client.wait_idle(busy["conversation"]["id"])
    client.wait_idle(cid)
    assert len(_agent_replies(client, cid)) == 1


@pytest.mark.needs("uploads", "send")
def test_an_upload_is_sent_with_a_message_and_downloads_as_an_attachment(client: Client) -> None:
    data = b"%PDF-1.4 fake receipt\n"
    up = client.post("/uploads", files={"file": ("receipt.pdf", data, "application/pdf")}, expect=201).body
    assert up["name"] == "receipt.pdf" and up["size"] == len(data) and up["mime"] == "application/pdf"
    topic = open_topic(client.sync())
    sent = client.start("see attached", topic["id"], attachments=[up["id"]])
    assert sent["message"]["attachments"] == [up]
    got = client.get(f"/attachments/{up['id']}", expect=200)
    assert got.content == data
    assert got.headers["content-type"].startswith("application/pdf")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-disposition"].startswith("attachment")


@pytest.mark.needs("uploads", "send")
def test_an_unknown_or_already_sent_upload_is_400(client: Client) -> None:
    topic = open_topic(client.sync())
    r = client.post("/conversations", {"topic_id": topic["id"], "client_id": new_client_id(), "text": "x",
                                       "attachments": ["f_nosuchupload"]})
    assert r.status == 400 and r["error"] == "unknown_attachment"
    up = client.post("/uploads", files={"file": ("a.txt", b"a", "text/plain")}, expect=201).body
    client.start("once", topic["id"], attachments=[up["id"]])
    again = client.post("/conversations", {"topic_id": topic["id"], "client_id": new_client_id(), "text": "twice",
                                           "attachments": [up["id"]]})
    assert again.status == 400 and again["error"] == "unknown_attachment"


@pytest.mark.needs("send", "events")
def test_a_message_seen_in_the_feed_first_is_answered_200_on_retry(client: Client) -> None:
    """The answer to a send is lost, its message arrives through the feed, and the client retries: 200 with the
    first answer, and the feed's latest state of the message is the answer's message."""
    topic = open_topic(client.sync())
    cid = client.start("hello", topic["id"])["conversation"]["id"]
    client.wait_idle(cid)
    cursor = client.sync()["seq"]
    body = {"client_id": new_client_id(), "text": "seen first"}
    with client.events(after=cursor) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        first = client.post(f"/conversations/{cid}/messages", body, expect=201).body
        ev.until(lambda f: f["type"] == "message" and f["message"]["client_id"] == body["client_id"])
    again = client.post(f"/conversations/{cid}/messages", body, expect=200).body
    assert again == first
    items, _ = client.drain(cursor)
    states = [i["message"] for i in items if i["type"] == "message" and i["message"]["client_id"] == body["client_id"]]
    assert states == [first["message"]]
