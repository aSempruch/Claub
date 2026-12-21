"""Protocol v2, slice 6: calls (spec section 9) and their pushes (section 12), keyed on conversations and topics."""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest
from starlette.websockets import WebSocketDisconnect

from claude_assistant import voice_calls
from claude_assistant.reach import Step
from tests.fakes import V2Harness, v2_valid
from tests.test_app_voice import FakeSession, _tone_frame, eventually

PHONE = {"kind": "fcm", "token": "tok-phone", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}
TABLET = {"kind": "fcm", "token": "tok-tablet", "name": "Tablet", "capabilities": ["silent_push"]}


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")
    FakeSession.made = []
    FakeSession.opening_s = 0.0
    harness = V2Harness(tmp_path, monkeypatch, webpush=True)
    monkeypatch.setattr(voice_calls, "VoiceSession", FakeSession)
    monkeypatch.setattr(harness.core.runtime.builder, "build_voice_process", lambda agent, conv: MagicMock())
    yield harness
    harness.close()


def _put(h: V2Harness, device_id: str, body: dict) -> None:
    assert h.client.put(f"/app/v2/devices/{device_id}", json=body, headers=h.headers).status_code == 200


def _audio(h: V2Harness, call_id: str):
    return h.client.websocket_connect(f"/app/v2/calls/{call_id}/audio", headers=h.headers)


def _pushed(h: V2Harness, type_: str) -> list[tuple[str, dict]]:
    return [(token, data) for token, data, _ in h.push.sent if data["type"] == type_]


def _conversation(h: V2Harness, topic_id: str) -> str:
    cid = h.store.conversations.create(topic_id, "chat", link=("app", None), title="Rome").id
    h.store.messages.record(cid, "agent", "chat", shown="hello", said="hello")
    return cid


def _ring(h: V2Harness, cid: str):
    """A reminder in *cid* whose first step rings; returns it and the v2 call push."""
    h.store.topics.set_setting(h.store.conversations.get(cid).topic_id, "ceiling", "call", actor="test")
    r = h.run(h.core.reach_engine.reach_user, "main", "Flight in an hour", step=Step.CALL, reminder=True, top_step=None,
              conversation=cid)
    eventually(lambda: _pushed(h, "call"))
    return r, _pushed(h, "call")


def test_the_capabilities_say_calls_and_ask_when_voice_is_configured(h, monkeypatch) -> None:
    assert {"calls", "ask"} <= set(h.get("/sync").json()["server"]["capabilities"])
    monkeypatch.delenv("CLAUB_VOICE_SERVER_URL")
    assert not {"calls", "ask"} & set(h.get("/sync").json()["server"]["capabilities"])
    r = h.post("/calls", {"topic_id": h.topic()})
    assert r.status_code == 503 and r.json()["error"] == "unavailable"
    assert h.get("/conversations", params={"topic": h.topic(), "scope": "all"}).json()["conversations"] == []


