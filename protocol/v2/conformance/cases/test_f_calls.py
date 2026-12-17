"""Group F: calls (spec section 9). One call at a time, always in a conversation; phones ring by push."""
import json
import time

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus

from client import Client, top_level, validate

PHONE = {"kind": "fcm", "token": "fcm-token-1", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}
TABLET = {"kind": "fcm", "token": "fcm-token-2", "name": "Tablet", "capabilities": ["silent_push"]}
BROWSER = {"kind": "webpush", "name": "Chrome on macOS", "capabilities": [],
           "subscription": {"endpoint": "https://fcm.googleapis.com/fcm/send/1",
                            "keys": {"p256dh": "BN" + "a" * 85, "auth": "b" * 22}}}


def child_topic(client: Client) -> tuple[dict, dict]:
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    return parent, next(c for c in sync["topics"] if c["parent_id"] == parent["id"])


def pushes(client: Client, type_: str) -> list[dict]:
    return [p for p in client.test("GET", "/pushes", expect=200)["pushes"] if p["payload"]["type"] == type_]


def wait_pushes(client: Client, type_: str, count: int, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while True:
        got = pushes(client, type_)
        if len(got) >= count:
            return got
        assert time.monotonic() < deadline, f"wanted {count} {type_} pushes, got {got}"
        time.sleep(0.05)


def wait_no_call(client: Client, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while client.get("/calls/current", expect=200)["call"] is not None:
        assert time.monotonic() < deadline, "the call never ended"
        time.sleep(0.05)


def text_frame(ws, timeout: float = 10.0) -> dict:
    """The next text frame of a call's audio socket (audio is skipped), validated."""
    deadline = time.monotonic() + timeout
    while True:
        data = ws.recv(timeout=max(0.01, deadline - time.monotonic()))
        if isinstance(data, str):
            frame = json.loads(data)
            validate("CallAudioFrame", frame, "call audio frame")
            return frame


def refused(client: Client, path: str) -> int:
    with pytest.raises(InvalidStatus) as exc:
        client.socket(path).close()
    return exc.value.response.status_code


@pytest.mark.needs("calls", "events")
def test_a_call_to_a_topic_is_in_a_new_voice_conversation_and_ends_with_a_call_message(client: Client) -> None:
    _, child = child_topic(client)
    assert "calls" in client.sync()["server"]["capabilities"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        call = client.post("/calls", {"topic_id": child["id"]}, expect=201)["call"]
        assert call["id"].startswith("call_") and call["topic_id"] == child["id"] and call["title"] == child["title"]
        assert call["direction"] == "outgoing" and call["state"] == "ringing" and call["reason"] is None
        assert call["reminder_id"] is None and call["ring_s"] == client.get("/settings")["escalation"]["ring_s"]
        conversation = client.conversation(call["conversation_id"])
        assert conversation["origin"] == "voice" and conversation["topic_id"] == child["id"]
        assert client.get("/calls/current", expect=200)["call"]["id"] == call["id"]
        assert client.sync()["call"]["id"] == call["id"]
        busy = client.post("/calls", {"topic_id": child["id"]}, expect=409)
        assert busy["error"] == "call_in_progress" and busy["details"]["call"]["id"] == call["id"]
        ws = client.socket(f"/calls/{call['id']}/audio")
        try:
            assert text_frame(ws) == {"type": "connected"}
            up = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "connected")
            assert up["call"]["id"] == call["id"]
            ws.send(b"\x00\x10" * 320)
            ws.send(json.dumps({"type": "hangup"}))
            assert text_frame(ws) == {"type": "ended", "reason": "hangup"}
        finally:
            ws.close()
        over = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "ended")
        assert over["call"]["id"] == call["id"] and over["call"]["reason"] == "hangup"
    wait_no_call(client)
    assert client.sync()["call"] is None
    last = client.messages(call["conversation_id"])["messages"][-1]
    assert last["role"] == "notice" and last["kind"] == "call"
    assert refused(client, f"/calls/{call['id']}/audio") == 404
    client.post(f"/calls/{call['id']}/decline", expect=404)


def closed_without_ended(ws, timeout: float = 10.0) -> None:
    """*ws* closes (audio before it is skipped) without an ``ended`` frame."""
    deadline = time.monotonic() + timeout
    with pytest.raises(ConnectionClosed):
        while True:
            data = ws.recv(timeout=max(0.01, deadline - time.monotonic()))
            assert not isinstance(data, str) or json.loads(data)["type"] != "ended"


@pytest.mark.needs("calls", "events")
def test_a_reopened_audio_socket_carries_on_the_call_and_one_left_closed_ends_lost(client: Client) -> None:
    _, child = child_topic(client)
    client.test("POST", "/voice", {"lost_grace_s": 1}, expect=200)
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        call = client.post("/calls", {"topic_id": child["id"]}, expect=201)["call"]
        path = f"/calls/{call['id']}/audio"
        first = client.socket(path)
        assert text_frame(first) == {"type": "connected"}
        second = client.socket(path)  # a new socket replaces the old one, which closes without ended
        assert text_frame(second) == {"type": "connected"}
        closed_without_ended(first)
        second.close()  # no hangup: the call waits for a socket
        time.sleep(0.3)
        assert client.get("/calls/current", expect=200)["call"]["state"] == "connected"
        third = client.socket(path)
        try:
            assert text_frame(third) == {"type": "connected"}
        finally:
            third.close()
        over = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "ended")
        assert over["call"]["id"] == call["id"] and over["call"]["reason"] == "lost"
    wait_no_call(client)
    assert refused(client, path) == 404


