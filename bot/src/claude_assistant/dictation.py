"""Dictation: the app's ``WS /app/v2/dictate`` socket, speech in and its transcript out.

The phone streams 16 kHz mono 16-bit frames, as on ``/ask``, and sends
``{"type": "end"}`` when the user is done. Claub hears them through the
Whisper service at ``CLAUB_DICTATION_STT_URL`` (claub-stt,
``scripts/stt/``), not the live speech server calls use: dictation is
sent unread, so the transcript is worth waiting for. The audio is cut
into segments Whisper hears whole (it hears 30 s at a time): one opens
with the first loud frame (and ``LEAD_IN_SECONDS`` before it), and
closes at a pause of ``SEGMENT_PAUSE_SECONDS`` once it holds
``SEGMENT_SOFT_SECONDS``, or at ``SEGMENT_MAX_SECONDS`` whatever is
said. Closed segments are recognized in order while the user goes on
talking, each with a prompt of the words to expect (claub.yaml's
``dictation_words`` and the open topics' titles) and the text before it.
Each recognized segment sends the whole transcript so far as
``partial``; ``end`` sends ``final`` with all of it once every segment
is recognized, and closes. Nothing is asked, stored or sent: the client
puts the text where it likes (the app sends it as a typed message).

A pause does not end dictation; only ``end``, the socket closing or
``MAX_DICTATION_SECONDS`` of audio do. A recognition that fails is
retried for ``RETRY_SECONDS`` (once only while the segment before failed
too); a segment that still fails is written into the transcript as a
bracketed note of its length, so the reader knows something is missing,
and a dictation whose every segment failed ends ``error``.

**Resuming (2.11).** ``/dictate?dictation=<id>`` names the dictation
(the client's own id, scoped to the signed-in caller). Its audio and
transcript then outlive the socket: when the socket drops, recognition
goes on, and a socket opened with the same id within ``RESUME_SECONDS``
carries on where it left off (it is sent the transcript so far, and its
``end`` gets the same ``final``, also after the first ``end`` was
heard). Without an id, closing the socket drops the dictation.

No transcript text is logged (AGENTS.md, "No speech content in logs"):
only lengths and counts.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable

import aiohttp
from starlette.websockets import WebSocket, WebSocketDisconnect

from claude_assistant import speech

log = logging.getLogger(__name__)

STT_ENV = "CLAUB_DICTATION_STT_URL"
TRANSCRIBE_PATH = "/v1/transcribe"
# The phone's audio: 16 kHz mono, 16-bit, what claub-stt takes.
BYTES_PER_SECOND = 16000 * 2
MAX_DICTATION_SECONDS = 600
SEGMENT_SOFT_SECONDS = 20
SEGMENT_PAUSE_SECONDS = 0.6
SEGMENT_MAX_SECONDS = 28
LEAD_IN_SECONDS = 0.3
RETRY_SECONDS = 120
RETRY_DELAYS = (1, 2, 4, 8, 15)
REQUEST_TIMEOUT_SECONDS = 120
RESUME_SECONDS = 600
SEND_TIMEOUT_SECONDS = 5
VOCABULARY_CHARS = 500
CONTEXT_CHARS = 300
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def stt_url() -> str | None:
    """claub-stt's base URL, or None when the deployment names none (then there is no dictation)."""
    return (os.environ.get(STT_ENV) or "").strip().rstrip("/") or None


def valid_id(value: str | None) -> bool:
    return value is None or bool(_ID.match(value))


def vocabulary(words: Iterable[str], limit: int = VOCABULARY_CHARS) -> str:
    """The words to expect, once each, as one comma-separated sentence of at most *limit* characters."""
    seen: set[str] = set()
    kept: list[str] = []
    length = 0
    for word in words:
        word = " ".join(str(word).split())
        if not word or word.lower() in seen or length + len(word) + 2 > limit:
            continue
        seen.add(word.lower())
        kept.append(word)
        length += len(word) + 2
    return ", ".join(kept) + "." if kept else ""


class _Segment:
    def __init__(self) -> None:
        self.pcm = bytearray()
        self.quiet = 0  # bytes since the last loud frame
        self.text = ""
        self.failed = False


