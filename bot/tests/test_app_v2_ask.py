"""Protocol v2, slice 6: the quick question socket (spec section 10), by topic, by conversation, or routed."""
from __future__ import annotations

import pytest

from tests.fakes import V2Harness, v2_valid
from tests.test_app_v2_send import wait_for
from tests.test_app_connector import FakeVoiceServer, _ask_frames, _say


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


def _ask(h: V2Harness, query: str = "") -> list:
    with h.client.websocket_connect("/app/v2/ask" + query, headers=h.headers) as ws:
        _say(ws)
        return _ask_frames(ws)


def _json(frames: list) -> list[dict]:
    return [f for f in frames if isinstance(f, dict)]


def test_a_question_to_a_topic_is_a_new_quick_conversation_there_spoken_with_its_voice(h, voice) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    h.store.topics.set_setting(child.id, "voice", {"name": "ember"}, actor="test")
    frames = _ask(h, f"?topic={child.id}")
    texts = _json(frames)
    for frame in texts:
        v2_valid("AskFrame", frame)
    final = next(f for f in texts if f["type"] == "final")
    assert final["text"] == "what time is it" and final["routed"] is None
    conversation = h.get(f"/conversations/{final['conversation_id']}").json()
    assert conversation["origin"] == "quick" and conversation["topic_id"] == child.id
    messages = h.get(f"/conversations/{final['conversation_id']}/messages").json()["messages"]
    asked = next(m for m in messages if m["role"] == "user")
    assert asked["id"] == final["message_id"] and asked["source"] == "ask" and asked["text"] == "what time is it"
    assert asked["turn_id"] is not None and asked["client_id"].startswith("ask-")
    done = texts[-1]
    assert done["type"] == "done" and done["status"] == "replied"
    assert done["message"] == next(m for m in messages if m["role"] == "agent")
    assert "".join(f["text"] for f in texts if f["type"] == "reply_text").strip() == done["message"]["text"]
    assert any(isinstance(f, int) for f in frames), "the reply is spoken"
    assert voice.spoken


def test_a_question_without_a_topic_is_routed_and_final_says_where(h, voice) -> None:
    research = h.topic("research")
    h.router.decisions.append({"topic_id": research, "conversation_id": None, "reason": "It is about research.",
                               "fail": False})
    texts = _json(_ask(h))
    final = next(f for f in texts if f["type"] == "final")
    v2_valid("AskFinal", final)
    assert final["routed"] == {"topic_id": research, "conversation_id": final["conversation_id"],
                               "continued": False, "reason": "It is about research."}
    assert h.get(f"/conversations/{final['conversation_id']}").json()["topic_id"] == research
    assert texts[-1]["status"] == "replied"


def test_a_question_continues_a_conversation_and_one_into_a_running_turn_steers_it(h, voice) -> None:
    sent = h.post("/conversations", {"topic_id": h.topic(), "client_id": "c1", "text": "hello"}).json()
    cid = sent["conversation"]["id"]
    wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "idle")
    texts = _json(_ask(h, f"?conversation={cid}"))
    final = next(f for f in texts if f["type"] == "final")
    assert final["conversation_id"] == cid and final["routed"] is None
    assert texts[-1]["type"] == "done" and texts[-1]["status"] == "replied"
    assert texts[-1]["message"]["conversation_id"] == cid

    h.scripts.set(cid, [{"outcome": "reply", "run_s": 1.5}])
    h.post(f"/conversations/{cid}/messages", {"client_id": "c2", "text": "think about it"})
    wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "running")
    texts = _json(_ask(h, f"?conversation={cid}"))
    assert texts[-1] == {"type": "done", "status": "silent", "message": None}
    asked = next(f for f in texts if f["type"] == "final")
    wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "idle")
    stored = next(m for m in h.get(f"/conversations/{cid}/messages").json()["messages"]
                  if m["id"] == asked["message_id"])
    assert stored["steered"] is True


def test_what_cannot_be_asked_is_refused_at_the_upgrade(h, voice) -> None:
    closed = h.store.topics.create_child(h.topic(), "Old", actor="test")
    h.store.topics.close(closed.id, actor="test")
    for query in ("?topic=t_none", "?conversation=c_none", f"?topic={closed.id}",
                  f"?topic={h.store.topics.root().id}"):
        with pytest.raises(Exception):
            with h.client.websocket_connect("/app/v2/ask" + query, headers=h.headers):
                pass
    with pytest.raises(Exception):
        with h.client.websocket_connect("/app/v2/ask"):
            pass


def test_nothing_heard_ends_without_a_conversation(h, voice) -> None:
    with h.client.websocket_connect(f"/app/v2/ask?topic={h.topic()}", headers=h.headers) as ws:
        ws.send_json({"type": "end"})
        frames = _ask_frames(ws)
    assert frames == [{"type": "ended", "reason": "no_speech"}]
    assert h.get("/conversations", params={"topic": h.topic(), "scope": "all"}).json()["conversations"] == []