@pytest.mark.needs("calls", "devices", "events")
def test_a_new_call_from_the_same_device_replaces_its_call_without_a_socket(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/phone2", {**PHONE, "token": "fcm-token-3", "name": "Pixel 8"}, expect=200)
    _, child = child_topic(client)
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        stale = client.post("/calls", {"topic_id": child["id"], "device_id": "phone"}, expect=201)["call"]
        busy = client.post("/calls", {"topic_id": child["id"], "device_id": "phone2"}, expect=409)
        assert busy["error"] == "call_in_progress", "another device's call is not replaced"
        call = client.post("/calls", {"topic_id": child["id"], "device_id": "phone"}, expect=201)["call"]
        assert call["id"] != stale["id"]
        over = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "ended")
        assert over["call"]["id"] == stale["id"] and over["call"]["reason"] == "lost"
        ws = client.socket(f"/calls/{call['id']}/audio")
        try:
            assert text_frame(ws) == {"type": "connected"}
            for device in ("phone", "phone2"):  # a call with its socket open is never replaced
                again = client.post("/calls", {"topic_id": child["id"], "device_id": device}, expect=409)
                assert again["details"]["call"]["id"] == call["id"]
            ws.send(json.dumps({"type": "hangup"}))
            assert text_frame(ws) == {"type": "ended", "reason": "hangup"}
        finally:
            ws.close()
    wait_no_call(client)


@pytest.mark.needs("calls", "send", "run", "devices", "topics.close", "topics.create", "conversations.trash")
def test_a_call_continues_a_conversation_and_what_cannot_be_called_is_refused(client: Client) -> None:
    parent, child = child_topic(client)
    cid = client.start("hello", child["id"])["conversation"]["id"]
    client.wait_idle(cid)
    client.post("/calls", {}, expect=400)
    client.post("/calls", {"topic_id": "t_nowhere"}, expect=404)
    client.post("/calls", {"conversation_id": "c_nowhere"}, expect=404)
    root = next(t for t in client.sync()["topics"] if t["parent_id"] is None)
    client.post("/calls", {"topic_id": root["id"]}, expect=400)
    client.put("/devices/tablet", TABLET, expect=200)
    assert client.post("/calls", {"conversation_id": cid, "device_id": "tablet"}, expect=403)["error"] == "no_calls"
    old = client.post("/topics", {"parent_id": parent["id"], "title": "Old"}, expect=201).body
    client.post(f"/topics/{old['id']}/close", expect=200)
    assert client.post("/calls", {"topic_id": old["id"]}, expect=409)["error"] == "topic_closed"
    client.post(f"/conversations/{cid}/trash", expect=200)
    client.test("POST", "/voice", {"fail_calls": True}, expect=200)
    assert client.post("/calls", {"conversation_id": cid}, expect=503)["error"] == "unavailable"
    assert client.get("/calls/current", expect=200)["call"] is None
    client.test("POST", "/voice", {"fail_calls": False}, expect=200)
    call = client.post("/calls", {"conversation_id": cid}, expect=201)["call"]
    assert call["conversation_id"] == cid and call["topic_id"] == child["id"]
    assert client.conversation(cid)["trashed_at"] is None, "a call into the trash restores it"
    client.post(f"/calls/{call['id']}/decline", expect=204)
    wait_no_call(client)


@pytest.mark.needs("calls")
def test_a_calls_voice_model_becomes_its_conversations(client: Client) -> None:
    _, child = child_topic(client)
    cid = client.start("hello", child["id"])["conversation"]["id"]
    client.wait_idle(cid)
    assert client.post("/calls", {"conversation_id": cid, "voice_model": " "}, expect=400)["error"] == "bad_request"
    call = client.post("/calls", {"conversation_id": cid, "voice_model": "sonnet"}, expect=201)["call"]
    assert client.conversation(cid)["voice_model_override"] == "sonnet"
    client.post(f"/calls/{call['id']}/decline", expect=204)
    wait_no_call(client)
    made = client.post("/calls", {"topic_id": child["id"], "voice_model": "haiku"}, expect=201)["call"]
    assert client.conversation(made["conversation_id"])["voice_model_override"] == "haiku"
    client.post(f"/calls/{made['id']}/decline", expect=204)
    wait_no_call(client)


