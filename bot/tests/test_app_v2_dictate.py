"""Protocol v2: dictation (``WS /dictate``), speech in and its transcript out through claub-stt, nothing stored."""
from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web

from claude_assistant import dictation
from tests.fakes import V2Harness, v2_valid
from tests.test_app_connector import _ask_frames, _phone_speech


class FakeStt:
    """claub-stt's ``POST /v1/transcribe``: answers ``texts`` in turn (then ``segment N``), records each request.

    ``fail`` requests fail with 500 first (``fail=-1``: every one); each answer waits ``delay`` seconds.
    """

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = 0
        self.delay = 0.0
        self.requests: list[dict] = []
        self.url = ""
        self._runner = None

    async def start(self) -> None:
        app = web.Application(client_max_size=200 * 32000)
        app.router.add_post("/v1/transcribe", self._transcribe)
        self._runner = web.AppRunner(app, access_log=None)  # its query holds the prompt
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"

    async def stop(self) -> None:
        await self._runner.cleanup()

    async def _transcribe(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.requests.append({"bytes": len(body), "prompt": request.query.get("prompt", "")})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            self.fail -= 1 if self.fail > 0 else 0
            return web.json_response({"error": "recognition_failed"}, status=500)
        n = sum(1 for r in self.requests)
        return web.json_response({"text": self.texts.pop(0) if self.texts else f"segment {n}"})


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, max_processes=2, config={"dictation_words": ["Homelab", "Komodo"]})
    yield harness
    harness.close()


@pytest.fixture
def stt(h, monkeypatch):
    server = FakeStt()
    h.run(server.start)
    monkeypatch.setenv(dictation.STT_ENV, server.url)
    monkeypatch.setattr(dictation, "RETRY_DELAYS", (0.01,))
    yield server
    h.run(server.stop)


SILENT = bytes(640)  # 20 ms of silence from the phone
FRAME = 640


def _send(ws, *pieces: list[bytes]) -> None:
    for piece in pieces:
        for frame in piece:
            ws.send_bytes(frame)


def _finish(ws) -> list:
    ws.send_json({"type": "end"})
    frames = _ask_frames(ws)
    for frame in frames:
        assert isinstance(frame, dict), "dictation sends no audio"
        v2_valid("DictateFrame", frame)
    return frames


def _dictate(h: V2Harness, *pieces: list[bytes], query: str = "") -> list:
    with h.client.websocket_connect("/app/v2/dictate" + query, headers=h.headers) as ws:
        _send(ws, *pieces)
        return _finish(ws)


def _conversations(h: V2Harness) -> list:
    return h.get("/conversations", params={"topic": h.topic(), "scope": "all"}).json()["conversations"]


def _wait(predicate, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_dictation_is_heard_whole_with_the_words_to_expect_and_stores_nothing(h, stt) -> None:
    capabilities = h.get("/sync").json()["server"]["capabilities"]
    assert {"dictate", "dictate_resume"} <= set(capabilities)
    stt.texts = ["deploy Claub to Homelab"]
    # A pause far past a quick question's end of speech does not end dictation, nor split a short one.
    frames = _dictate(h, [SILENT] * 30, _phone_speech(10), [SILENT] * 150, _phone_speech(10))
    assert frames == [{"type": "partial", "text": "deploy Claub to Homelab"},
                      {"type": "final", "text": "deploy Claub to Homelab"}]
    [request] = stt.requests
    # The phone's own 16 kHz audio, from 0.3 s before the first loud frame.
    assert request["bytes"] == (15 + 10 + 150 + 10) * FRAME
    # claub.yaml's dictation_words, then the open topics' titles.
    assert request["prompt"] == "Homelab, Komodo, Inbox, Main, research."
    assert _conversations(h) == []


def test_a_long_dictation_is_heard_in_segments_with_the_text_before_each(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "SEGMENT_SOFT_SECONDS", 0.1)
    monkeypatch.setattr(dictation, "SEGMENT_PAUSE_SECONDS", 0.1)
    stt.texts = ["first part.", "second part."]
    frames = _dictate(h, _phone_speech(10), [SILENT] * 10, _phone_speech(10))
    assert len(stt.requests) == 2
    assert {"type": "partial", "text": "first part."} in frames
    assert frames[-1] == {"type": "final", "text": "first part. second part."}
    assert stt.requests[1]["prompt"].endswith(" first part.")


def test_a_segment_is_cut_at_the_most_whisper_hears(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "SEGMENT_MAX_SECONDS", 0.2)  # ten frames
    frames = _dictate(h, _phone_speech(25))
    assert [r["bytes"] for r in stt.requests] == [10 * FRAME, 10 * FRAME, 5 * FRAME]
    assert frames[-1] == {"type": "final", "text": "segment 1 segment 2 segment 3"}


def test_a_failed_recognition_is_retried(h, stt) -> None:
    stt.fail = 2
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "segment 3"}
    assert len(stt.requests) == 3


