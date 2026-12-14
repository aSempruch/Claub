"""Speech between Claub and the people it talks to: recognition, synthesis and the phone's frames.

A voice session hears and speaks 20 ms frames of 48 kHz 16-bit stereo
(3840 bytes, see ``voice``); the Claub app sends and plays 20 ms frames of
16 kHz 16-bit mono (640 bytes, protocol v2's call audio). ``FrameConverter``
turns one into the other for one stream.

``SttStream`` streams one utterance to flash-voice-server's STT endpoint and
``TtsStream`` speaks a reply through its TTS endpoint while the reply is
still being written. A Discord or app call (``VoiceSession``) and a quick
question from the phone (the app's ``/ask``) share both, so they hear the
end of an utterance the same way and say the same thing for the same reply.
"""
from __future__ import annotations

import asyncio
import audioop
import json
import logging
import math
import time
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import TYPE_CHECKING

import aiohttp
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .claude_process import REPLY_SENTINEL
from .reply_summary import SUMMARY_CLOSE, SUMMARY_OPEN
from .file_sender import FILE_PATTERN

if TYPE_CHECKING:
    from .voice import StreamingPCMSource

log = logging.getLogger(__name__)

PHONE_RATE = 16000
CALL_RATE = 48000
PHONE_FRAME_BYTES = 640    # 20 ms of 16 kHz mono s16le
CALL_FRAME_BYTES = 3840    # 20 ms of 48 kHz stereo s16le
_DECIMATION = CALL_RATE // PHONE_RATE
# An utterance ends after this long without loud audio.
END_OF_SPEECH_PAUSE_SECONDS = 1.7
# RMS of a 16-bit frame at or above which it counts as speech, not room noise.
LOUD_RMS = 250
# A reply that is (or starts with) this says nothing aloud.
SILENCE = "[SILENCE]"
NO_POST = "[NO_POST]"
FILE_MARKER = "[FILE:"
# Frames are sent this far ahead of real time when speech starts or resumes,
# so the phone's player has a cushion against network jitter.
LEAD_IN_S = 0.16
FRAME_S = 0.02
# Later than this behind schedule, the phone has run dry: start a new lead-in.
_GAP_S = 3 * FRAME_S
# A TTS stream that sends no audio for this long while it has text to speak is hung.
TTS_IDLE_TIMEOUT_S = 10.0
_IDLE_CHECK_S = 1.0


def loud(pcm: bytes) -> bool:
    """Whether a frame of 16-bit audio is loud enough to be speech."""
    return audioop.rms(pcm, 2) >= LOUD_RMS


# Steady background noise (a car, a fan, a phone on Bluetooth) can sit above
# LOUD_RMS, so an utterance never saw 1.7 s of quiet and ran on for a minute.
# The gate also asks for NOISE_MARGIN times the noise floor: the
# NOISE_PERCENTILE-th lowest frame level of the last NOISE_WINDOW frames.
NOISE_WINDOW = 250  # about 5 s of 20 ms frames
NOISE_PERCENTILE = 0.2
NOISE_MARGIN = 2.0


class NoiseGate:
    """Decides which microphone frames are speech, against the call's own noise floor."""

    def __init__(self) -> None:
        self._levels: deque[int] = deque(maxlen=NOISE_WINDOW)

    @property
    def floor(self) -> int:
        if len(self._levels) < self._levels.maxlen // 5:
            return 0  # too little heard yet to tell noise from speech
        levels = sorted(self._levels)
        return levels[int(len(levels) * NOISE_PERCENTILE)]

    @property
    def threshold(self) -> float:
        return max(LOUD_RMS, NOISE_MARGIN * self.floor)

    def loud(self, pcm: bytes) -> bool:
        level = audioop.rms(pcm, 2)
        self._levels.append(level)
        return level >= self.threshold