class Dictation:
    """One dictation's audio and transcript, heard over one socket or, with an id, several in turn."""

    def __init__(self, url: str, vocabulary: str, on_gone: Callable[[], None] | None = None) -> None:
        self._url = url + TRANSCRIBE_PATH
        self._vocabulary = vocabulary
        self._on_gone = on_gone
        self._segments: list[_Segment] = []
        self._current: _Segment | None = None
        self._lead_in = bytearray()
        self._heard = 0
        self._ready: asyncio.Queue[_Segment | None] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._result: asyncio.Future[dict] | None = None
        self._ws: WebSocket | None = None
        self._outbox: _Outbox | None = None  # the attached socket's
        self._shown = ""
        self._expiry: asyncio.TimerHandle | None = None
        self._down = False  # a segment just failed every retry: the next ones try once until one succeeds
        self.last_active = time.monotonic()

    def text(self) -> str:
        return " ".join(s.text for s in self._segments if s.text)

    @property
    def finished(self) -> bool:
        return self._result is not None and self._result.done()

    # --- one socket ---

    async def serve(self, websocket: WebSocket) -> None:
        """Hear *websocket* until ``end`` or until it closes; on ``end``, send ``final`` (or ``ended``) and close."""
        self._attach(websocket)
        ended = False
        try:
            ended = await self._receive(websocket)
        finally:
            if not ended:
                self._detach(websocket)
        if ended:
            result = await self.finish()
            await self._deliver(websocket, result)

    def _attach(self, websocket: WebSocket) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        if self._outbox is not None:
            self._outbox.close()  # the newer socket wins; close the older one
        self._ws, self._outbox = websocket, _Outbox(websocket)
        if self._worker is None:
            self._worker = asyncio.create_task(self._recognize())
        if self._shown and not self.finished:
            self._send({"type": "partial", "text": self._shown})

    def _detach(self, websocket: WebSocket) -> None:
        if self._ws is websocket:
            self._ws = None
            if self._outbox is not None:
                self._outbox.close()
                self._outbox = None
            self.last_active = time.monotonic()
            if self._on_gone is not None:
                self._on_gone()

    async def _receive(self, websocket: WebSocket) -> bool:
        """Frames into segments until ``end`` (True) or the socket closes (False)."""
        while True:
            try:
                message = await websocket.receive()
            except (WebSocketDisconnect, OSError, RuntimeError):
                return False
            if message["type"] == "websocket.disconnect":
                return False
            if self._ws is not websocket:
                return False  # replaced by a newer socket
            data = message.get("bytes")
            if data is None:
                if _frame_type(message.get("text")) == "end":
                    return True
                continue
            if len(data) % 2:
                continue  # not 16-bit audio
            if self._result is not None:
                continue  # already finishing: the transcript is settled
            self._feed(data)
            if self._heard >= MAX_DICTATION_SECONDS * BYTES_PER_SECOND:
                return True

    # --- audio into segments ---

    def _feed(self, pcm: bytes) -> None:
        loud = speech.loud(pcm)
        current = self._current
        if current is None:
            if not loud:
                self._lead_in += pcm
                del self._lead_in[:max(0, len(self._lead_in) - int(LEAD_IN_SECONDS * BYTES_PER_SECOND))]
                return
            current = self._current = _Segment()
            current.pcm += self._lead_in
            self._lead_in.clear()
            self._segments.append(current)
        current.pcm += pcm
        self._heard += len(pcm)
        current.quiet = 0 if loud else current.quiet + len(pcm)
        if len(current.pcm) >= SEGMENT_MAX_SECONDS * BYTES_PER_SECOND or (
                len(current.pcm) >= SEGMENT_SOFT_SECONDS * BYTES_PER_SECOND
                and current.quiet >= SEGMENT_PAUSE_SECONDS * BYTES_PER_SECOND):
            self._close_segment()

    def _close_segment(self) -> None:
        if self._current is not None:
            self._ready.put_nowait(self._current)
            self._current = None

    # --- recognition ---

    async def finish(self) -> dict:
        """Recognize what is left and settle the transcript: the frame to send (the same for every caller)."""
        if self._result is None:
            self._result = asyncio.get_running_loop().create_future()
            self._close_segment()
            self._ready.put_nowait(None)
            if self._worker is None:
                self._worker = asyncio.create_task(self._recognize())
        return await asyncio.shield(self._result)

    async def _recognize(self) -> None:
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS, sock_connect=3)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                while (segment := await self._ready.get()) is not None:
                    await self._recognize_one(http, segment)
                    self._changed()
            text = self.text()
            log.info("Dictation heard %d segments, %.1f s, %d chars (%d failed)", len(self._segments),
                     self._heard / BYTES_PER_SECOND, len(text), sum(s.failed for s in self._segments))
            if any(char.isalnum() for char in text) and not all(s.failed for s in self._segments):
                frame = {"type": "final", "text": text}
            elif self._segments and all(s.failed for s in self._segments):
                frame = {"type": "ended", "reason": "error"}
            else:
                frame = {"type": "ended", "reason": "no_speech"}
        except asyncio.CancelledError:
            frame = {"type": "ended", "reason": "error"}
            raise
        finally:
            if self._result is not None and not self._result.done():
                self._result.set_result(frame)

    async def _recognize_one(self, http: aiohttp.ClientSession, segment: _Segment) -> None:
        seconds = len(segment.pcm) / BYTES_PER_SECOND
        prompt = " ".join(p for p in (self._vocabulary, self.text()[-CONTEXT_CHARS:]) if p)
        deadline = time.monotonic() + (0 if self._down else RETRY_SECONDS)
        attempt = 0
        while True:
            try:
                async with http.post(self._url, params={"prompt": prompt} if prompt else None,
                                     data=bytes(segment.pcm),
                                     headers={"Content-Type": "application/octet-stream"}) as response:
                    if response.status != 200:
                        raise RuntimeError(f"claub-stt answered {response.status}")
                    segment.text = str((await response.json()).get("text") or "").strip()
                segment.pcm = bytearray()
                self._down = False
                return
            except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
                delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
                attempt += 1
                if time.monotonic() + delay > deadline:
                    log.warning("Dictation segment of %.1f s not recognized after %d attempts (%s)", seconds,
                                attempt, type(exc).__name__)
                    segment.failed = True
                    self._down = True
                    segment.text = f"[{max(1, round(seconds))} s of speech could not be transcribed]"
                    segment.pcm = bytearray()
                    return
                log.info("Dictation segment recognition failed (%s); retrying in %d s", type(exc).__name__, delay)
                await asyncio.sleep(delay)

    def _changed(self) -> None:
        if not any(s.text and not s.failed for s in self._segments):
            return  # only notes of failures so far: nothing worth showing (or sending, should it end here)
        text = self.text()
        if text and text != self._shown:
            self._shown = text
            self._send({"type": "partial", "text": text})

    # --- frames out ---

    def _send(self, frame: dict) -> None:
        if self._outbox is not None:
            self._outbox.put(json.dumps(frame))

    async def _deliver(self, websocket: WebSocket, frame: dict) -> None:
        if self._ws is websocket and self._outbox is not None:
            outbox, self._ws, self._outbox = self._outbox, None, None
            outbox.put(json.dumps(frame))
            outbox.close()
            await outbox.drained()

    def close(self) -> None:
        """Drop everything (an expired or unnamed dictation whose socket is gone)."""
        if self._worker is not None:
            self._worker.cancel()
        if self._outbox is not None:
            self._outbox.close()
        if self._result is not None and not self._result.done():
            self._result.cancel()

    def expire_after(self, seconds: float, callback: Callable[[], None]) -> None:
        """Run *callback* after *seconds* unless a socket attaches first (none is attached now)."""
        if self._ws is not None:
            return
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry = asyncio.get_running_loop().call_later(seconds, callback)


