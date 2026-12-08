"""Protocol v2's feed: /changes and the /events socket (plan task 9)."""
from __future__ import annotations

import time
import uuid

import pytest
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from claude_assistant.store import Store
from tests.fakes import V2Harness, v2_valid

RESOURCES = ("topic", "conversation", "message", "reminder", "schedule", "pins", "settings", "deleted")


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _start(h: V2Harness, text: str) -> str:
    r = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": text})
    assert r.status_code == 201, r.text
    return r.json()["conversation"]["id"]


def _idle(h: V2Harness, cid: str) -> None:
    deadline = time.monotonic() + 5
    while h.get(f"/conversations/{cid}").json()["run"] != "idle":
        assert time.monotonic() < deadline
        time.sleep(0.02)


def _socket(h: V2Harness, after: int | None = None):
    return h.client.websocket_connect("/app/v2/events" + (f"?after={after}" if after is not None else ""),
                                      headers=h.headers)


def _until(ws, pred, limit: int = 500) -> tuple[dict, list[dict]]:
    seen = []
    for _ in range(limit):
        frame = ws.receive_json()
        v2_valid("ServerFrame", frame)
        seen.append(frame)
        if pred(frame):
            return frame, seen
    raise AssertionError(f"no matching frame in {[f['type'] for f in seen]}")


def _drain(h: V2Harness, after: int) -> tuple[list[dict], int]:
    items = []
    while True:
        page = h.get("/changes", params={"after": after}).json()
        v2_valid("ChangesResponse", page)
        items += page["items"]
        after = page["seq"]
        if not page["more"]:
            return items, after


def test_changes_pages_in_seq_order_with_each_resource_once(h) -> None:
    start = h.get("/sync").json()["seq"]
    cid = _start(h, "one")
    _idle(h, cid)
    items, cursor = _drain(h, start)
    seqs = [i["seq"] for i in items]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    keys = [(i["type"], i[i["type"]]["id"]) for i in items if i["type"] != "deleted"]
    assert len(keys) == len(set(keys))
    assert all(i[i["type"]]["seq"] == i["seq"] for i in items)
    assert cursor == h.get("/sync").json()["seq"]


def test_resync_is_410_on_rest_and_a_flag_in_hello(h) -> None:
    future = h.store.last_seq() + 100
    r = h.get("/changes", params={"after": future})
    assert r.status_code == 410 and r.json()["error"] == "resync_required"
    with _socket(h, future) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["resync"] is True
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_the_upgrade_is_refused_without_a_valid_token(h) -> None:
    for headers in ({}, {"Authorization": f"Bearer {h.TOKEN}"}, {"Cf-Access-Jwt-Assertion": "forged"}):
        with pytest.raises(WebSocketDenialResponse) as denied:
            with h.client.websocket_connect("/app/v2/events", headers=headers):
                pass
        assert denied.value.status_code == 401 and denied.value.json()["error"] == "unauthorized"


def test_hello_replay_caught_up_then_live(h) -> None:
    start = h.get("/sync").json()["seq"]
    cid = _start(h, "first")
    _idle(h, cid)
    expected, newest = _drain(h, start)
    with _socket(h, start) as ws:
        hello = ws.receive_json()
        assert abs(hello.pop("now") - time.time()) < 5
        assert hello == {"type": "hello", "seq": newest, "protocol": {"major": 2, "minor": 18}, "resync": False,
                         "push": {"fcm": "ok", "webpush": "none"}}
        caught, seen = _until(ws, lambda f: f["type"] == "caught_up")
        assert seen[:-1] == expected and caught["seq"] == newest
        h.store.messages.record(cid, "agent", "chat", shown="live", said="live")
        live, _ = _until(ws, lambda f: f["type"] == "message" and f["message"]["text"] == "live")
        assert live["seq"] > newest


