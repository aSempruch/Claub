"""No speech content in the logs: a call's, a quick question's and a dictation's transcripts, replies and audio
stay out.

Each test runs the real speech clients (``SttStream``, ``synthesize_stream``) against the fake voice
server with distinctive marker words in what is said and what is spoken, captures every log record at
DEBUG, and checks that no marker appears in any of them (message, arguments or traceback). Each also
checks the markers really went through, so the test cannot pass by saying nothing.
"""
from __future__ import annotations

import asyncio
import logging
import time

import pytest

from claude_assistant import message_router, thread_titles
from claude_assistant.message_router import TopicCandidate
from claude_assistant.turn_events import TextDelta, TurnResult
from claude_assistant.voice import SILENCE, VoiceSession
from tests.fakes import V2Harness
from tests.test_app_connector import FakeVoiceServer, _ask_frames, _say
from tests.test_voice import FakeAudio, voice_endpoint

HEARD = ("zanzibar", "quokka")          # what the user says (the STT partial and final)
SPOKEN = ("periwinkle", "marmoset")     # what the agent says aloud (the TTS sentences)
MARKERS = HEARD + SPOKEN


def leaked(caplog) -> list[str]:
    """Every captured log line that holds a marker, formatted as a handler would write it."""
    out = []
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    for record in caplog.records:
        line = formatter.format(record).lower()  # message, arguments and any traceback
        if any(marker in line for marker in MARKERS):
            out.append(line)
    return out


class PlayingAudio(FakeAudio):
    """Plays a source to its end, as a call's player does."""

    def play(self, source, after=None):
        super().play(source, after)

        async def drain() -> None:
            while self.playing and source.read():
                await asyncio.sleep(0)
            self.playing = False
            if after is not None:
                after(None)

        asyncio.get_running_loop().create_task(drain())


class SpeakingProcess:
    """A voice copy whose reply to what it heard streams two sentences of the spoken markers."""

    workspace = "/tmp/voice-workspace"

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def start(self, session_id=None):
        pass

    async def send_message(self, text, on_event=None, **_):
        self.messages.append(text)
        if "voice channel has ended" in text:
            return TurnResult("The user talked about a zanzibar trip; I said periwinkle.")
        if "The user said:" not in text:
            return TurnResult(SILENCE)
        reply = "Periwinkle is a colour. A marmoset is a monkey."
        for piece in ("Periwinkle is a col", "our. A marmoset ", "is a monkey."):
            if on_event is not None:
                on_event(TextDelta(piece))
            await asyncio.sleep(0)
        return TurnResult(reply)

    async def interrupt(self):
        return False

    async def stop(self):
        pass


async def _until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_a_call_logs_no_transcript_reply_or_handoff(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    server = FakeVoiceServer()
    server.partial = "zanzibar"
    server.transcript = "zanzibar quokka"
    await server.start()
    records: list[tuple[str, str]] = []
    reports: list[str] = []

    async def report(name, text):
        reports.append(text)
        return "ok"

    process = SpeakingProcess()
    audio = PlayingAudio()
    session = VoiceSession(
        agent_name="main", endpoint=voice_endpoint(audio), process=process,
        speech_url=server.url, voice="ember", report=report,
        record=lambda role, text: records.append((role, text)),
    )
    try:
        await session.start("Talk to me")
        packet = b"\xe8\x03" * 1920  # 20 ms of loud 48 kHz stereo
        for _ in range(40):
            session._accept_audio(packet)
            await asyncio.sleep(0)
        await _until(lambda: server.stt_bytes > 0)
        session._queue_utterance()
        await _until(lambda: any("The user said:" in m for m in process.messages)
                     and len(server.spoken) >= 2 and not audio.playing and session._turn.done())
        await session.stop()
    finally:
        await server.stop()

    # The markers went everywhere they belong: the voice copy, the speech server, the archive, the handoff.
    assert any("zanzibar quokka" in m for m in process.messages)
    assert "periwinkle" in " ".join(server.spoken).lower() and "marmoset" in " ".join(server.spoken).lower()
    assert ("user", "zanzibar quokka") in records and any("Periwinkle" in text for _, text in records)
    assert "zanzibar" in reports[0]
    assert caplog.records, "nothing was logged at all"
    assert leaked(caplog) == []


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, max_processes=2)
    yield harness
    harness.close()