class _Outbox:
    """One socket's frames, sent in order by a task of its own, then the socket closed: a socket that has gone
    away (its sends failing, hanging or cancelled) holds up nothing else."""

    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._run())

    def put(self, text: str) -> None:
        self._queue.put_nowait(text)

    def close(self) -> None:
        self._queue.put_nowait(None)

    async def drained(self) -> None:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(asyncio.shield(self._task), SEND_TIMEOUT_SECONDS * 2)

    async def _run(self) -> None:
        with contextlib.suppress(WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
            while (text := await self._queue.get()) is not None:
                await asyncio.wait_for(self._ws.send_text(text), SEND_TIMEOUT_SECONDS)
        with contextlib.suppress(WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
            await asyncio.wait_for(self._ws.close(), SEND_TIMEOUT_SECONDS)


class Dictations:
    """The named dictations waiting for or serving their socket, by (caller, id)."""

    def __init__(self) -> None:
        self._by_key: dict[tuple[str, str], Dictation] = {}

    def __len__(self) -> int:
        return len(self._by_key)

    async def serve(self, websocket: WebSocket, caller: str, dictation_id: str | None, url: str,
                    words: Callable[[], str]) -> None:
        if dictation_id is None:
            dictation = Dictation(url, words())
            try:
                await dictation.serve(websocket)
            finally:
                if not dictation.finished:
                    dictation.close()  # the socket closed: nothing to resume
            return
        key = (caller, dictation_id)
        dictation = self._by_key.get(key)
        if dictation is None:
            dictation = self._by_key[key] = Dictation(url, words(), on_gone=lambda: self._gone(key))
        else:
            log.info("Dictation resumed on a new socket")
        await dictation.serve(websocket)
        if dictation.finished:
            # Kept a while for a client that missed the final (its socket dropped as it was sent).
            self._gone(key)

    def _gone(self, key: tuple[str, str]) -> None:
        dictation = self._by_key.get(key)
        if dictation is None:
            return
        dictation.expire_after(RESUME_SECONDS, lambda: self._expire(key, dictation))

    def _expire(self, key: tuple[str, str], dictation: Dictation) -> None:
        if self._by_key.get(key) is dictation:
            del self._by_key[key]
            dictation.close()


def _frame_type(text: str | None) -> str | None:
    """The ``type`` of a JSON text frame, or None for anything else."""
    try:
        frame = json.loads(text or "")
    except ValueError:
        return None
    return frame.get("type") if isinstance(frame, dict) else None
