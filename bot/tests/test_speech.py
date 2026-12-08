"""Speech between Claub and the phone: frame conversion, the TTS stream, the end of an utterance."""
from __future__ import annotations

import asyncio
import json
import math
import struct
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from claude_assistant import speech
from claude_assistant.speech import FrameConverter, MarkerFilter, TtsStream, from_phone, loud, paced, to_phone


def _tone(rate: int, channels: int, frames: int, hz: float = 440.0) -> list[bytes]:
    """*frames* 20 ms frames of a sine tone, as 16-bit PCM."""
    per_frame = rate // 50
    out = []
    for f in range(frames):
        samples = []
        for i in range(per_frame):
            value = int(8000 * math.sin(2 * math.pi * hz * (f * per_frame + i) / rate))
            samples.extend([value] * channels)
        out.append(struct.pack(f"<{len(samples)}h", *samples))
    return out


def test_frame_conversion_sizes_round_trip() -> None:
    assert len(from_phone(bytes(640))) == 3840
    assert len(to_phone(bytes(3840))) == 640

    # One converter per stream keeps the resampler's state, and every frame
    # comes out whole, including the first (the resampler starts short).
    up, down = FrameConverter(), FrameConverter()
    phone = _tone(16000, 1, 50)
    call = [up.from_phone(frame) for frame in phone]
    assert {len(frame) for frame in call} == {3840}
    back = [down.to_phone(frame) for frame in call]
    assert {len(frame) for frame in back} == {640}

    # Stereo carries the same sample on both channels.
    left = struct.unpack("<1920h", call[10])[0::2]
    right = struct.unpack("<1920h", call[10])[1::2]
    assert left == right

    # The tone survives the round trip: same loudness, nearly the same samples.
    original = b"".join(phone[5:45])
    returned = b"".join(back[5:45])
    import audioop

    assert abs(audioop.rms(original, 2) - audioop.rms(returned, 2)) < 0.1 * audioop.rms(original, 2)
    # The returned audio is delayed by the filters: the anti-alias FIR's group delay is 47 samples
    # at 48 kHz (about 16 at 16 kHz), plus the upsampler's few.
    def error(d: int) -> int:
        return audioop.rms(audioop.add(original[:len(original) - 2 * d], audioop.mul(returned[2 * d:], 2, -1), 2), 2)

    lag = min(range(0, 40), key=error)
    assert error(lag) < 0.15 * audioop.rms(original, 2)


def _gain_db(hz: float) -> float:
    """Loudness of a tone through ``to_phone`` relative to the tone, in dB (after the filter settles)."""
    import audioop

    down = FrameConverter()
    tone = _tone(48000, 1, 50, hz=hz)
    out = b"".join(down.to_phone(audioop.tostereo(frame, 2, 1, 1)) for frame in tone)[640 * 5:]
    return 20 * math.log10(max(audioop.rms(out, 2), 1e-9) / audioop.rms(b"".join(tone), 2))


def test_downsampling_filters_out_what_16_khz_cannot_carry() -> None:
    """A 10 kHz tone is above 16 kHz's 8 kHz Nyquist: it must be filtered out, not folded down to 6 kHz."""
    assert _gain_db(10000) <= -40
    # Wideband speech passes at full strength, sibilants included.
    assert abs(_gain_db(1000)) <= 1
    assert abs(_gain_db(5000)) <= 1


def test_downsampling_rounds_once_and_keeps_silence_silent() -> None:
    """The FIR accumulates in integers and rounds once: silence stays exactly silent, DC stays exact."""
    down = FrameConverter()
    assert all(down.to_phone(bytes(3840)) == bytes(640) for _ in range(3))
    down = FrameConverter()
    dc = struct.pack("<1920h", *([1000] * 1920))
    out = [down.to_phone(dc) for _ in range(3)][-1]
    assert set(struct.unpack("<320h", out)) == {1000}


def test_end_of_utterance_constants_live_here() -> None:
    assert speech.END_OF_SPEECH_PAUSE_SECONDS == 1.7
    assert loud(struct.pack("<4h", 300, -300, 300, -300))
    assert not loud(struct.pack("<4h", 100, -100, 100, -100))


async def _tts_server(received: list):
    """A fake flash-voice-server TTS stream: 0.1 s of 24 kHz mono per text it is sent."""
    async def handler(request):
        received.append(("voice", request.query.get("voice")))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = json.loads(message.data)
            if data["type"] == "text":
                received.append(data["text"])
                await ws.send_str(json.dumps({
                    "type": "sentence", "text": data["text"].strip(), "rate": 24000, "width": 2, "channels": 1,
                }))
                await ws.send_bytes(b"\x10\x00" * 2400)
            elif data["type"] == "end":
                await ws.send_str(json.dumps({"type": "done"}))
                await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/v1/tts/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/v1/tts/stream"


