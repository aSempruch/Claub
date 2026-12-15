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

**Marks (2.25).** A text frame ``{"type": "mark", "name": ...}`` says a file
(a photo just taken) goes with the dictated message at this point of the
audio, and ``[attached: <name>]`` is written into the transcript there: between
segments when no one is open, else at that time inside its segment, between
the words claub-stt places around it (the segment is heard with
``words=1``; without word times the mark goes at the segment's end).
``{"type": "unmark", "name": ...}`` takes it out again (the file was
removed). A name is marked once; marks are never sent to Whisper as context.

**Speculative recognition.** A short dictation is one open segment, and the
client sends ``end`` only after its own silence detection (the watch waits
1.8 s), so recognition would start only then. Instead, once the open segment
has been quiet for ``SPECULATE_AFTER_SECONDS`` (the same loudness that opens
and closes segments) and every segment before it is recognized, its audio so
far is heard ahead, with exactly the request it would get when it closes
(the same prompt; ``words=1`` when it holds marks). When it closes with
nothing loud after that point (quiet after it is silence to Whisper too) and
with the same request (a mark since may add ``words=1``), that answer is its
text, awaited if still coming; otherwise it is heard as usual. Loud audio
after the point makes the speculation stale, and the next pause speculates
again. claub-stt hears one request at a time and cannot stop a decode it has
begun, so a stale one is not cancelled: it is left to finish, and no other is
started for the dictation until it has (one in flight at a time). The real
request is still sent straight away and queues behind it at most. A failed
speculation is not retried; the segment is then heard as usual, retries
included. Its answer is not sent as a ``partial``: with the watch's ``end``
1.8 s into the pause, the ``final`` comes at the same moment.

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
# Quiet in the open segment before it is heard ahead (see "Speculative recognition"): past a breath between words,
# well before the client's own end of speech (1.8 s on the watch).
SPECULATE_AFTER_SECONDS = 0.7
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


MARK_NAME_CHARS = 120


def mark_text(name: str) -> str:
    return f"[attached: {name}]"


def mark_name(value: object) -> str | None:
    """A mark's name made one short line without brackets, or None when nothing is left."""
    if not isinstance(value, str):
        return None
    name = " ".join(value.replace("[", "(").replace("]", ")").split())[:MARK_NAME_CHARS]
    return name or None


class _Mark:
    """A mark between segments."""

    def __init__(self, name: str) -> None:
        self.name = name

    def shown(self) -> str:
        return mark_text(self.name)


class _Segment:
    def __init__(self) -> None:
        self.pcm = bytearray()
        self.quiet = 0  # bytes since the last loud frame
        self.text = ""
        self.failed = False
        self.marks: list[tuple[float, str]] = []  # (seconds into the segment, name)
        self.words: list[dict] | None = None  # claub-stt's word times, asked for when it has marks

    def shown(self) -> str:
        """Its text with its marks between the words heard before and after each."""
        marks = sorted(self.marks)
        if not marks:
            return self.text
        if not self.text:
            return " ".join(mark_text(name) for _, name in marks)
        words = self.words if self.words and not self.failed else None
        if words is None:
            return " ".join([self.text] + [mark_text(name) for _, name in marks])
        out: list[str] = []
        i = 0
        for word in words:
            middle = (word["start"] + word["end"]) / 2
            while i < len(marks) and marks[i][0] <= middle:
                out.append(mark_text(marks[i][1]))
                i += 1
            out.append(word["word"])
        out += [mark_text(name) for _, name in marks[i:]]
        return " ".join(out)


class _Speculation:
    """The open segment heard ahead at a pause: its audio up to there and the request made for it."""

    def __init__(self, segment: _Segment, params: dict, pcm: bytes) -> None:
        self.segment = segment
        self.params = params
        self.pcm = pcm
        self.valid = True  # nothing loud since, so its answer is the segment's
        self.started = time.monotonic()
        self.finished: float | None = None
        self.task: asyncio.Task[dict | None] | None = None

    def running(self) -> bool:
        return self.task is not None and not self.task.done()


class Dictation:
    """One dictation's audio and transcript, heard over one socket or, with an id, several in turn."""

    def __init__(self, url: str, vocabulary: str, on_gone: Callable[[], None] | None = None) -> None:
        self._url = url + TRANSCRIBE_PATH
        self._vocabulary = vocabulary
        self._on_gone = on_gone
        self._segments: list[_Segment] = []
        self._items: list[_Segment | _Mark] = []  # the segments and the marks between them, in order
        self._marked: set[str] = set()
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
        self._recognizing = False  # the worker is hearing a segment
        self._speculation: _Speculation | None = None  # the latest, stale or not; one at a time
        self._speculated = 0
        self._speculations_used = 0
        self.last_active = time.monotonic()

    def text(self) -> str:
        """The transcript, marks included."""
        return " ".join(t for item in self._items if (t := item.shown()))

    def _heard_text(self) -> str:
        """The words alone: what Whisper is given as the text before."""
        return " ".join(s.text for s in self._segments if s.text and not s.failed)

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
                frame = _frame(message.get("text"))
                kind = frame.get("type")
                if kind == "end":
                    return True
                if kind in ("mark", "unmark") and self._result is None and (name := mark_name(frame.get("name"))):
                    self._mark(name) if kind == "mark" else self._unmark(name)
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
            self._items.append(current)
        current.pcm += pcm
        self._heard += len(pcm)
        current.quiet = 0 if loud else current.quiet + len(pcm)
        if loud and self._speculation is not None and self._speculation.segment is current:
            self._speculation.valid = False  # said more after it
        if len(current.pcm) >= SEGMENT_MAX_SECONDS * BYTES_PER_SECOND or (
                len(current.pcm) >= SEGMENT_SOFT_SECONDS * BYTES_PER_SECOND
                and current.quiet >= SEGMENT_PAUSE_SECONDS * BYTES_PER_SECOND):
            self._close_segment()
        elif current.quiet >= SPECULATE_AFTER_SECONDS * BYTES_PER_SECOND:
            self._speculate(current)

    def _mark(self, name: str) -> None:
        if name in self._marked:
            return  # sent again on a resumed socket
        self._marked.add(name)
        if self._current is not None:
            self._current.marks.append((len(self._current.pcm) / BYTES_PER_SECOND, name))
        else:
            self._items.append(_Mark(name))
            self._changed()
        self._recheck_speculation()

    def _unmark(self, name: str) -> None:
        if name not in self._marked:
            return
        self._marked.discard(name)
        self._items = [i for i in self._items if not (isinstance(i, _Mark) and i.name == name)]
        for segment in self._segments:
            segment.marks = [m for m in segment.marks if m[1] != name]
        self._changed()
        self._recheck_speculation()

    def _close_segment(self) -> None:
        if self._current is not None:
            self._ready.put_nowait(self._current)
            self._current = None

    # --- speculative recognition ---

    def _speculate(self, segment: _Segment) -> None:
        """Hear the open *segment* ahead, unless one is in flight, this pause was already heard, or an earlier
        segment is still being recognized (its text is part of this one's prompt)."""
        spec = self._speculation
        if spec is not None and (spec.running() or (spec.valid and spec.segment is segment)):
            return
        if self._recognizing or not self._ready.empty() or self._worker is None:
            return
        spec = self._speculation = _Speculation(segment, self._params(segment), bytes(segment.pcm))
        spec.task = asyncio.create_task(self._hear_ahead(spec))
        self._speculated += 1

    async def _hear_ahead(self, spec: _Speculation) -> dict | None:
        try:
            async with aiohttp.ClientSession(timeout=_timeout()) as http:
                return await self._ask(http, spec.pcm, spec.params)
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as exc:
            log.info("Dictation speculative recognition failed (%s)", type(exc).__name__)
            return None
        finally:
            spec.pcm = b""
            spec.finished = time.monotonic()

    def _recheck_speculation(self) -> None:
        """A mark or unmark may change the request its segment needs (``words=1``): then the speculation is stale."""
        spec = self._speculation
        if spec is not None and spec.valid and spec.params != self._params(spec.segment):
            spec.valid = False

    async def _speculative(self, segment: _Segment, params: dict) -> dict | None:
        """The speculation's answer for *segment* when it still holds (awaited if still coming), else None."""
        spec = self._speculation
        if spec is None or spec.task is None:
            return None
        if spec.segment is not segment or not spec.valid or spec.params != params:
            if spec.running():
                log.info("Dictation segment queued behind a stale speculative recognition (%.1f s in)",
                         time.monotonic() - spec.started)
            return None
        asked = time.monotonic()
        body = await spec.task
        if body is None:
            return None
        took = (spec.finished or asked) - spec.started
        waited = time.monotonic() - asked
        self._speculations_used += 1
        log.info("Dictation speculative final used: heard in %.1f s, waited %.1f s, about %.1f s saved",
                 took, waited, max(0.0, took - waited))
        return body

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
        try:
            async with aiohttp.ClientSession(timeout=_timeout()) as http:
                while (segment := await self._ready.get()) is not None:
                    self._recognizing = True
                    try:
                        await self._recognize_one(http, segment)
                    finally:
                        self._recognizing = False
                    self._changed()
            text = self.text()
            log.info("Dictation heard %d segments, %.1f s, %d chars (%d failed; %d speculative, %d used)",
                     len(self._segments), self._heard / BYTES_PER_SECOND, len(text),
                     sum(s.failed for s in self._segments), self._speculated, self._speculations_used)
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

    def _params(self, segment: _Segment) -> dict:
        """claub-stt's query for *segment*, given what is heard before it (the same for a speculation)."""
        prompt = " ".join(p for p in (self._vocabulary, self._heard_text()[-CONTEXT_CHARS:]) if p)
        params = {"prompt": prompt} if prompt else {}
        if segment.marks:
            params["words"] = "1"
        return params

    async def _ask(self, http: aiohttp.ClientSession, pcm: bytes, params: dict) -> dict:
        async with http.post(self._url, params=params or None, data=pcm,
                             headers={"Content-Type": "application/octet-stream"}) as response:
            if response.status != 200:
                raise RuntimeError(f"claub-stt answered {response.status}")
            body = await response.json()
        if not isinstance(body, dict):
            raise ValueError("claub-stt answered no object")
        return body

    def _heard_as(self, segment: _Segment, body: dict) -> None:
        segment.text = str(body.get("text") or "").strip()
        segment.words = _words(body.get("words"))
        segment.pcm = bytearray()
        self._down = False

    async def _recognize_one(self, http: aiohttp.ClientSession, segment: _Segment) -> None:
        seconds = len(segment.pcm) / BYTES_PER_SECOND
        params = self._params(segment)
        if (body := await self._speculative(segment, params)) is not None:
            self._heard_as(segment, body)
            return
        deadline = time.monotonic() + (0 if self._down else RETRY_SECONDS)
        attempt = 0
        while True:
            try:
                self._heard_as(segment, await self._ask(http, bytes(segment.pcm), params))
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
        if self._speculation is not None and self._speculation.task is not None:
            self._speculation.task.cancel()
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


def _timeout() -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS, sock_connect=3)


def _frame(text: str | None) -> dict:
    """A JSON text frame, or {} for anything else."""
    try:
        frame = json.loads(text or "")
    except ValueError:
        return {}
    return frame if isinstance(frame, dict) else {}


def _words(value: object) -> list[dict] | None:
    """claub-stt's ``words`` as ``{"word", "start", "end"}`` with numbers, or None when it sent none usable."""
    if not isinstance(value, list):
        return None
    words = []
    for w in value:
        if isinstance(w, dict) and isinstance(w.get("word"), str) and w["word"].strip() \
                and isinstance(w.get("start"), (int, float)) and isinstance(w.get("end"), (int, float)):
            words.append({"word": w["word"].strip(), "start": float(w["start"]), "end": float(w["end"])})
    return words or None
