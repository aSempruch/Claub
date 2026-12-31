"""A call's voice copy is given its conversation as the user saw it (``call_transcript``), for every kind of call."""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from claude_assistant import call_transcript as ct
from claude_assistant.call_transcript import call_transcript
from claude_assistant.reach import Step
from tests.fakes import V2Harness, make_topics
from tests.test_app_voice import FakeSession, Harness, eventually

AT = datetime(2026, 11, 15, 9, 30).timestamp()


@pytest.fixture
def conv(store, tmp_path) -> str:
    make_topics(store, tmp_path)
    return store.conversations.create(store.topics.id_of("main"), "chat").id


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")


def test_the_shown_messages_come_in_order_with_speaker_and_time(store, conv) -> None:
    upload = store.messages.add_attachment("att_1", "ticket.pdf", "application/pdf", 10, "/x/ticket.pdf")
    store.messages.record(conv, "user", "chat", shown="Book Rome?", said="Book Rome?", at=AT,
                          attachments=[upload.id])
    store.messages.record(conv, "agent", "chat", shown="Booked for Friday.", said="Booked for Friday.", at=AT + 60)
    store.messages.record(conv, "notice", "chat", shown="Call, 2 minutes", notice="call", at=AT + 120)
    text = call_transcript(store.messages, conv, "main")
    assert text.startswith(ct.HEADING + "\n\n" + ct.INTRO + "\n\n")
    assert text.endswith(
        f"[{_stamp(AT)}] User: Book Rome?\n[attached: ticket.pdf]\n\n"
        f"[{_stamp(AT + 60)}] You (main): Booked for Friday.\n\n"
        f"[{_stamp(AT + 120)}] Claub notice: Call, 2 minutes"
    )
    assert ct.LEFT_OUT not in text


def test_hidden_messages_and_activity_are_left_out(store, conv) -> None:
    store.messages.record(conv, "user", "chat", shown="hi", said="hi", at=AT)
    store.messages.record(conv, "agent", "chat", said="SECRET NARRATION nobody was shown", at=AT + 1)
    store.messages.record(conv, "notice", "chat", shown="Read 3 files", notice="activity",
                          activity=json.dumps({"items": []}), at=AT + 2)
    store.messages.record(conv, "agent", "voice", said="a voice utterance", at=AT + 3)
    store.messages.record(conv, "agent", "chat", shown="hello", said="hello", at=AT + 4)
    text = call_transcript(store.messages, conv, "main")
    assert "SECRET" not in text and "Read 3 files" not in text and "utterance" not in text
    assert text.endswith(f"[{_stamp(AT)}] User: hi\n\n[{_stamp(AT + 4)}] You (main): hello")


def test_past_the_ceiling_the_middle_is_dropped_preserving_opening_request(store, conv) -> None:
    for n in range(30):
        store.messages.record(conv, "user", "chat", shown=f"M{n:02d} " + "x" * 10_000, said="x", at=AT + n)
    text = call_transcript(store.messages, conv, "main")
    assert len(text) <= ct.CEILING_TOKENS * ct.CHARS_PER_TOKEN
    body = text.split(ct.INTRO + "\n\n", 1)[1]
    parts = body.split("\n\n")
    assert parts[0].startswith(f"[{_stamp(AT)}] User: M00 ")
    assert parts[1] == ct.LEFT_OUT
    kept_tail = [int(line.split("User: M")[1][:2]) for line in parts[2:]]
    assert kept_tail == list(range(30 - len(kept_tail), 30)) and 10 < len(kept_tail) < 30


def test_a_huge_opening_message_is_bounded_so_recent_turns_fit(store, conv) -> None:
    store.messages.record(conv, "user", "chat", shown="GOAL " + "a" * 180_000, said="a", at=AT)
    for n in range(1, 10):
        store.messages.record(conv, "user", "chat", shown=f"R{n:02d} " + "b" * 10_000, said="b", at=AT + n)
    text = call_transcript(store.messages, conv, "main")
    assert len(text) <= ct.CEILING_TOKENS * ct.CHARS_PER_TOKEN
    assert "User: GOAL " in text
    assert ct.TRUNCATED_SUFFIX in text
    assert ct.LEFT_OUT in text
    assert "User: R09 " in text


def test_an_empty_conversation_has_no_transcript(store, conv) -> None:
    assert call_transcript(store.messages, conv, "main") == ""
    store.messages.record(conv, "agent", "chat", said="only said", at=AT)
    assert call_transcript(store.messages, conv, "main") == ""


