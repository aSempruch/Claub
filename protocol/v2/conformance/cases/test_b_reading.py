"""Group B: read marks, attention and the live list (spec section 6)."""
import pytest

from client import Client, top_level


def _made(client: Client, origin: str = "chat", text: str = "hello") -> dict:
    topic = top_level(client.sync())[0]
    return client.test("POST", "/agent_message", {"topic_id": topic["id"], "origin": origin, "text": text}, expect=201).body


@pytest.mark.needs("read_marks")
def test_read_moves_forward_never_back_and_unread_brings_back_the_newest(client: Client) -> None:
    made = _made(client)
    cid, first = made["conversation"]["id"], made["message"]["id"]
    second = client.test("POST", "/agent_message", {"conversation_id": cid, "text": "more"}, expect=201)["message"]["id"]
    read = client.post(f"/conversations/{cid}/read", {"through": second}, expect=200).body
    assert read["read_through"] == second and read["unread"] == 0 and read["attention"] == "none"
    back = client.post(f"/conversations/{cid}/read", {"through": first}, expect=200).body
    assert back["read_through"] == second
    again = client.post(f"/conversations/{cid}/unread", expect=200).body
    assert again["unread"] == 1 and again["read_through"] == first and again["attention"] == "needs_you"
    other = _made(client)["conversation"]["id"]
    assert client.post(f"/conversations/{other}/read", {"through": second}).status == 400


@pytest.mark.needs("read_marks", "attention")
def test_a_schedules_output_is_unread_and_a_chats_reply_needs_you(client: Client) -> None:
    brief = _made(client, "schedule", "Morning brief")["conversation"]
    chat = _made(client, "chat", "Your answer")["conversation"]
    assert (brief["attention"], brief["attention_reasons"], brief["bucket"]) == ("unread", [], "idle")
    assert (chat["attention"], chat["attention_reasons"], chat["bucket"]) == ("needs_you", ["reply"], "needs_you")


@pytest.mark.needs("read_marks", "clock", "changes")
def test_a_conversation_leaves_the_live_list_after_24_hours_as_a_feed_item(client: Client) -> None:
    made = _made(client)
    cid = made["conversation"]["id"]
    client.post(f"/conversations/{cid}/read", {"through": made["message"]["id"]}, expect=200)
    cursor = client.sync()["seq"]
    client.test("POST", "/clock", {"advance_s": 25 * 3600}, expect=200)
    items, cursor = client.drain(cursor)
    left = [i["conversation"] for i in items if i["type"] == "conversation" and i["conversation"]["id"] == cid]
    assert left and left[-1]["live"] is False and left[-1]["bucket"] is None
    assert cid not in {c["id"] for c in client.sync()["conversations"]}
    client.test("POST", "/agent_message", {"conversation_id": cid, "text": "back"}, expect=201)
    items, _ = client.drain(cursor)
    back = [i["conversation"] for i in items if i["type"] == "conversation" and i["conversation"]["id"] == cid]
    assert back and back[-1]["live"] is True


def _older(client: Client, cursor: int, topic_id: str) -> tuple[int | None, int]:
    """The topic's ``older`` as the feed last announced it after *cursor* (None: not announced), and the new cursor."""
    items, cursor = client.drain(cursor)
    topics = [i["topic"] for i in items if i["type"] == "topic" and i["topic"]["id"] == topic_id]
    return (topics[-1].get("older") if topics else None), cursor


@pytest.mark.needs("read_marks", "clock", "changes", "conversations.trash", "topics.close")
def test_a_topic_counts_its_conversations_outside_the_live_list_and_announces_each_change(client: Client) -> None:
    """``Topic.older`` is what ``scope=all`` adds to the live list (those 24 hours idle, those closed with a
    topic); ``Topic.trashed`` counts the trash, which is in neither."""
    sync = client.sync()
    topic = top_level(sync)[0]
    assert topic.get("older") == 0 and next(t for t in sync["topics"] if t["root"]).get("older") == 0
    made = [_made(client, text=f"note {i}") for i in range(2)]
    first, second = (m["conversation"]["id"] for m in made)
    for m in made:
        client.post(f"/conversations/{m['conversation']['id']}/read", {"through": m["message"]["id"]}, expect=200)
    cursor = client.sync()["seq"]
    client.post(f"/conversations/{first}/trash", expect=200)
    items, cursor = client.drain(cursor)
    announced = [i["topic"] for i in items if i["type"] == "topic" and i["topic"]["id"] == topic["id"]]
    assert announced and (announced[-1].get("older"), announced[-1].get("trashed")) == (0, 1), "the trash is counted apart"
    client.test("POST", "/clock", {"advance_s": 25 * 3600}, expect=200)
    older, cursor = _older(client, cursor, topic["id"])
    assert older == 1, "the sweep that takes the idle one out of the list announces the topic"
    listed = client.get("/conversations", params={"topic": topic["id"], "scope": "all"}, expect=200)["conversations"]
    live = client.get("/conversations", params={"topic": topic["id"]}, expect=200)["conversations"]
    assert len(listed) - len(live) == 1 and first not in {c["id"] for c in listed}
    client.test("POST", "/agent_message", {"conversation_id": second, "text": "back"}, expect=201)
    older, cursor = _older(client, cursor, topic["id"])
    assert older == 0, "a message brings it back into the list and the topic is announced again"
    client.post(f"/topics/{topic['id']}/close", expect=200)
    closed = next(t for t in client.sync()["topics"] if t["id"] == topic["id"])
    assert (closed.get("older"), closed.get("trashed")) == (1, 1), "closed with the topic is older; the trash stays the trash"


@pytest.mark.needs("run", "events")
def test_a_replys_summary_comes_apart_from_its_report(client: Client) -> None:
    """2.5: a reply that opens with [SUMMARY]…[/SUMMARY] carries it as `summary`; `text` is the report."""
    topic = top_level(client.sync())[0]
    reply = "[SUMMARY]Done; it works.[/SUMMARY]\nThe long report."
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "text": reply}]},
                expect=200)
    cursor = client.sync()["seq"]
    with client.events(after=cursor) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        cid = client.start("go", topic["id"])["conversation"]["id"]
        got = ev.until(lambda f: f["type"] == "message" and f["message"]["conversation_id"] == cid
                       and f["message"]["role"] == "agent")["message"]
    assert (got["summary"], got["text"]) == ("Done; it works.", "The long report.")
    user = [m for m in client.messages(cid)["messages"] if m["role"] == "user"][0]
    assert user.get("summary") is None
    made = client.test("POST", "/agent_message", {"conversation_id": cid, "text": "Report.", "summary": "Short."},
                       expect=201)["message"]
    assert (made["summary"], made["text"]) == ("Short.", "Report.")