@pytest.mark.asyncio
async def test_tts_stream_releases_sentences() -> None:
    """Deltas go to speech a sentence at a time, sanitized, and come back as 48 kHz stereo frames."""
    received: list = []
    runner, uri = await _tts_server(received)
    try:
        async with aiohttp.ClientSession() as http:
            tts = TtsStream(http, uri, "bm_george")
            assert tts.feed("It is **two") == ""  # nothing whole yet
            assert tts.feed("** o'clock. Then") == "It is two o'clock. "
            frames = []

            async def collect() -> None:
                async for frame in tts:
                    frames.append(frame)

            reader = asyncio.create_task(collect())
            await asyncio.sleep(0.2)
            assert frames and not reader.done()  # the first sentence plays while the reply is still open
            tts.feed(" `lunch`.")
            assert tts.finish() == "Then lunch. "
            await asyncio.wait_for(reader, 2)
            await tts.wait()
    finally:
        await runner.cleanup()
    assert received == [("voice", "bm_george"), "It is two o'clock. ", "Then lunch. "]
    assert {len(frame) for frame in frames} == {3840}
    assert len(frames) == 10  # 0.2 s of speech
    assert [text for _, _, text in tts.source.sentences()] == ["It is two o'clock.", "Then lunch."]


def _filtered(pieces: list[str]) -> list[str]:
    markers = MarkerFilter()
    return [markers.feed(piece) for piece in pieces] + [markers.finish()]


def test_marker_filter_drops_markers_split_across_deltas() -> None:
    out = _filtered(["Done. [NO_", "POST] Here [REP", "LY] it is", " [FILE:/tmp/a", ".png] now."])
    assert out == ["Done. ", "  Here ", "  it is", " ", "  now.", ""]
    assert "[" not in "".join(out) and "FILE" not in "".join(out)


def test_marker_filter_mid_reply_silence_is_dropped_but_a_leading_one_silences() -> None:
    assert "".join(_filtered(["Sure. [SIL", "ENCE] Bye."])) == "Sure.   Bye."
    markers = MarkerFilter()
    assert [markers.feed(p) for p in ["  [SIL", "ENCE] Actually", ", hello."]] == ["", "", ""]
    assert markers.finish() == "" and markers.silent
    assert _filtered(["[SILENCE]"]) == ["", ""]


def test_marker_filter_releases_brackets_that_are_not_markers() -> None:
    # A link or a bare bracket is text: held only while it could still be a marker.
    assert _filtered(["See [Dr. Smith](https://a.b)", "."]) == ["See [Dr. Smith](https://a.b)", ".", ""]
    assert _filtered(["Pick one [", "a] or [b]"]) == ["Pick one ", "[a] or [b]", ""]
    # A bare [ when the reply ends is flushed, not lost.
    assert _filtered(["Look at this ["]) == ["Look at this ", "["]
    # An unclosed file marker is released at a line break.
    assert "".join(_filtered(["[FILE:/tmp/x\nmore"])) == "[FILE:/tmp/x\nmore"


@pytest.mark.parametrize("text", [
    "a [FILE:/tmp/x.png] b",
    "a [FILE:/tmp/a[1].png] b",       # the marker ends at the first "]", as extract_files reads it
    "a [FILE:/tmp/x\ny.png] b",       # a line break: not a marker at all
    "x [FILE:] [FILE:/a] [FILE:/b]",
])
@pytest.mark.parametrize("split", [1, 3, 1000])
def test_marker_filter_agrees_with_file_sender(text: str, split: int) -> None:
    from claude_assistant.file_sender import FILE_PATTERN

    pieces = [text[i:i + split] for i in range(0, len(text), split)]
    assert "".join(_filtered(pieces)) == FILE_PATTERN.sub(" ", text)


async def _rendered_frames(count: int, gap_after: int | None = None, gap_s: float = 0.0):
    for i in range(count):
        if i == gap_after:
            await asyncio.sleep(gap_s)
        yield bytes(3840)


@pytest.mark.asyncio
async def test_paced_frames_keep_real_time_after_a_lead_in() -> None:
    """An absolute schedule: N frames take about N x 20 ms (less the lead-in), however late each wakeup."""
    times = []
    start = time.monotonic()
    async for _ in paced(_rendered_frames(150)):
        times.append(time.monotonic() - start)
    # The lead-in (8 frames, 160 ms) goes out at once; frame k then goes at k x 20 ms - 160 ms.
    assert times[7] < 0.03
    expected = (150 - 1) * 0.02 - 0.16  # 2.82 s
    assert abs(times[-1] - expected) < 0.04, times[-1]


@pytest.mark.asyncio
async def test_paced_frames_restart_after_a_real_gap() -> None:
    times = []
    start = time.monotonic()
    async for _ in paced(_rendered_frames(40, gap_after=20, gap_s=0.5)):
        times.append(time.monotonic() - start)
    # The listener ran dry during the gap: the next frames are a fresh lead-in, then real time again.
    resumed = times[20]
    assert resumed > 0.5
    assert times[27] - resumed < 0.03
    assert abs(times[-1] - resumed - ((39 - 20) * 0.02 - 0.16)) < 0.04


