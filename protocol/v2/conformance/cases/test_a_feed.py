"""Group A: the change feed, /changes and /events (spec section 5)."""
import time

import pytest
from websockets.exceptions import ConnectionClosed

from client import Client, open_topic

RESOURCES = ("topic", "conversation", "message", "reminder", "schedule", "pins", "settings")


def _key(item: dict) -> tuple[str, str]:
    """Which resource a feed item is about."""
    if item["type"] == "deleted":
        return item["kind"], item["id"]
    if item["type"] in ("pins", "settings"):
        return item["type"], ""
    return item["type"], item[item["type"]]["id"]


def _some_changes(client: Client) -> str:
    topic = open_topic(client.sync())
    made = client.test("POST", "/agent_message", {"topic_id": topic["id"], "text": "one"}, expect=201)
    cid = made["conversation"]["id"]
    for i in range(4):
        client.test("POST", "/agent_message", {"conversation_id": cid, "text": f"more {i}"}, expect=201)
    return cid


@pytest.mark.needs("changes")
def test_items_come_in_increasing_seq_and_each_seq_is_its_resources(client: Client) -> None:
    _some_changes(client)
    items, cursor = client.drain(0)
    seqs = [i["seq"] for i in items]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    for i in items:
        if i["type"] in RESOURCES:
            assert i[i["type"]]["seq"] == i["seq"]
    assert cursor == client.sync()["seq"] == seqs[-1]


@pytest.mark.needs("changes")
def test_a_resource_changed_five_times_appears_once(client: Client) -> None:
    """Items are current state: a conversation that changed with each of five messages appears once."""
    start = client.sync()["seq"]
    cid = _some_changes(client)
    items, _ = client.drain(start)
    keys = [_key(i) for i in items]
    assert len(keys) == len(set(keys))
    assert keys.count(("conversation", cid)) == 1
    assert sum(1 for k in keys if k[0] == "message") == 5


@pytest.mark.needs("changes")
def test_a_message_item_comes_before_its_conversations(client: Client) -> None:
    """A new message restamps its conversation after itself, so a client that applies items in order never
    shows a conversation whose last message it does not have."""
    start = client.sync()["seq"]
    cid = _some_changes(client)
    items, _ = client.drain(start)
    conv = next(i for i in items if _key(i) == ("conversation", cid))
    last = conv["conversation"]["last_message"]
    assert any(i["type"] == "message" and i["message"]["id"] == last["id"] and i["seq"] < conv["seq"] for i in items)


@pytest.mark.needs("changes")
def test_limit_pages_with_more_and_the_last_items_seq(client: Client) -> None:
    _some_changes(client)
    everything, newest = client.drain(0)
    page = client.changes(0, limit=2)
    assert page["more"] is True and page["items"] == everything[:2] and page["seq"] == everything[1]["seq"]
    collected, after = [], 0
    while True:
        page = client.changes(after, limit=3)
        collected += page["items"]
        after = page["seq"]
        if not page["more"]:
            break
    assert collected == everything and after == newest


@pytest.mark.needs("changes")
def test_a_future_cursor_is_410_resync_required(client: Client) -> None:
    r = client.get("/changes", params={"after": client.sync()["seq"] + 1000})
    assert r.status == 410 and r["error"] == "resync_required"


@pytest.mark.needs("events")
def test_hello_then_the_replay_then_caught_up_then_live_items(client: Client) -> None:
    start = client.sync()["seq"]
    cid = _some_changes(client)
    expected, newest = client.drain(start)
    with client.events(after=start) as ev:
        hello = ev.recv()
        assert hello["type"] == "hello" and hello["resync"] is False
        assert hello["seq"] == newest and hello["protocol"]["major"] == 2
        assert abs(hello["now"] - time.time()) < 60
        caught = ev.until(lambda f: f["type"] == "caught_up")
        replay = [f for f in ev.frames[1:-1] if "seq" in f and f["type"] not in ("hello", "caught_up")]
        assert replay == expected
        assert caught["seq"] == newest
        client.test("POST", "/agent_message", {"conversation_id": cid, "text": "live"}, expect=201)
        live = ev.until(lambda f: f["type"] == "message" and f["message"]["text"] == "live")
        assert live["seq"] > newest


@pytest.mark.needs("events")
def test_without_a_cursor_there_is_no_replay(client: Client) -> None:
    _some_changes(client)
    with client.events() as ev:
        assert ev.recv()["type"] == "hello"
        assert ev.recv()["type"] == "caught_up"


