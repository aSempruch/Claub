"""Group F: the quick question (spec section 10): speech in, a spoken reply out, in a topic's conversation."""
import json
import math
import struct
import time

import pytest
from websockets.exceptions import ConnectionClosed, InvalidStatus

from client import Client, top_level, validate


def speech(frames: int = 12) -> list[bytes]:
    """20 ms frames (16 kHz mono) of a loud 440 Hz tone."""
    return [struct.pack("<320h", *(int(8000 * math.sin(2 * math.pi * 440 * (f * 320 + i) / 16000))
                                   for i in range(320))) for f in range(frames)]


def ask(client: Client, query: str = "", *, say: bool = True) -> tuple[list[dict], int]:
    """One question: the text frames (validated) and how many audio frames came back."""
    ws = client.socket("/ask" + query)
    frames: list[dict] = []
    audio = 0
    try:
        if say:
            for frame in speech():
                ws.send(frame)
        ws.send(json.dumps({"type": "end"}))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                data = ws.recv(timeout=max(0.01, deadline - time.monotonic()))
            except ConnectionClosed:
                break
            if isinstance(data, str):
                frame = json.loads(data)
                validate("AskFrame", frame, f"/ask frame {frame.get('type')}")
                frames.append(frame)
            else:
                audio += 1
    finally:
        ws.close()
    return frames, audio


@pytest.mark.needs("ask", "run")
def test_a_question_to_a_topic_is_heard_answered_and_spoken(client: Client) -> None:
    assert "ask" in client.sync()["server"]["capabilities"]
    topic = top_level(client.sync())[1]
    client.test("POST", "/voice", {"transcript": "what time is it"}, expect=200)
    frames, audio = ask(client, f"?topic={topic['id']}")
    types = [f["type"] for f in frames]
    assert "partial" in types and types[-1] == "done" and types.index("final") < types.index("done")
    final = next(f for f in frames if f["type"] == "final")
    assert final["text"] == "what time is it" and final["routed"] is None
    conversation = client.conversation(final["conversation_id"])
    assert conversation["origin"] == "quick" and conversation["topic_id"] == topic["id"]
    messages = client.messages(final["conversation_id"])["messages"]
    asked = next(m for m in messages if m["role"] == "user")
    assert asked["id"] == final["message_id"] and asked["text"] == "what time is it" and asked["source"] == "ask"
    done = frames[-1]
    assert done["status"] == "replied" and done["message"] == next(m for m in messages if m["role"] == "agent")
    assert "".join(f["text"] for f in frames if f["type"] == "reply_text").strip() == done["message"]["text"]
    assert audio > 0, "the reply is spoken"


@pytest.mark.needs("ask", "route", "run")
def test_a_question_without_a_topic_is_routed_and_final_says_where(client: Client) -> None:
    topic = top_level(client.sync())[1]
    client.test("POST", "/route", {"topic_id": topic["id"], "conversation_id": None, "reason": "It is about that."},
                expect=200)
    frames, _ = ask(client)
    final = next(f for f in frames if f["type"] == "final")
    assert final["routed"] == {"topic_id": topic["id"], "conversation_id": final["conversation_id"],
                               "continued": False, "reason": "It is about that."}
    assert client.conversation(final["conversation_id"])["topic_id"] == topic["id"]
    assert frames[-1]["type"] == "done" and frames[-1]["status"] == "replied"


@pytest.mark.needs("ask", "send", "run")
def test_a_question_continues_the_conversation_given(client: Client) -> None:
    topic = top_level(client.sync())[0]
    cid = client.start("hello", topic["id"])["conversation"]["id"]
    client.wait_idle(cid)
    frames, _ = ask(client, f"?conversation={cid}")
    final = next(f for f in frames if f["type"] == "final")
    assert final["conversation_id"] == cid and final["routed"] is None
    assert frames[-1]["status"] == "replied" and frames[-1]["message"]["conversation_id"] == cid
    assert client.conversation(cid)["origin"] == "chat"


@pytest.mark.needs("ask", "run")
def test_a_failed_turn_ends_failed_with_its_notice(client: Client) -> None:
    topic = top_level(client.sync())[0]
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "fail", "text": "boom"}]}, expect=200)
    frames, _ = ask(client, f"?topic={topic['id']}")
    done = frames[-1]
    assert done["type"] == "done" and done["status"] == "failed"
    assert done["message"]["role"] == "notice" and done["message"]["kind"] == "failure"


@pytest.mark.needs("ask")
def test_nothing_heard_or_not_understood_ends_before_a_conversation(client: Client) -> None:
    topic = top_level(client.sync())[0]
    frames, _ = ask(client, f"?topic={topic['id']}", say=False)
    assert frames == [{"type": "ended", "reason": "no_speech"}]
    client.test("POST", "/voice", {"recognition": "error"}, expect=200)
    frames, _ = ask(client, f"?topic={topic['id']}")
    assert frames[-1] == {"type": "ended", "reason": "error"}
    listed = client.get("/conversations", params={"topic": topic["id"], "scope": "all"}, expect=200)
    assert listed["conversations"] == []


@pytest.mark.needs("ask", "topics.close", "topics.create")
def test_what_cannot_be_asked_is_refused_at_the_upgrade(client: Client) -> None:
    sync = client.sync()
    parent = top_level(sync)[0]
    old = client.post("/topics", {"parent_id": parent["id"], "title": "Old"}, expect=201).body
    client.post(f"/topics/{old['id']}/close", expect=200)
    root = next(t for t in sync["topics"] if t["parent_id"] is None)
    for query, status in (("?topic=t_nowhere", 404), ("?conversation=c_nowhere", 404), (f"?topic={old['id']}", 409),
                          (f"?topic={root['id']}", 400)):
        with pytest.raises(InvalidStatus) as exc:
            client.socket("/ask" + query).close()
        assert exc.value.response.status_code == status, query


@pytest.mark.needs("speech", "run")
def test_a_reply_is_spoken_as_16_khz_pcm_and_a_question_is_not(client: Client) -> None:
    assert "speech" in client.sync()["server"]["capabilities"]
    topic = top_level(client.sync())[1]
    started = client.start("turn the lights off", topic["id"])
    cid = started["conversation"]["id"]
    client.wait_idle(cid)
    messages = client.messages(cid)["messages"]
    reply = next(m for m in messages if m["role"] == "agent")
    spoken = client.get(f"/messages/{reply['id']}/speech", expect=200)
    assert spoken.headers["content-type"].startswith("audio/L16") and "rate=16000" in spoken.headers["content-type"]
    assert len(spoken.content) > 0 and len(spoken.content) % 2 == 0
    asked = next(m for m in messages if m["role"] == "user")
    client.get(f"/messages/{asked['id']}/speech", expect=400)
    client.get("/messages/m_404404/speech", expect=404)