class MarkerFilter:
    """Strips Claub's reply markers from a reply arriving in pieces.

    ``[SILENCE]``, ``[NO_POST]``, ``[REPLY]``, ``[SUMMARY]``, ``[/SUMMARY]`` and ``[FILE:…]`` are dropped
    (each leaves a space, so words either side stay apart). Text from an
    unclosed ``[`` that could still become one is held back until it is
    decided, across pieces. A reply that is, or starts with, the silence
    marker is ``silent``: nothing of it is released at all. This is the one
    owner of that rule, for speech (``voice.SpeechText``) and for the text
    the app shows while a reply is written.

    ``[REPLY]`` scratch text cannot be told apart while it streams (the
    marker comes after it); the final reply is what counts.
    """

    _DROPPED = (SILENCE, NO_POST, REPLY_SENTINEL, SUMMARY_OPEN, SUMMARY_CLOSE)
    _MAX_FILE_MARKER = 4096

    def __init__(self) -> None:
        self._held = ""
        self._lead = ""  # whitespace before anything was said, until the reply is known not silent
        self._started = False
        self.silent = False
        self._warned = False

    def feed(self, text: str) -> str:
        if self.silent:
            self._mixed(text)
            return ""
        self._held += text
        out: list[str] = []
        while self._held:
            start = self._held.find("[")
            if start < 0:
                out.append(self._held)
                self._held = ""
                break
            out.append(self._held[:start])
            rest = self._held[start:]
            end = rest.find("]")
            if end >= 0 and self._is_marker(rest[:end + 1]):
                if rest[:end + 1] == SILENCE and not self._started and not "".join(out).strip():
                    self.silent = True
                    self._mixed(rest[end + 1:])
                    self._held = self._lead = ""
                    return ""
                out.append(" ")
                self._held = rest[end + 1:]
            elif end < 0 and self._could_become_marker(rest):
                self._held = rest
                break
            else:
                out.append("[")
                self._held = rest[1:]
        return self._release("".join(out))

    def finish(self) -> str:
        """The text still held back (an unclosed ``[``), once the reply is complete."""
        held, self._held = self._held, ""
        if self.silent:
            return ""
        if not self._started and held.strip() and SILENCE.startswith(held.strip()):
            self.silent = True  # the reply was a cut-off silence marker
            return ""
        return self._release(held)

    def _release(self, text: str) -> str:
        if not self._started:
            if not text.strip():
                self._lead += text
                return ""
            self._started = True
            text, self._lead = self._lead + text, ""
        return text

    def _is_marker(self, candidate: str) -> bool:
        return candidate in self._DROPPED or FILE_PATTERN.fullmatch(candidate) is not None

    def _could_become_marker(self, rest: str) -> bool:
        if any(marker.startswith(rest) for marker in (*self._DROPPED, FILE_MARKER)):
            return True
        return rest.startswith(FILE_MARKER) and "\n" not in rest and len(rest) <= self._MAX_FILE_MARKER

    def _mixed(self, text: str) -> None:
        if text.strip() and not self._warned:
            self._warned = True
            log.warning("Reply mixed the silence marker with prose; not saying it")


async def paced(frames: AsyncIterable[bytes], *, lead_in_s: float = LEAD_IN_S) -> AsyncIterator[bytes]:
    """Yield 20 ms *frames* on a real-time schedule, *lead_in_s* ahead of it.

    ``due`` is when the listener plays the next frame, so ``due - now`` is
    what it has buffered. The schedule is absolute, so late wakeups do not
    add up. A wait for *frames* shorter than the buffer is absorbed by it,
    and the lead-in refills as the schedule catches up. Once a real gap
    leaves the schedule more than three frames behind, the listener has
    run dry: the schedule restarts from now with a new lead-in. (Resetting
    after every short wait would add a lead-in to what is still buffered,
    and the delay would grow with each gap.)
    """
    due: float | None = None
    async for frame in frames:
        now = time.monotonic()
        if due is None or now - due > _GAP_S:
            due = now
        yield frame
        due += FRAME_S
        delay = due - lead_in_s - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)