def test_a_segment_that_keeps_failing_is_noted_and_all_failing_ends_error(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "RETRY_SECONDS", 0)
    monkeypatch.setattr(dictation, "SEGMENT_SOFT_SECONDS", 0.1)
    monkeypatch.setattr(dictation, "SEGMENT_PAUSE_SECONDS", 0.1)
    stt.fail = 1
    stt.texts = ["the rest"]
    final = _dictate(h, _phone_speech(50), [SILENT] * 10, _phone_speech(10))[-1]
    assert final == {"type": "final", "text": "[1 s of speech could not be transcribed] the rest"}
    stt.fail = -1
    assert _dictate(h, _phone_speech(10)) == [{"type": "ended", "reason": "error"}]


def test_nothing_loud_is_no_speech(h, stt) -> None:
    assert _dictate(h, [SILENT] * 50) == [{"type": "ended", "reason": "no_speech"}]
    assert stt.requests == []


def test_without_claub_stt_dictation_is_not_offered_and_ends_error(h, monkeypatch) -> None:
    monkeypatch.delenv(dictation.STT_ENV, raising=False)
    capabilities = h.get("/sync").json()["server"]["capabilities"]
    assert "dictate" not in capabilities and "dictate_resume" not in capabilities
    assert _dictate(h, _phone_speech(10)) == [{"type": "ended", "reason": "error"}]


def test_closing_an_unnamed_dictation_drops_it(h, stt) -> None:
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        _send(ws, _phone_speech(10))
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "segment 1"}
    assert len(stt.requests) == 1
    assert len(h.app.v2._dictations) == 0


def test_a_named_dictation_carries_on_on_a_new_socket(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "SEGMENT_SOFT_SECONDS", 0.1)
    monkeypatch.setattr(dictation, "SEGMENT_PAUSE_SECONDS", 0.1)
    stt.texts = ["before the drop.", "after it."]
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-1", headers=h.headers) as ws:
        # One segment heard whole, and the start of the next one when the socket drops.
        _send(ws, _phone_speech(10), [SILENT] * 10, _phone_speech(5))
        assert ws.receive_json() == {"type": "partial", "text": "before the drop."}
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-1", headers=h.headers) as ws:
        assert ws.receive_json() == {"type": "partial", "text": "before the drop."}  # the transcript so far
        _send(ws, _phone_speech(5))
        frames = _finish(ws)
    assert frames[-1] == {"type": "final", "text": "before the drop. after it."}
    # The segment the drop cut in two was heard whole (with the quiet before it).
    assert stt.requests[1]["bytes"] == (5 + 5 + 5) * FRAME


def test_a_named_dictation_gives_its_final_again_to_a_socket_that_missed_it(h, stt) -> None:
    stt.delay = 0.3
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-2", headers=h.headers) as ws:
        _send(ws, _phone_speech(10))
        ws.send_json({"type": "end"})
    # The socket dropped before the final; a new one for the same dictation gets it (and nothing is heard twice).
    assert _dictate(h, query="?dictation=d-2")[-1] == {"type": "final", "text": "segment 1"}
    assert len(stt.requests) == 1


def test_a_named_dictation_expires(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "RESUME_SECONDS", 0.05)
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-3", headers=h.headers) as ws:
        _send(ws, _phone_speech(10))
    _wait(lambda: len(h.app.v2._dictations) == 0)
    assert _dictate(h, query="?dictation=d-3") == [{"type": "ended", "reason": "no_speech"}]
    assert stt.requests == []


def test_a_bad_dictation_id_is_refused(h, stt) -> None:
    with pytest.raises(Exception):
        with h.client.websocket_connect("/app/v2/dictate?dictation=no%20spaces", headers=h.headers):
            pass


def test_dictation_needs_the_app_login(h, stt) -> None:
    with pytest.raises(Exception):
        with h.client.websocket_connect("/app/v2/dictate"):
            pass


def test_vocabulary_keeps_each_word_once_within_its_limit() -> None:
    assert dictation.vocabulary(["Claub", " claub ", "Home  Assistant", "", "x" * 20], limit=30) == \
        "Claub, Home Assistant."
    assert dictation.vocabulary([]) == ""