def test_run_state_changes_arrive_as_conversation_items_and_there_is_no_turn_frame(h) -> None:
    h.scripts.set(None, [{"outcome": "reply", "run_s": 0.3}])
    with _socket(h) as ws:
        ws.receive_json()
        _until(ws, lambda f: f["type"] == "caught_up")
        cid = _start(h, "go")
        running, _ = _until(ws, lambda f: f["type"] == "conversation" and f["conversation"]["id"] == cid
                            and f["conversation"]["run"] == "running")
        assert running["conversation"]["turn_id"] and running["conversation"]["bucket"] == "running"
        reply, _ = _until(ws, lambda f: f["type"] == "message" and f["message"]["role"] == "agent")
        idle, seen = _until(ws, lambda f: f["type"] == "conversation" and f["conversation"]["id"] == cid
                            and f["conversation"]["run"] == "idle"
                            and f["conversation"]["last_message"]["id"] == reply["message"]["id"])
        assert idle["conversation"]["turn_id"] is None and idle["conversation"]["bucket"] == "needs_you"
        assert all(f["type"] != "turn" for f in seen)


def test_reconnecting_with_the_cursor_delivers_each_item_once(h) -> None:
    start = h.get("/sync").json()["seq"]
    cid = _start(h, "before")
    _idle(h, cid)
    with _socket(h, start) as ws:
        ws.receive_json()
        caught, seen = _until(ws, lambda f: f["type"] == "caught_up")
    cursor = caught["seq"]
    for i in range(3):
        h.store.messages.record(cid, "agent", "chat", shown=f"away {i}", said="x")
    with _socket(h, cursor) as ws:
        ws.receive_json()
        _, again = _until(ws, lambda f: f["type"] == "caught_up")
    again = again[:-1]
    assert all(f["seq"] > cursor for f in again)
    texts = [f["message"]["text"] for f in seen + again if f["type"] == "message"]
    assert len(texts) == len(set(texts)) and {"away 0", "away 1", "away 2"} <= set(texts)


def test_replay_comes_from_the_database_after_a_restart(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)
    start = h.get("/sync").json()["seq"]
    cid = _start(h, "before the restart")
    _idle(h, cid)
    h.close()
    h = V2Harness(tmp_path, monkeypatch)
    try:
        with _socket(h, start) as ws:
            ws.receive_json()
            _, seen = _until(ws, lambda f: f["type"] == "caught_up")
        texts = [f["message"]["text"] for f in seen if f["type"] == "message"]
        assert "before the restart" in texts and "echo: before the restart" in texts
    finally:
        h.close()


def test_a_write_by_another_process_arrives_within_the_poll(h) -> None:
    with _socket(h) as ws:
        ws.receive_json()
        _until(ws, lambda f: f["type"] == "caught_up")
        other = Store.open(h.store.path)
        try:
            other.topics.rename(h.topic("research"), "Research desk", actor="admin")
        finally:
            other.close()
        began = time.monotonic()
        topic, _ = _until(ws, lambda f: f["type"] == "topic" and f["topic"]["title"] == "Research desk")
        assert time.monotonic() - began < 3.0


def test_a_slow_socket_loses_ephemeral_frames_not_feed_items(h) -> None:
    start = h.get("/sync").json()["seq"]
    with _socket(h, start) as ws:
        ws.receive_json()
        _until(ws, lambda f: f["type"] == "caught_up")

        def flood() -> None:
            for i in range(1001):
                h.app.v2.events.ephemeral({"type": "presence_ack"})

        h.run(_sync, flood)
        h.store.topics.rename(h.topic(), "Main desk", actor="admin")
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(2000):
                ws.receive_json()
        assert closed.value.code == 1013
    with _socket(h, start) as ws:
        ws.receive_json()
        frame, _ = _until(ws, lambda f: f["type"] == "caught_up" or (f["type"] == "topic"
                                                                     and f["topic"]["title"] == "Main desk"))
        assert frame["type"] == "topic", "the feed item is still there for the reconnect"


async def _sync(fn):
    fn()


def test_presence_is_acknowledged(h) -> None:
    with _socket(h) as ws:
        ws.receive_json()
        _until(ws, lambda f: f["type"] == "caught_up")
        ws.send_json({"type": "presence", "device_id": "d1", "conversation_id": None, "visible": True, "active": False})
        ack, _ = _until(ws, lambda f: f["type"] == "presence_ack")
        assert ack == {"type": "presence_ack"}


def test_access_mode_ignores_a_token_in_the_query(h) -> None:
    """?access_token= is only the test bearer's way in (token mode): with Access it opens nothing."""
    with pytest.raises(WebSocketDenialResponse) as denied:
        with h.client.websocket_connect(f"/app/v2/events?access_token={h.TOKEN}"):
            pass
    assert denied.value.status_code == 401