# --- Every kind of call gets it ---


def _record_builds(monkeypatch, runtime) -> list[tuple[str, str]]:
    """The real ``build_voice_process``, with the process factory recording each voice copy's conversation and context."""
    built: list[tuple[str, str]] = []

    def factory(agent, conv, *, voice, debug, call_context):
        assert voice
        built.append((conv, call_context))
        return MagicMock()

    if "build_voice_process" in vars(runtime.builder):  # a harness that stubs it
        monkeypatch.delattr(runtime.builder, "build_voice_process")
    monkeypatch.setattr(runtime.builder, "process_factory", factory)
    return built


@pytest.fixture
def v2(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")
    FakeSession.made = []
    FakeSession.opening_s = 0.0
    from claude_assistant import voice_calls
    harness = V2Harness(tmp_path, monkeypatch, webpush=True)
    monkeypatch.setattr(voice_calls, "VoiceSession", FakeSession)
    yield harness
    harness.close()


def _chat(store, topic_id: str) -> str:
    cid = store.conversations.create(topic_id, "chat", link=("app", None), title="Rome").id
    store.messages.record(cid, "user", "chat", shown="Plan Rome", said="Plan Rome")
    store.messages.record(cid, "agent", "chat", shown="Friday works.", said="Friday works.")
    return cid


def _has_chat(context: str) -> bool:
    return context.index("User: Plan Rome") < context.index("You (main): Friday works.")


def test_an_outgoing_app_call_in_a_conversation_gets_it(v2, monkeypatch) -> None:
    built = _record_builds(monkeypatch, v2.core.runtime)
    cid = _chat(v2.store, v2.topic())
    assert v2.post("/calls", {"conversation_id": cid}).status_code == 201
    eventually(lambda: built)
    assert built[0][0] == cid and _has_chat(built[0][1])


def test_a_call_to_a_topic_starts_with_an_empty_transcript(v2, monkeypatch) -> None:
    built = _record_builds(monkeypatch, v2.core.runtime)
    _chat(v2.store, v2.topic())  # another conversation of the topic is not this call's
    call = v2.post("/calls", {"topic_id": v2.topic()}).json()["call"]
    eventually(lambda: built)
    assert built[0] == (call["conversation_id"], "")


def test_a_reminders_incoming_call_gets_it(v2, monkeypatch) -> None:
    built = _record_builds(monkeypatch, v2.core.runtime)
    v2.client.put("/app/v2/devices/phone", headers=v2.headers, json={
        "kind": "fcm", "token": "tok-phone", "name": "Pixel 9", "capabilities": ["calls"]})
    cid = _chat(v2.store, v2.topic())
    v2.store.topics.set_setting(v2.topic(), "ceiling", "call", actor="test")
    v2.run(v2.core.reach_engine.reach_user, "main", "Flight in an hour", step=Step.CALL, reminder=True, top_step=None,
           conversation=cid)
    eventually(lambda: built)
    assert built[0][0] == cid and _has_chat(built[0][1])


def test_an_agent_started_call_gets_its_conversation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")
    h = Harness(tmp_path, monkeypatch, discord=False)
    try:
        h.set_ring_s(1)
        built = _record_builds(monkeypatch, h.core.runtime)
        cid = h.run(h.app.post_new_conversation, "main", h.core.runtime.new_conversation("main", "chat"),
                    "Plan Rome", kind="chat", title_source="Plan Rome")
        h.core.runtime.store.messages.record(cid, "agent", "chat", shown="Friday works.", said="Friday works.")

        async def call() -> None:
            await h.core.voice.start_voice("main", "Ask about the trip", cid)

        h.client.portal.start_task_soon(call)
        eventually(lambda: built and FakeSession.made and FakeSession.made[0].prompt is not None)
        assert built[0][0] == cid and "Friday works." in built[0][1]
        assert FakeSession.made[0].prompt == "Ask about the trip"
    finally:
        h.close()


def test_a_recap_uses_its_own_heading(store, conv) -> None:
    store.messages.record(conv, "user", "chat", shown="Book Rome?", said="Book Rome?", at=AT)
    text = call_transcript(store.messages, conv, "main", heading=ct.RECAP_HEADING, intro=ct.RECAP_INTRO)
    assert text.startswith(ct.RECAP_HEADING + "\n\n" + ct.RECAP_INTRO + "\n\n")
    assert ct.HEADING not in text and text.endswith("User: Book Rome?")