def test_a_call_to_a_topic_is_in_a_new_voice_conversation_there(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    r = h.post("/calls", {"topic_id": child.id})
    assert r.status_code == 201, r.text
    v2_valid("CallResponse", r.json())
    call = r.json()["call"]
    assert call["id"].startswith("call_") and len(call["id"]) == 17
    assert call["topic_id"] == child.id and call["title"] == "Trips" and call["direction"] == "outgoing"
    assert call["state"] == "ringing" and call["reason"] is None and call["reminder_id"] is None
    assert call["ring_s"] == 45 and abs(call["started_at"] - time.time()) < 5
    conversation = h.get(f"/conversations/{call['conversation_id']}").json()
    assert conversation["origin"] == "voice" and conversation["topic_id"] == child.id
    assert h.get("/calls/current").json() == {"call": call} and h.get("/sync").json()["call"] == call
    assert _pushed(h, "call") == []  # the user is calling: nothing rings

    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as events, _audio(h, call["id"]) as ws:
        assert ws.receive_json() == {"type": "connected"}
        session = FakeSession.made[0]
        assert h.core.voice.voice_session is session
        ws.send_bytes(_tone_frame())
        eventually(lambda: len(session.heard) == 1)
        ws.send_text(json.dumps({"type": "hangup"}))
        assert ws.receive_json() == {"type": "ended", "reason": "hangup"}
        frames = []
        while not frames or frames[-1]["call"]["state"] != "ended":
            frame = events.receive_json()
            if frame["type"] == "call":
                v2_valid("CallFrame", frame)
                frames.append(frame)
        assert frames[-1]["call"]["id"] == call["id"] and frames[-1]["call"]["reason"] == "hangup"
    eventually(lambda: h.core.voice.voice_session is None)
    assert h.get("/calls/current").json() == {"call": None}
    last = h.get(f"/conversations/{call['conversation_id']}/messages").json()["messages"][-1]
    assert last["role"] == "notice" and last["kind"] == "call" and last["text"].startswith("Call, ")


def test_a_call_continues_the_conversation_given_and_checks_what_it_is_asked(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    cid = _conversation(h, child.id)
    assert h.post("/calls", {}).status_code == 400
    assert h.post("/calls", {"topic_id": h.store.topics.root().id}).status_code == 400
    assert h.post("/calls", {"topic_id": "t_none"}).status_code == 404
    assert h.post("/calls", {"conversation_id": "c_none"}).status_code == 404
    _put(h, "tablet", TABLET)
    refused = h.post("/calls", {"conversation_id": cid, "device_id": "tablet"})
    assert refused.status_code == 403 and refused.json()["error"] == "no_calls"
    closed = h.store.topics.create_child(h.topic(), "Old", actor="test")
    h.store.topics.close(closed.id, actor="test")
    assert h.post("/calls", {"topic_id": closed.id}).json()["error"] == "topic_closed"
    assert h.get("/calls/current").json() == {"call": None}
    h.store.conversations.trash(cid)
    call = h.post("/calls", {"conversation_id": cid}).json()["call"]
    assert h.get(f"/conversations/{cid}").json()["trashed_at"] is None, "a call into the trash restores it"
    assert call["conversation_id"] == cid and call["topic_id"] == child.id and call["title"] == "Trips"
    busy = h.post("/calls", {"topic_id": h.topic()})
    assert busy.status_code == 409 and busy.json()["error"] == "call_in_progress"
    assert busy.json()["details"]["call"]["id"] == call["id"]
    assert h.post(f"/calls/{call['id']}/decline").status_code == 204
    eventually(lambda: h.core.voice.voice_session is None)
    assert h.post(f"/calls/{call['id']}/decline").status_code == 404
    with pytest.raises(Exception):
        with _audio(h, call["id"]):
            pass


def test_a_calls_voice_effort_is_kept_and_its_voice_copy_runs_on_it(h, monkeypatch) -> None:
    """2.38: ``voice_effort`` is the conversation's voice effort from then on, and the voice copy is built on it."""
    efforts: list[str] = []
    monkeypatch.setattr(h.core.runtime.builder, "build_voice_process", lambda agent, conv: (
        efforts.append(h.core.runtime.models.conversation_voice_effort(conv)), MagicMock())[1])
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    cid = _conversation(h, child.id)
    bad = h.post("/calls", {"conversation_id": cid, "voice_effort": "extreme"})
    assert bad.status_code == 400 and bad.json()["error"] == "bad_request"
    call = h.post("/calls", {"conversation_id": cid, "voice_model": "sonnet", "voice_effort": "high"}).json()["call"]
    got = h.get(f"/conversations/{cid}").json()
    assert (got["voice_model_override"], got["voice_effort_override"]) == ("sonnet", "high")
    with _audio(h, call["id"]) as ws:
        assert ws.receive_json() == {"type": "connected"}
        eventually(lambda: efforts == ["high"])
        ws.send_text(json.dumps({"type": "hangup"}))
        assert ws.receive_json() == {"type": "ended", "reason": "hangup"}
    eventually(lambda: h.core.voice.voice_session is None)
    made = h.post("/calls", {"topic_id": child.id, "voice_effort": "low"}).json()["call"]
    assert h.get(f"/conversations/{made['conversation_id']}").json()["voice_effort_override"] == "low"
    assert h.post(f"/calls/{made['id']}/decline").status_code == 204


def test_a_calls_voice_model_is_kept_on_its_conversation_before_the_call_starts(h, monkeypatch) -> None:
    """2.36: ``voice_model`` (the long-pressed call button's picker) is the conversation's voice model from then on,
    already set when the voice copy is built, for a conversation and for a topic's new one."""
    built: list[str | None] = []
    monkeypatch.setattr(h.core.runtime.builder, "build_voice_process", lambda agent, conv: (
        built.append(h.store.conversations.get(conv).voice_model_override), MagicMock())[1])
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    cid = _conversation(h, child.id)
    blank = h.post("/calls", {"conversation_id": cid, "voice_model": " "})
    assert blank.status_code == 400 and blank.json()["error"] == "bad_request"
    assert h.get("/calls/current").json() == {"call": None}
    call = h.post("/calls", {"conversation_id": cid, "voice_model": "sonnet"}).json()["call"]
    assert h.get(f"/conversations/{cid}").json()["voice_model_override"] == "sonnet"
    with _audio(h, call["id"]) as ws:
        assert ws.receive_json() == {"type": "connected"}
        eventually(lambda: built == ["sonnet"])
        ws.send_text(json.dumps({"type": "hangup"}))
        assert ws.receive_json() == {"type": "ended", "reason": "hangup"}
    eventually(lambda: h.core.voice.voice_session is None)
    made = h.post("/calls", {"topic_id": child.id, "voice_model": "haiku"}).json()["call"]
    assert made["conversation_id"] != cid
    assert h.get(f"/conversations/{made['conversation_id']}").json()["voice_model_override"] == "haiku"
    assert h.get(f"/conversations/{cid}").json()["voice_model_override"] == "sonnet"
    assert h.post(f"/calls/{made['id']}/decline").status_code == 204


def test_a_reminders_call_rings_the_devices_that_can_carry_calls_in_its_conversation(h) -> None:
    _put(h, "phone", PHONE)
    _put(h, "tablet", TABLET)
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    cid = _conversation(h, child.id)
    r, rings = _ring(h, cid)
    assert [token for token, _ in rings] == ["tok-phone"]
    v2 = rings[0][1]
    v2_valid("CallPush", v2)
    call = h.get("/calls/current").json()["call"]
    assert call["direction"] == "incoming" and call["reminder_id"] == r.id and call["conversation_id"] == cid
    assert v2 == {"type": "call", "call_id": call["id"], "conversation_id": cid, "topic_id": child.id,
                  "topic_title": "Trips", "topic_path": "Main › Trips", "topic_colors": "red,red", "topic_emoji": "", "topic_icon": "",
                  "avatar_url": "", "ring_s": "45"}
    assert h.reach.get(r.id).step is Step.CALL

    with _audio(h, call["id"]) as ws:  # the first device to open the audio socket answers
        assert ws.receive_json() == {"type": "connected"}
        eventually(lambda: len(_pushed(h, "cancel")) == 2)
        cancels = _pushed(h, "cancel")
        assert sorted(token for token, _ in cancels) == ["tok-phone", "tok-tablet"]
        assert all(data == {"type": "cancel", "call_id": call["id"]} for _, data in cancels)
        with _audio(h, call["id"]) as again:  # a socket opened again (a phone that changed networks) takes over
            assert again.receive_json() == {"type": "connected"}
            with pytest.raises(WebSocketDisconnect):  # the first is closed without "ended"
                ws.receive_json()
            again.send_text(json.dumps({"type": "hangup"}))
            assert again.receive_json() == {"type": "ended", "reason": "hangup"}
    eventually(lambda: h.core.voice.voice_session is None)
    eventually(lambda: [o.event for o in h.reach.get(r.id).outcomes][-1] == "seen")


def test_declining_a_reminders_call_snoozes_the_reminder_and_stops_the_ringing(h) -> None:
    _put(h, "phone", PHONE)
    r, rings = _ring(h, _conversation(h, h.topic()))
    call_id = rings[0][1]["call_id"]
    assert h.post(f"/calls/{call_id}/decline").status_code == 204
    eventually(lambda: h.reach.get(r.id).state == "snoozed")
    eventually(lambda: ("tok-phone", {"type": "cancel", "call_id": call_id}) in _pushed(h, "cancel"))
    eventually(lambda: h.core.voice.voice_session is None)
    assert h.get("/calls/current").json() == {"call": None}


def test_a_calls_voice_is_its_topics(h, monkeypatch) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    h.store.topics.set_setting(child.id, "voice", {"name": "ember"}, actor="test")
    cid = _conversation(h, child.id)
    assert h.core.voice.speech_server("main", cid)[1] == "ember"
    assert h.core.voice.speech_server("main")[1] != "ember"


def test_a_call_that_fails_during_setup_is_ended_and_does_not_hide_the_next(h, monkeypatch) -> None:
    def broken(agent, conv):
        raise RuntimeError("no process")

    monkeypatch.setattr(h.core.runtime.builder, "build_voice_process", broken)
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as events:
        r = h.post("/calls", {"topic_id": h.topic()})
        assert r.status_code == 503 and r.json()["error"] == "unavailable"
        assert h.get("/calls/current").json() == {"call": None}
        frames = []
        while not frames or frames[-1]["call"]["state"] != "ended":
            frame = events.receive_json()
            if frame["type"] == "call":
                frames.append(frame)
        assert frames[-1]["call"]["reason"] == "error"
    assert h.get("/sync").json()["call"] is None and h.core.voice.voice_session is None
    monkeypatch.setattr(h.core.runtime.builder, "build_voice_process", lambda agent, conv: MagicMock())
    call = h.post("/calls", {"topic_id": h.topic()}).json()["call"]
    assert h.get("/calls/current").json()["call"]["id"] == call["id"]
    assert h.post(f"/calls/{call['id']}/decline").status_code == 204
    eventually(lambda: h.core.voice.voice_session is None)
