"""Protocol v2: dictation (``WS /dictate``), speech in and its transcript out through claub-stt, nothing stored."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from aiohttp import web

from claude_assistant import dictation
from tests.fakes import V2Harness, v2_valid
from tests.test_app_connector import _ask_frames, _phone_speech


class FakeStt:
    """claub-stt's ``POST /v1/transcribe``: answers ``texts`` in turn (then ``segment N``), records each request.

    An answer may be a whole body (a dict: ``{"text", "words"}``) instead of a text.

    ``fail`` requests fail with 500 first (``fail=-1``: every one); each answer waits ``delay`` seconds.
    """

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fail = 0
        self.delay = 0.0
        self.requests: list[dict] = []
        self.answered = 0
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
        self.requests.append({"bytes": len(body), "prompt": request.query.get("prompt", ""),
                              "words": request.query.get("words")})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            self.fail -= 1 if self.fail > 0 else 0
            return web.json_response({"error": "recognition_failed"}, status=500)
        n = sum(1 for r in self.requests)
        answer = self.texts.pop(0) if self.texts else f"segment {n}"
        self.answered += 1
        return web.json_response(answer if isinstance(answer, dict) else {"text": answer})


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
    return [f for f in frames if f["type"] != "received"]


def _next(ws) -> dict:
    """The next frame that is not a ``received``."""
    while (frame := ws.receive_json())["type"] == "received":
        pass
    return frame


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


def test_dictation_is_heard_whole_with_the_words_to_expect_and_stores_nothing(h, stt, monkeypatch) -> None:
    capabilities = h.get("/sync").json()["server"]["capabilities"]
    assert {"dictate", "dictate_resume"} <= set(capabilities)
    monkeypatch.setattr(dictation, "SPECULATE_AFTER_SECONDS", 10)  # speculation: the tests below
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
    assert len(h.app.v2.voice._dictations) == 0


def test_a_named_dictation_carries_on_on_a_new_socket(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "SEGMENT_SOFT_SECONDS", 0.1)
    monkeypatch.setattr(dictation, "SEGMENT_PAUSE_SECONDS", 0.1)
    stt.texts = ["before the drop.", "after it."]
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-1", headers=h.headers) as ws:
        # One segment heard whole, and the start of the next one when the socket drops.
        _send(ws, _phone_speech(10), [SILENT] * 10, _phone_speech(5))
        assert _next(ws) == {"type": "partial", "text": "before the drop."}
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-1", headers=h.headers) as ws:
        assert _next(ws) == {"type": "partial", "text": "before the drop."}  # the transcript so far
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


def test_received_counts_what_came_and_a_resumed_socket_sends_on_from_it(h, stt) -> None:
    speech = _phone_speech(40)
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-r", headers=h.headers) as ws:
        assert ws.receive_json() == {"type": "received", "count": 0}
        _send(ws, speech[:14])
        ws.send_json({"type": "mark", "name": "a.jpg"})
        assert ws.receive_json() == {"type": "received", "count": 10}
        _wait(lambda: next(iter(h.app.v2.voice._dictations._by_key.values()))._taken == 15)
    # The client said more, but the socket died with it: it goes on from the count, and no audio is missing.
    said = [*speech[:14], None, *speech[14:]]
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-r", headers=h.headers) as ws:
        first = ws.receive_json()
        assert first == {"type": "received", "count": 15}
        _send(ws, said[first["count"]:])
        ws.send_json({"type": "end"})
        frames = _ask_frames(ws)
    assert [f for f in frames if f["type"] == "received"][-1] == {"type": "received", "count": 41}
    assert frames[-1]["type"] == "final"
    assert stt.requests[-1]["bytes"] == 40 * FRAME


def test_a_dictation_at_the_length_cap_says_what_it_took_also_to_a_socket_that_missed_it(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "MAX_DICTATION_SECONDS", 0.5)  # 25 frames
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-c", headers=h.headers) as ws:
        _send(ws, _phone_speech(30))
        frames = _ask_frames(ws)
    assert [f for f in frames if f["type"] == "received"][-1] == {"type": "received", "count": 25}
    assert frames[-1] == {"type": "final", "text": "segment 1"}
    # No `end` is sent: a client still listening does not know it is over.
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-c", headers=h.headers) as ws:
        assert _ask_frames(ws) == [{"type": "received", "count": 25}, {"type": "final", "text": "segment 1"}]


def test_a_named_dictation_expires(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "RESUME_SECONDS", 0.05)
    with h.client.websocket_connect("/app/v2/dictate?dictation=d-3", headers=h.headers) as ws:
        _send(ws, _phone_speech(10))
    _wait(lambda: len(h.app.v2.voice._dictations) == 0)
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


def _say_with_marks(h: V2Harness, *steps) -> list:
    """Sends each step in order, audio frames or a mark/unmark frame (a dict), then ``end``."""
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        for step in steps:
            if isinstance(step, dict):
                if str(step.get("name", "")).strip():  # the bad ones are sent anyway, to be ignored
                    v2_valid("DictateClientFrame", step)
                ws.send_json(step)
            else:
                _send(ws, step)
        return _finish(ws)


FRONT_AND_BACK = {"text": "This is the front, and this is the back.", "words": [
    {"word": w, "start": i * 0.2, "end": i * 0.2 + 0.15}
    for i, w in enumerate(["This", "is", "the", "front,", "and", "this", "is", "the", "back."])]}


def test_a_mark_goes_between_the_words_heard_around_it(h, stt) -> None:
    assert "dictate_marks" in h.get("/sync").json()["server"]["capabilities"]
    stt.texts = [FRONT_AND_BACK]
    # 0.3 s of lead-in, then 0.5 s of speech: the first mark is at 0.8 s, after "front," (0.6-0.75 s).
    frames = _say_with_marks(
        h, [SILENT] * 20, _phone_speech(25), {"type": "mark", "name": "IMG_1.jpg"},
        _phone_speech(45), {"type": "mark", "name": "IMG_2.jpg"}, [SILENT] * 5)
    assert frames[-1] == {"type": "final", "text":
                          "This is the front, [attached: IMG_1.jpg] and this is the back. [attached: IMG_2.jpg]"}
    [request] = stt.requests
    assert request["words"] == "1"
    assert "attached" not in request["prompt"]


def test_a_mark_between_stretches_of_speech_and_without_word_times(h, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "SEGMENT_SOFT_SECONDS", 0.1)
    monkeypatch.setattr(dictation, "SEGMENT_PAUSE_SECONDS", 0.1)
    stt.texts = ["the front.", "the back."]
    frames = _say_with_marks(
        h, {"type": "mark", "name": "first.jpg"}, _phone_speech(10), [SILENT] * 10,
        {"type": "mark", "name": "second.jpg"}, _phone_speech(10), {"type": "mark", "name": "third.jpg"})
    assert frames[-1] == {"type": "final", "text":
                          "[attached: first.jpg] the front. [attached: second.jpg] the back. [attached: third.jpg]"}
    # Only the segment holding a mark asks for word times; the text before it has no marks.
    assert [r["words"] for r in stt.requests] == [None, "1"]
    assert stt.requests[1]["prompt"].endswith(" the front.")


def test_an_unmark_takes_it_out_and_a_name_is_marked_once(h, stt) -> None:
    stt.texts = ["hello there"]
    frames = _say_with_marks(
        h, {"type": "mark", "name": "a.jpg"}, {"type": "mark", "name": "a.jpg"}, {"type": "mark", "name": "b [x].jpg"},
        {"type": "mark", "name": "  "}, {"type": "mark"}, _phone_speech(10), {"type": "mark", "name": "c.jpg"},
        {"type": "unmark", "name": "c.jpg"}, {"type": "unmark", "name": "a.jpg"})
    assert frames[-1] == {"type": "final", "text": "[attached: b (x).jpg] hello there"}


# --- speculative recognition: the open segment heard at a pause, before `end` ---

PAUSE = int(dictation.SPECULATE_AFTER_SECONDS * 50)  # 20 ms frames: a pause just long enough to speculate


def test_a_pause_is_heard_ahead_and_end_uses_it_when_nothing_was_said_since(h, stt, caplog) -> None:
    caplog.set_level("INFO", logger="claude_assistant.dictation")
    stt.texts = ["what I said"]
    stt.delay = 0.2  # still being heard when `end` arrives: awaited, not asked again
    frames = _dictate(h, _phone_speech(10), [SILENT] * (PAUSE + 20))
    assert frames[-1] == {"type": "final", "text": "what I said"}
    [request] = stt.requests
    # Heard as far as the pause that started it; the quiet after it is not sent again.
    assert request["bytes"] == (10 + PAUSE) * FRAME
    assert request["prompt"] == "Homelab, Komodo, Inbox, Main, research."
    assert any("speculative" in r.getMessage() for r in caplog.records)


def test_speech_after_the_pause_discards_it(h, stt) -> None:
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        _send(ws, _phone_speech(10), [SILENT] * PAUSE)
        _wait(lambda: stt.answered == 1)
        _send(ws, _phone_speech(10), [SILENT] * 5)
        frames = _finish(ws)
    assert frames[-1] == {"type": "final", "text": "segment 2"}
    assert [r["bytes"] for r in stt.requests] == [(10 + PAUSE) * FRAME, (10 + PAUSE + 10 + 5) * FRAME]
    assert stt.requests[0]["prompt"] == stt.requests[1]["prompt"]


def test_one_speculation_at_a_time_and_another_at_the_next_pause(h, stt) -> None:
    stt.delay = 0.5
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        # The second pause comes while the first (now stale) speculation is still heard: none is started for it.
        _send(ws, _phone_speech(10), [SILENT] * PAUSE, _phone_speech(10), [SILENT] * PAUSE)
        _wait(lambda: stt.answered == 1)
        assert len(stt.requests) == 1
        # Once it is answered, the next quiet frame of the pause speculates again, and `end` uses that.
        while len(stt.requests) < 2:
            _send(ws, [SILENT])
            time.sleep(0.02)
        frames = _finish(ws)
    assert frames[-1] == {"type": "final", "text": "segment 2"}
    assert len(stt.requests) == 2
    assert stt.requests[1]["bytes"] > (10 + PAUSE + 10 + PAUSE) * FRAME


def test_a_mark_after_the_speculation_makes_it_ask_for_word_times_again(h, stt) -> None:
    hello = {"text": "hello there", "words": [{"word": "hello", "start": 0.0, "end": 0.1},
                                              {"word": "there", "start": 0.1, "end": 0.2}]}
    stt.texts = ["hello there", hello]
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        _send(ws, _phone_speech(10), [SILENT] * PAUSE)
        _wait(lambda: stt.answered == 1)
        ws.send_json({"type": "mark", "name": "IMG_1.jpg"})
        _send(ws, [SILENT] * 5)
        frames = _finish(ws)
    assert [r["words"] for r in stt.requests] == [None, "1"]
    assert frames[-1] == {"type": "final", "text": "hello there [attached: IMG_1.jpg]"}


def test_a_failed_speculation_falls_back_to_hearing_the_segment_at_end(h, stt) -> None:
    stt.fail = 1
    with h.client.websocket_connect("/app/v2/dictate", headers=h.headers) as ws:
        _send(ws, _phone_speech(10), [SILENT] * (PAUSE + 10))
        _wait(lambda: len(stt.requests) == 1)
        frames = _finish(ws)
    assert frames[-1] == {"type": "final", "text": "segment 2"}
    # One try at the pause (no retries there), then the whole segment at `end`.
    assert [r["bytes"] for r in stt.requests] == [(10 + PAUSE) * FRAME, (10 + PAUSE + 10) * FRAME]


def test_a_named_dictation_keeps_its_speculation_across_sockets(h, stt) -> None:
    with h.client.websocket_connect("/app/v2/dictate?dictation=s-1", headers=h.headers) as ws:
        _send(ws, _phone_speech(10), [SILENT] * PAUSE)
        _wait(lambda: stt.answered == 1)
    assert _dictate(h, [SILENT] * 5, query="?dictation=s-1")[-1] == {"type": "final", "text": "segment 1"}
    assert len(stt.requests) == 1


def test_vocabulary_keeps_each_word_once_within_its_limit() -> None:
    assert dictation.vocabulary(["Claub", " claub ", "Home  Assistant", "", "x" * 20], limit=30) == \
        "Claub, Home Assistant."
    assert dictation.vocabulary([]) == ""


# --- The speech server's /v1/dictate first, claub-stt here when it fails ---


class FakeDictateServer:
    """The speech server's ``WS /v1/dictate``: records what each connection is sent; on ``end`` answers a
    ``partial`` and ``final`` of ``text`` (``answer`` "ended:<reason>" answers that instead, "hang" nothing).
    ``drop_after`` closes a connection once it has that many bytes of audio."""

    def __init__(self) -> None:
        self.text = "heard by the server"
        self.answer = "final"
        self.drop_after: int | None = None
        self.connections: list[dict] = []
        self.url = ""
        self._runner = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/v1/dictate", self._dictate)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        await self._runner.cleanup()

    async def _dictate(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        seen = {"prompt": request.query.get("prompt", ""), "bytes": 0, "said": [], "ended": False}
        self.connections.append(seen)
        async for message in ws:
            if message.type == web.WSMsgType.BINARY:
                seen["bytes"] += len(message.data)
                if self.drop_after is not None and seen["bytes"] >= self.drop_after:
                    await ws.close()
                    break
                continue
            frame = json.loads(message.data)
            if frame["type"] != "end":
                seen["said"].append((frame["type"], frame["name"], seen["bytes"]))
                continue
            seen["ended"] = True
            if self.answer == "hang":
                continue
            if self.answer.startswith("ended:"):
                await ws.send_json({"type": "ended", "reason": self.answer.split(":", 1)[1]})
            else:
                await ws.send_json({"type": "partial", "text": self.text})
                await ws.send_json({"type": "final", "text": self.text})
            await ws.close()
        return ws


@pytest.fixture
def server(h, monkeypatch):
    fake = FakeDictateServer()
    h.run(fake.start)
    monkeypatch.setenv(dictation.SERVER_ENV, fake.url)
    yield fake
    h.run(fake.stop)


def test_the_speech_server_hears_it_and_claub_stt_is_not_asked(h, server, stt) -> None:
    frames = _say_with_marks(h, _phone_speech(10), {"type": "mark", "name": "photo.jpg"}, _phone_speech(5))
    assert frames == [{"type": "partial", "text": "heard by the server"},
                      {"type": "final", "text": "heard by the server"}]
    [seen] = server.connections
    # Every frame as the phone sent it, the mark in its place, and the words to expect as the prompt.
    assert seen["bytes"] == 15 * FRAME
    assert seen["said"] == [("mark", "photo.jpg", 10 * FRAME)]
    assert seen["prompt"] == "Homelab, Komodo, Inbox, Main, research."
    assert stt.requests == []


def test_with_only_the_speech_server_dictation_is_offered(h, server, monkeypatch) -> None:
    monkeypatch.delenv(dictation.STT_ENV, raising=False)
    assert {"dictate", "dictate_resume", "dictate_marks"} <= set(h.get("/sync").json()["server"]["capabilities"])
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "heard by the server"}


def test_the_servers_no_speech_is_passed_on(h, server, stt) -> None:
    server.answer = "ended:no_speech"
    assert _dictate(h, [SILENT] * 10) == [{"type": "ended", "reason": "no_speech"}]
    assert stt.requests == []


def test_an_unreachable_speech_server_falls_back_to_claub_stt(h, stt, monkeypatch) -> None:
    monkeypatch.setenv(dictation.SERVER_ENV, "ws://127.0.0.1:9")  # nothing listens
    stt.texts = ["heard here"]
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "heard here"}
    assert stt.requests[0]["bytes"] == 10 * FRAME


def test_a_server_that_drops_mid_dictation_is_replaced_by_claub_stt_from_the_start(h, server, stt) -> None:
    server.drop_after = 5 * FRAME
    stt.texts = [FRONT_AND_BACK]
    frames = _say_with_marks(h, _phone_speech(10), {"type": "mark", "name": "photo.jpg"}, _phone_speech(5))
    assert len(server.connections) == 1
    # All the audio, from before the drop too, and the mark in its place.
    assert stt.requests[0]["bytes"] == 15 * FRAME and stt.requests[0]["words"] == "1"
    assert frames[-1]["type"] == "final" and "[attached: photo.jpg]" in frames[-1]["text"]


def test_a_server_error_falls_back_to_claub_stt(h, server, stt) -> None:
    server.answer = "ended:error"
    stt.texts = ["heard here"]
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "heard here"}
    assert server.connections[0]["ended"]


def test_a_server_without_a_final_in_time_falls_back_to_claub_stt(h, server, stt, monkeypatch) -> None:
    monkeypatch.setattr(dictation, "FINAL_TIMEOUT_SECONDS", 0.3)
    server.answer = "hang"
    stt.texts = ["heard here"]
    assert _dictate(h, _phone_speech(10))[-1] == {"type": "final", "text": "heard here"}


def test_without_claub_stt_a_failed_server_ends_error(h, monkeypatch) -> None:
    monkeypatch.delenv(dictation.STT_ENV, raising=False)
    monkeypatch.setenv(dictation.SERVER_ENV, "ws://127.0.0.1:9")
    assert _dictate(h, _phone_speech(10)) == [{"type": "ended", "reason": "error"}]


def test_a_named_dictation_keeps_its_server_connection_across_sockets(h, server, stt) -> None:
    with h.client.websocket_connect("/app/v2/dictate?dictation=s-1", headers=h.headers) as ws:
        _send(ws, _phone_speech(10))
    _wait(lambda: server.connections and server.connections[0]["bytes"] == 10 * FRAME)
    assert _dictate(h, _phone_speech(5), query="?dictation=s-1")[-1] == {
        "type": "final", "text": "heard by the server"}
    [seen] = server.connections
    assert seen["bytes"] == 15 * FRAME
    assert stt.requests == []