def _lowpass_taps(count: int, cutoff_hz: float, rate: int) -> tuple[float, ...]:
    """A Blackman-windowed sinc low-pass FIR, normalized to unity gain at DC."""
    middle = (count - 1) / 2
    taps = []
    for n in range(count):
        x = n - middle
        sinc = 2 * cutoff_hz / rate if x == 0 else math.sin(2 * math.pi * cutoff_hz * x / rate) / (math.pi * x)
        window = 0.42 - 0.5 * math.cos(2 * math.pi * n / (count - 1)) + 0.08 * math.cos(4 * math.pi * n / (count - 1))
        taps.append(sinc * window)
    total = sum(taps)
    return tuple(t / total for t in taps)


def _fixed_point(taps: tuple[float, ...], bits: int) -> tuple[int, ...]:
    """*taps* as integers scaled by 2**bits, summing to exactly 2**bits (unity gain at DC)."""
    fixed = [round(t * (1 << bits)) for t in taps]
    fixed[len(fixed) // 2] += (1 << bits) - sum(fixed)
    return tuple(fixed)


# Before keeping every third sample, everything above 16 kHz's 8 kHz Nyquist
# must go, or it folds back as audible tones (10 kHz would sound at 6 kHz).
# 95 taps (47 samples, about 1 ms, of delay) cut off at 7 kHz: flat within
# 0.1 dB to 6 kHz, so wideband speech keeps its sibilants, about 38 dB down
# at 8 kHz and more than 75 dB from 8.5 kHz on.
_TAP_BITS = 20
_ANTI_ALIAS = _fixed_point(_lowpass_taps(95, 7000, CALL_RATE), _TAP_BITS)
_ROUND = 1 << (_TAP_BITS - 1)
# int64 holds any sum exactly: 95 taps below 2**20 times samples below 2**15 stay under 2**42.
_ANTI_ALIAS_NP = np.array(_ANTI_ALIAS, dtype=np.int64)


class FrameConverter:
    """Converts one stream's frames, each direction keeping its filter state.

    Up to the session, ``ratecv`` keeps its state; down to the phone, the
    anti-alias FIR keeps the previous frame's tail. The state carries the
    filters across frame boundaries, so a stream converted frame by frame
    has no clicks at every 20 ms. Each output frame is the exact size of
    its input's duration: the upsampler's first output is a few samples
    short, and that gap is filled with silence at the start of the stream.
    """

    def __init__(self) -> None:
        self._up_state = None
        self._up = bytearray()
        # The previous frame's last samples, which the filter reads across the boundary.
        self._history = np.zeros(len(_ANTI_ALIAS) - 1, dtype=np.int64)
        self._phase = 0  # offset of the next kept sample in the next frame

    def from_phone(self, pcm: bytes) -> bytes:
        """16 kHz mono from the phone → 48 kHz stereo for the voice session (640 → 3840 bytes)."""
        mono, self._up_state = audioop.ratecv(pcm, 2, 1, PHONE_RATE, CALL_RATE, self._up_state)
        mono = self._exact(self._up, mono, len(pcm) * CALL_RATE // PHONE_RATE)
        return audioop.tostereo(mono, 2, 1, 1)

    def to_phone(self, pcm: bytes) -> bytes:
        """48 kHz stereo from the voice session → 16 kHz mono for the phone (3840 → 640 bytes).

        Low-pass filtered, then every third sample kept. Only the kept
        samples are filtered. Each is an exact integer sum over the
        fixed-point taps (numpy, int64), rounded once, so no rounding error
        builds up across the taps and silence stays exactly silent.
        """
        samples = np.frombuffer(audioop.tomono(pcm, 2, 0.5, 0.5), dtype="<i2")
        buffer = np.concatenate((self._history, samples))
        windows = sliding_window_view(buffer, len(_ANTI_ALIAS))[self._phase:len(samples):_DECIMATION]
        kept = (windows @ _ANTI_ALIAS_NP + _ROUND) >> _TAP_BITS
        self._history = buffer[len(samples):]
        self._phase = (self._phase - len(samples)) % _DECIMATION
        return np.clip(kept, -32768, 32767).astype("<i2").tobytes()

    @staticmethod
    def _exact(buffer: bytearray, data: bytes, size: int) -> bytes:
        buffer.extend(data)
        if len(buffer) < size:
            buffer[:0] = bytes(size - len(buffer))
        out = bytes(buffer[:size])
        del buffer[:size]
        return out


def from_phone(pcm: bytes) -> bytes:
    """Convert one frame on its own; a stream keeps a ``FrameConverter`` instead."""
    return FrameConverter().from_phone(pcm)


def to_phone(pcm: bytes) -> bytes:
    """Convert one frame on its own; a stream keeps a ``FrameConverter`` instead."""
    return FrameConverter().to_phone(pcm)


class SttStream:
    """One utterance streamed live to flash-voice-server's WebSocket STT endpoint.

    Frames go out as they are captured; ``on_partial`` sees each running
    hypothesis, and ``final`` returns the transcript shortly after ``finish``.
    """

    def __init__(self, http: aiohttp.ClientSession, uri: str, on_partial: Callable[[str], None]) -> None:
        self._frames: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._on_partial = on_partial
        self._task = asyncio.create_task(self._run(http, uri))
        # A dropped utterance may never await its result.
        self._task.add_done_callback(lambda task: task.cancelled() or task.exception())

    def send(self, pcm: bytes) -> None:
        if not self._task.done():
            self._frames.put_nowait(pcm)

    def finish(self) -> None:
        self._frames.put_nowait(None)

    def cancel(self) -> None:
        self._task.cancel()

    async def final(self, timeout: float = 10) -> str:
        try:
            return await asyncio.wait_for(self._task, timeout)
        except TimeoutError:
            raise RuntimeError("STT stream gave no final transcript in time") from None

    async def _run(self, http: aiohttp.ClientSession, uri: str) -> str:
        separator = "&" if "?" in uri else "?"
        async with http.ws_connect(f"{uri}{separator}sample_rate=48000&channels=2") as ws:
            reader = asyncio.create_task(self._read(ws))
            try:
                while (frame := await self._frames.get()) is not None:
                    if reader.done():
                        break
                    await ws.send_bytes(frame)
                if not reader.done():
                    await ws.send_str(json.dumps({"type": "stop"}))
                return await reader
            finally:
                reader.cancel()

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> str:
        async for message in ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(message.data)
            if data.get("type") == "partial":
                self._on_partial(data.get("text", ""))
            elif data.get("type") == "final":
                return data.get("text", "").strip()
            elif data.get("type") == "error":
                raise RuntimeError(f"STT stream error: {data.get('message')}")
        raise RuntimeError("STT stream closed without a transcript")


class TtsStream:
    """One reply spoken through flash-voice-server's TTS stream while it is written.

    ``feed`` takes the reply's text as it arrives and ``finish`` ends it.
    The text goes through ``voice.SpeechText``, which releases whole
    sentences, sanitized for speech, and never speaks a ``[SILENCE]``
    reply; both return what they released. The TTS socket opens with the
    first released sentence, so a silent reply opens none.

    The audio collects in ``source`` (a ``voice.StreamingPCMSource``, each
    sentence's audio marked with its text), which a call plays. Iterating
    the stream instead yields its 48 kHz stereo frames as they are
    synthesized, waiting through gaps, and ends once the reply is spoken
    or synthesis stops; ``wait`` then raises a synthesis failure.
    Synthesis is stopped and ``source`` ends when the TTS server sends no
    audio for ``TTS_IDLE_TIMEOUT_S`` while it owes some (text sent since its
    last audio, or the reply has ended and synthesis has not): a watchdog
    runs beside synthesis, so a hung server can hold neither the reader nor
    a call playing ``source``; ``wait`` then raises ``TimeoutError``.
    ``waiting_sound`` plays the processing sound through a long gap in a
    played ``source`` (see ``StreamingPCMSource``).

    The pieces it runs on live in ``voice``, which imports this module, so
    they are looked up when a stream is made.
    """

    def __init__(self, http: aiohttp.ClientSession, url: str, voice: str | None, *,
                 waiting_sound: bool = False) -> None:
        from . import voice as voice_module

        self._voice_module = voice_module
        self._http = http
        self._url = url
        self._voice = voice
        self._text = voice_module.SpeechText()
        self._texts: asyncio.Queue[str | None] = asyncio.Queue()
        self.source: StreamingPCMSource = voice_module.StreamingPCMSource(waiting_sound=waiting_sound)
        self._producer: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._gave_up: TimeoutError | None = None  # set when the watchdog stopped a hung server
        self._finished = False
        self._finished_at = 0.0
        self._pending_since: float | None = None  # text sent and no audio since

    @property
    def speaking(self) -> bool:
        """Some of the reply went to synthesis."""
        return self._producer is not None

    @property
    def synthesis_done(self) -> bool:
        return self._producer is None or self._producer.done()

    def feed(self, text: str) -> str:
        return self._queue(self._text.feed(text))

    def finish(self) -> str:
        """End the reply: speak what is left, and let synthesis end."""
        if self._finished:
            return ""
        rest = self._queue(self._text.finish())
        self._finished, self._finished_at = True, time.monotonic()
        if self._producer is None:
            self.source.finish()  # nothing to say: the frames end now
        else:
            self._texts.put_nowait(None)
        return rest

    def _queue(self, text: str) -> str:
        if not text or self._finished:
            return ""
        if self._producer is None:
            self._producer = asyncio.create_task(self._voice_module.synthesize_stream(
                self._http, self._url, self._voice, self._texts, self.source,
            ))
            self._watchdog = asyncio.create_task(self._watch_idle(self._producer))
        if self._pending_since is None or self._pending_since <= self.source.last_audio:
            self._pending_since = time.monotonic()
        self._texts.put_nowait(text)
        return text

    def _idle_deadline(self) -> float | None:
        """When the TTS server counts as hung, if it owes audio now."""
        if self._producer is None or self._producer.done():
            return None
        last = self.source.last_audio
        if self._finished:
            return max(last, self._finished_at) + TTS_IDLE_TIMEOUT_S
        if self._pending_since is not None and self._pending_since > last:
            return self._pending_since + TTS_IDLE_TIMEOUT_S
        return None

    async def _watch_idle(self, producer: asyncio.Task) -> None:
        """Stop synthesis, and end ``source``, once the server is idle past its deadline."""
        while not producer.done():
            deadline = self._idle_deadline()
            if deadline is not None and time.monotonic() >= deadline:
                log.warning("TTS stream sent no audio for %.0f s; giving up on the rest", TTS_IDLE_TIMEOUT_S)
                self._gave_up = TimeoutError(f"TTS server sent no audio for {TTS_IDLE_TIMEOUT_S:.0f} s")
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
                self.source.finish()  # also when synthesis was cancelled before it ran
                return
            # Rechecked at least every second: text fed meanwhile starts a deadline.
            wait = _IDLE_CHECK_S if deadline is None else min(_IDLE_CHECK_S, deadline - time.monotonic())
            await asyncio.wait({producer}, timeout=max(wait, 0))

    async def wait(self) -> None:
        """Wait until synthesis ends; raises its failure (``TimeoutError`` when the server hung)."""
        if self._producer is None:
            return
        await asyncio.gather(self._producer, return_exceptions=True)
        if self._watchdog is not None:
            await self._watchdog  # ends with synthesis, having ended ``source`` if it gave up
        if self._gave_up is not None:
            raise self._gave_up
        await self._producer

    async def close(self) -> BaseException | None:
        """Stop synthesis if it is still running; return how it ended (None when it succeeded)."""
        self._finished = True
        if self._producer is None:
            self.source.finish()
            return None
        if not self._producer.done():
            self._producer.cancel()
        (result,) = await asyncio.gather(self._producer, return_exceptions=True)
        if self._watchdog is not None:
            await asyncio.gather(self._watchdog, return_exceptions=True)
        return self._gave_up or result

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            frame = self.source.take()
            if frame:
                yield frame
            elif frame is None:
                # More audio, or the end of synthesis (the idle watchdog ends a hung one).
                await self.source.wait_for_audio()
            else:
                return
