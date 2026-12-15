"""Protocol v2 (2.31): ``GET /messages/{id}/speech``, a stored reply spoken in its topic's voice (the watch plays it)."""
from __future__ import annotations

import pytest

from tests.fakes import V2Harness
from tests.test_app_v2_send import wait_for
from tests.test_app_connector import FakeVoiceServer


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, max_processes=2)
    yield harness
    harness.close()


@pytest.fixture
def voice(h, monkeypatch):
    server = FakeVoiceServer()
    h.run(server.start)
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", server.url)
    yield server
    h.run(server.stop)


def _replied(h: V2Harness, topic_id: str) -> tuple[str, dict]:
    sent = h.post("/conversations", {"topic_id": topic_id, "client_id": "c1", "text": "lights off"}).json()
    cid = sent["conversation"]["id"]
    wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "idle")
    messages = h.get(f"/conversations/{cid}/messages").json()["messages"]
    return cid, next(m for m in messages if m["role"] == "agent")


def test_a_reply_is_spoken_as_16_khz_mono_in_its_topics_voice(h, voice) -> None:
    child = h.store.topics.create_child(h.topic(), "Home", actor="test")
    h.store.topics.set_setting(child.id, "voice", {"name": "ember"}, actor="test")
    _, reply = _replied(h, child.id)
    response = h.get(f"/messages/{reply['id']}/speech")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/L16")
    assert "rate=16000" in response.headers["content-type"]
    # The fake voice server renders 0.1 s of 24 kHz per text: 0.1 s of 16 kHz mono s16le is 3200 bytes.
    assert len(response.content) >= 3200 and len(response.content) % 2 == 0
    assert " ".join("".join(voice.spoken).split()) == " ".join(reply["text"].split())
    assert voice.tts_query.get("voice") == "ember"
    assert "speech" in h.get("/sync").json()["server"]["capabilities"]


def test_what_cannot_be_spoken_is_refused(h, voice) -> None:
    _, reply = _replied(h, h.topic())
    messages = h.get(f"/conversations/{reply['conversation_id']}/messages").json()["messages"]
    asked = next(m for m in messages if m["role"] == "user")
    assert h.get(f"/messages/{asked['id']}/speech").status_code == 400
    assert h.get("/messages/m_999999/speech").status_code == 404
    assert h.get("/messages/nonsense/speech").status_code == 404


def test_a_silent_reply_says_nothing(h, voice) -> None:
    cid, reply = _replied(h, h.topic())
    stored = h.store.messages.record(cid, "agent", "chat", shown="[SILENCE]")
    response = h.get(f"/messages/m_{stored.id}/speech")
    assert response.status_code == 204 and response.content == b""


def test_without_a_voice_server_there_is_no_speech(h, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_VOICE_SERVER_URL", raising=False)
    _, reply = _replied(h, h.topic())
    response = h.get(f"/messages/{reply['id']}/speech")
    assert response.status_code == 503 and response.json()["error"] == "voice_unavailable"
    assert "speech" not in h.get("/sync").json()["server"]["capabilities"]