@pytest.fixture
def voice(h, monkeypatch):
    server = FakeVoiceServer()
    server.partial = "zanzibar"
    server.transcript = "zanzibar quokka periwinkle marmoset"  # the fake agent replies "reply to <question>"
    h.run(server.start)
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", server.url)
    yield server
    h.run(server.stop)


@pytest.mark.parametrize("routed", [False, True])
def test_a_quick_question_logs_no_transcript_or_reply(h, voice, caplog, routed) -> None:
    caplog.set_level(logging.DEBUG)
    if routed:
        h.router.decisions.append({"topic_id": h.topic(), "conversation_id": None, "reason": "fits", "fail": False})
    query = "" if routed else f"?topic={h.topic()}"
    with h.client.websocket_connect("/app/v2/ask" + query, headers=h.headers) as ws:
        _say(ws)
        frames = _ask_frames(ws)
    texts = [f for f in frames if isinstance(f, dict)]
    assert any(f["type"] == "partial" and f["text"] == "zanzibar" for f in texts)
    assert next(f for f in texts if f["type"] == "final")["text"] == voice.transcript
    assert texts[-1]["type"] == "done" and texts[-1]["status"] == "replied"
    assert "periwinkle" in " ".join(voice.spoken).lower(), "the reply was spoken"
    assert caplog.records
    assert leaked(caplog) == []


def test_a_router_answer_that_is_no_decision_is_not_quoted(monkeypatch) -> None:
    async def triage(text, model, **_):
        return "I think zanzibar quokka belongs with periwinkle"

    monkeypatch.setattr(message_router, "run_one_shot", triage)
    router = message_router.ClaudeRouter("claude-haiku-4-5-20251001", generated=True)
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(router.decide("zanzibar quokka", [TopicCandidate("t_1", "Trips")], []))
    assert not any(marker in str(raised.value) for marker in MARKERS)
    assert "chars" in str(raised.value)


def test_an_unusable_title_is_not_quoted(monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)

    async def triage(prompt, model, **_):
        return "**\nzanzibar quokka periwinkle marmoset"  # no title on its first line: unusable

    monkeypatch.setattr(thread_titles, "run_one_shot", triage)
    assert asyncio.run(thread_titles.generate_title("zanzibar quokka", None)) is None
    assert any("Unusable thread title" in r.getMessage() for r in caplog.records)
    assert leaked(caplog) == []


def test_a_dictation_logs_no_transcript(h, monkeypatch, caplog) -> None:
    from claude_assistant import dictation
    from tests.test_app_v2_dictate import FakeStt

    caplog.set_level(logging.DEBUG)
    stt = FakeStt()
    h.run(stt.start)
    monkeypatch.setenv(dictation.STT_ENV, stt.url)
    monkeypatch.setattr(dictation, "RETRY_DELAYS", (0.01,))
    monkeypatch.setattr(dictation, "RETRY_SECONDS", 0)
    try:
        stt.texts = ["zanzibar quokka periwinkle"]
        with h.client.websocket_connect("/app/v2/dictate?dictation=z-1", headers=h.headers) as ws:
            _say(ws)
            frames = _ask_frames(ws)
        assert frames[-1] == {"type": "final", "text": "zanzibar quokka periwinkle"}
        stt.fail = -1  # a failed segment logs only that it failed
        with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
            _say(ws)
            frames = _ask_frames(ws)
        assert frames[-1] == {"type": "ended", "reason": "error"}
    finally:
        h.run(stt.stop)
    assert caplog.records
    assert leaked(caplog) == []