@pytest.mark.asyncio
async def test_tts_stream_gives_up_on_a_hung_server(monkeypatch) -> None:
    """No audio for the idle timeout while text is owed ends the frames and stops synthesis."""
    monkeypatch.setattr(speech, "TTS_IDLE_TIMEOUT_S", 0.3)

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass  # takes the text, never speaks it
        return ws

    app = web.Application()
    app.router.add_get("/v1/tts/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    uri = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1/tts/stream"
    try:
        async with aiohttp.ClientSession() as http:
            tts = TtsStream(http, uri, None)
            tts.feed("Hello there. ")
            started = time.monotonic()
            assert [frame async for frame in tts] == []
            assert 0.25 < time.monotonic() - started < 1.5
            assert isinstance(await tts.close(), BaseException)  # synthesis was stopped
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_a_played_tts_stream_also_gives_up_on_a_hung_server(monkeypatch) -> None:
    """Nobody iterates the stream (a call plays ``source``): synthesis still stops and the source ends."""
    monkeypatch.setattr(speech, "TTS_IDLE_TIMEOUT_S", 0.3)

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for _ in ws:
            pass  # takes the text, never speaks it
        return ws

    app = web.Application()
    app.router.add_get("/v1/tts/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    uri = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1/tts/stream"
    try:
        async with aiohttp.ClientSession() as http:
            tts = TtsStream(http, uri, None)
            tts.feed("Hello there. ")
            started = time.monotonic()
            await asyncio.wait_for(tts.source.ready.wait(), 1.5)
            assert 0.25 < time.monotonic() - started < 1.5
            assert tts.source.complete and tts.synthesis_done
            with pytest.raises(TimeoutError, match="no audio"):
                await tts.wait()
            assert isinstance(await tts.close(), TimeoutError)
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_tts_stream_never_speaks_silence() -> None:
    """A ``[SILENCE]`` reply opens no TTS stream, and its frames end at once."""
    async with aiohttp.ClientSession() as http:
        tts = TtsStream(http, "ws://127.0.0.1:9/unused", None)
        assert tts.feed("[SIL") == "" and tts.feed("ENCE]") == ""
        assert tts.finish() == ""
        assert [frame async for frame in tts] == []
        await tts.wait()
        assert not tts.speaking


def test_speech_has_no_discord_dependency() -> None:
    source = Path(speech.__file__).read_text()
    assert "import discord" not in source and "voice_recv" not in source


def test_marker_filter_drops_the_summary_markers() -> None:
    out = "".join(_filtered(["[SUMM", "ARY]Done.[/SUM", "MARY] Details."]))
    assert "[" not in out and "Done." in out and "Details." in out


class _PythonDownsampler:
    """The original pure-Python 95-tap FIR down to the phone, kept as the reference ``to_phone`` must match."""

    def __init__(self) -> None:
        from array import array
        self._history = array("h", bytes(2 * (len(speech._ANTI_ALIAS) - 1)))
        self._phase = 0

    def to_phone(self, pcm: bytes) -> bytes:
        import audioop
        from array import array
        from operator import mul
        taps, bits = speech._ANTI_ALIAS, speech._TAP_BITS
        samples = array("h")
        samples.frombytes(audioop.tomono(pcm, 2, 0.5, 0.5))
        buffer = self._history + samples
        width = len(taps)
        kept = array("h", (
            max(-32768, min(32767, (sum(map(mul, taps, buffer[n:n + width])) + (1 << (bits - 1))) >> bits))
            for n in range(self._phase, len(samples), 3)
        ))
        self._history = buffer[len(buffer) - (width - 1):]
        self._phase = (self._phase - len(samples)) % 3
        return kept.tobytes()


def test_to_phone_matches_the_reference_filter_frame_by_frame() -> None:
    """Same taps, same state across frames, same rounding: identical output on random (and clipping) input."""
    import random
    rng = random.Random(1234)
    fast, reference = FrameConverter(), _PythonDownsampler()
    for n in range(60):
        loud_frame = n % 7 == 3  # full-scale square-ish noise drives the sum past int16 and must clip alike
        samples = [rng.choice((-32768, 32767)) if loud_frame else rng.randint(-20000, 20000) for _ in range(1920)]
        frame = struct.pack("<1920h", *samples)
        assert fast.to_phone(frame) == reference.to_phone(frame), n
    # Frames that are not a multiple of three samples move the phase like the reference does.
    for size in (962, 958, 1920, 4):
        frame = struct.pack(f"<{size}h", *(rng.randint(-32768, 32767) for _ in range(size)))
        assert fast.to_phone(frame) == reference.to_phone(frame), size


def test_to_phone_is_fast_enough_for_the_event_loop() -> None:
    """One 20 ms frame must cost a small fraction of its duration (the pure-Python filter took ~1.8 ms)."""
    down = FrameConverter()
    frame = _tone(48000, 2, 1)[0]
    down.to_phone(frame)
    start = time.perf_counter()
    for _ in range(200):
        down.to_phone(frame)
    per_frame = (time.perf_counter() - start) / 200
    assert per_frame < 0.001, per_frame