@pytest.mark.needs("events")
def test_reconnecting_with_the_cursor_delivers_each_change_once(client: Client) -> None:
    """A client that stores the seq of each item it applied and reconnects with it misses nothing and gets nothing twice."""
    start = client.sync()["seq"]
    cid = _some_changes(client)
    seen: list[dict] = []
    with client.events(after=start) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        seen += [f for f in ev.frames if f["type"] in RESOURCES + ("deleted",)]
    cursor = seen[-1]["seq"]
    for i in range(3):
        client.test("POST", "/agent_message", {"conversation_id": cid, "text": f"while away {i}"}, expect=201)
    with client.events(after=cursor) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        again = [f for f in ev.frames if f["type"] in RESOURCES + ("deleted",)]
    assert all(f["seq"] > cursor for f in again)
    texts = [f["message"]["text"] for f in seen + again if f["type"] == "message"]
    assert len(texts) == len(set(texts))
    assert {"while away 0", "while away 1", "while away 2"} <= set(texts)
    final, _ = client.drain(start)
    applied = {}
    for f in seen + again:
        applied[_key(f)] = f
    assert {k: v["seq"] for k, v in applied.items()} == {_key(i): i["seq"] for i in final}


@pytest.mark.needs("events")
def test_a_future_cursor_says_resync_in_hello(client: Client) -> None:
    with client.events(after=client.sync()["seq"] + 1000) as ev:
        hello = ev.recv()
        assert hello["type"] == "hello" and hello["resync"] is True
        try:
            frame = ev.recv(timeout=2)
        except (ConnectionClosed, TimeoutError):
            return
        assert frame["type"] not in RESOURCES, "no items follow a resync hello"


@pytest.mark.needs("run", "events")
def test_a_turn_moves_run_through_conversation_items_and_there_is_no_turn_frame(client: Client) -> None:
    """Run state is part of the feed: running, then idle, as conversation items; bucket follows."""
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 0.5}]}, expect=200)
    cursor = client.sync()["seq"]
    with client.events(after=cursor) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        cid = client.start("go", topic["id"])["conversation"]["id"]
        running = ev.until(lambda f: f["type"] == "conversation" and f["conversation"]["id"] == cid
                           and f["conversation"]["run"] == "running")
        assert running["conversation"]["turn_id"] and running["conversation"]["bucket"] == "running"
        assert running["conversation"]["run_started_at"] is not None
        reply = ev.until(lambda f: f["type"] == "message" and f["message"]["conversation_id"] == cid
                         and f["message"]["role"] == "agent")
        idle = ev.until(lambda f: f["type"] == "conversation" and f["conversation"]["id"] == cid
                        and f["conversation"]["run"] == "idle")
        assert idle["conversation"]["turn_id"] is None and idle["conversation"]["run_started_at"] is None
        assert idle["conversation"]["last_message"]["id"] == reply["message"]["id"]
        assert idle["conversation"]["bucket"] == "needs_you"
        assert idle["conversation"]["attention"] == "needs_you" and "reply" in idle["conversation"]["attention_reasons"]
        assert all(f["type"] != "turn" for f in ev.frames)


@pytest.mark.needs("interrupt", "run")
def test_interrupt_stops_the_turn_with_no_failure_notice(client: Client) -> None:
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 5.0}]}, expect=200)
    cid = client.start("take your time", topic["id"])["conversation"]["id"]
    client.wait_conversation(cid, lambda c: c["run"] == "running")
    assert client.post(f"/conversations/{cid}/interrupt", expect=200).body == {"interrupted": True}
    idle = client.wait_idle(cid, timeout=12)
    assert idle["turn_id"] is None
    kinds = [(m["role"], m["kind"]) for m in client.messages(cid)["messages"]]
    assert ("notice", "failure") not in kinds and ("agent", "text") not in kinds
    assert client.post(f"/conversations/{cid}/interrupt", expect=200).body == {"interrupted": False}


@pytest.mark.needs("send_now", "send.dispositions", "run")
def test_send_now_answers_the_waiting_message_at_once(client: Client) -> None:
    """2.37: a message steered into a running turn waits (`waiting` 1) until taken in; Send now interrupts the turn,
    which answers just that message, at once; with nothing waiting it does nothing."""
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 5.0}]}, expect=200)
    cid = client.start("take your time", topic["id"])["conversation"]["id"]
    running = client.wait_conversation(cid, lambda c: c["run"] == "running")
    assert running.get("waiting", 0) == 0
    assert client.post(f"/conversations/{cid}/send-now", expect=200).body == {"interrupted": False}
    assert client.send(cid, "actually, this first")["disposition"] == "steered"
    client.wait_conversation(cid, lambda c: c.get("waiting") == 1)
    started = time.monotonic()
    assert client.post(f"/conversations/{cid}/send-now", expect=200).body == {"interrupted": True}
    idle = client.wait_idle(cid, timeout=12)
    assert time.monotonic() - started < 4.0
    assert idle.get("waiting", 0) == 0
    replies = [m["text"] for m in client.messages(cid)["messages"] if m["role"] == "agent"]
    assert replies == ["echo: actually, this first"]