@pytest.mark.needs("calls", "devices", "pushes", "events")
def test_an_incoming_call_rings_the_devices_that_carry_calls_until_one_answers(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/tablet", TABLET, expect=200)
    client.put("/devices/tab", BROWSER, expect=200)
    _, child = child_topic(client)
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        call = client.test("POST", "/call", {"topic_id": child["id"]}, expect=201)["call"]
        assert call["direction"] == "incoming" and call["state"] == "ringing" and call["topic_id"] == child["id"]
        ringing = events.until(lambda f: f["type"] == "call")
        assert ringing["call"]["id"] == call["id"]
        rings = wait_pushes(client, "call", 1)
        assert [p["device_id"] for p in rings] == ["phone"], "only a device with calls rings"
        payload = rings[0]["payload"]
        assert payload["call_id"] == call["id"] and payload["conversation_id"] == call["conversation_id"]
        assert payload["topic_id"] == child["id"] and payload["topic_title"] == child["title"]
        assert payload["ring_s"] == str(call["ring_s"]) and rings[0]["ttl_s"] == call["ring_s"]
        assert client.get("/calls/current", expect=200)["call"]["id"] == call["id"]
        ws = client.socket(f"/calls/{call['id']}/audio")
        try:
            assert text_frame(ws) == {"type": "connected"}
            cancels = wait_pushes(client, "cancel", 2)
            assert sorted(p["device_id"] for p in cancels) == ["phone", "tablet"]
            assert all(p["payload"] == {"type": "cancel", "call_id": call["id"]} for p in cancels)
            ws.send(json.dumps({"type": "hangup"}))
            assert text_frame(ws) == {"type": "ended", "reason": "hangup"}
        finally:
            ws.close()
    wait_no_call(client)


@pytest.mark.needs("calls", "reminders", "devices", "pushes", "events")
def test_declining_a_reminders_call_snoozes_the_reminder(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    topic = top_level(client.sync())[0]
    r = client.test("POST", "/reminder", {"topic_id": topic["id"], "text": "Flight in an hour", "step": "nag",
                                          "top_step": "call"}, expect=201).body
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        call = client.test("POST", "/call", {"reminder_id": r["id"]}, expect=201)["call"]
        assert call["reminder_id"] == r["id"] and call["conversation_id"] == r["conversation_id"]
        assert call["direction"] == "incoming"
        wait_pushes(client, "call", 1)
        client.post(f"/calls/{call['id']}/decline", expect=204)
        over = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "ended")
        assert over["call"]["reason"] == "declined"
    wait_no_call(client)
    assert {"type": "cancel", "call_id": call["id"]} in [p["payload"] for p in wait_pushes(client, "cancel", 1)]
    deadline = time.monotonic() + 10
    while True:
        now = next(x for x in client.get("/reminders", params={"state": "all"}, expect=200)["reminders"]
                   if x["id"] == r["id"])
        if now["state"] == "snoozed":
            break
        assert time.monotonic() < deadline, now
        time.sleep(0.05)
    assert now["outcomes"][-1]["event"] == "declined"
    assert refused(client, f"/calls/{call['id']}/audio") == 404


@pytest.mark.needs("calls", "events")
def test_a_call_nobody_answers_ends_unanswered(client: Client) -> None:
    client.patch("/settings", {"escalation": {"ring_s": 1}}, expect=200)
    topic = top_level(client.sync())[0]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        call = client.test("POST", "/call", {"topic_id": topic["id"]}, expect=201)["call"]
        assert call["ring_s"] == 1
        over = events.until(lambda f: f["type"] == "call" and f["call"]["state"] == "ended", timeout=10)
        assert over["call"]["id"] == call["id"] and over["call"]["reason"] == "unanswered"
    wait_no_call(client)


@pytest.mark.needs("calls")
def test_a_calls_voice_effort_becomes_its_conversations(client: Client) -> None:
    _, child = child_topic(client)
    cid = client.start("hello", child["id"])["conversation"]["id"]
    client.wait_idle(cid)
    assert client.post("/calls", {"conversation_id": cid, "voice_effort": "extreme"}, expect=400)["error"] == "bad_request"
    call = client.post("/calls", {"conversation_id": cid, "voice_effort": "high"}, expect=201)["call"]
    assert client.conversation(cid)["voice_effort_override"] == "high"
    client.post(f"/calls/{call['id']}/decline", expect=204)
    wait_no_call(client)
    patched = client.patch(f"/conversations/{cid}", {"voice_effort_override": None}, expect=200)
    assert patched["voice_effort_override"] is None
