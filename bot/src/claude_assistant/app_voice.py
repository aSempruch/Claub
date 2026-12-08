"""App voice calls: a voice session's endpoint and audio over the app's call audio socket.

One ``AppCallEndpoint`` is one call between an agent's voice copy and the
Claub app (``WS /calls/{id}/audio`` in protocol v2). It
exists from the moment the call is prepared, while the phone rings and the
voice copy writes its opening; the app opening the audio socket answers it
(``attach``). ``connect`` then hands the session an ``AppCallAudio``.

An answered call outlives its socket: a socket that closes without a
``hangup`` (a network blip, a Wi-Fi to mobile switch) is ``detach``ed, and
the call waits ``lost_grace_s`` for the app to open a new one, which takes
its place (``attach`` again; ``connected`` is sent on it at once). Audio to
the phone is dropped meanwhile. A call whose socket does not come back ends
``lost``.

Frames on the socket are 20 ms of 16 kHz mono; the session's are 48 kHz
stereo, so each direction goes through a ``speech.FrameConverter``. The phone
records with ``VOICE_COMMUNICATION`` capture and its echo canceller, which is
the echo cancellation ``VoiceEndpoint`` requires.

The connector publishes the call's state changes as ``call`` frames
(``on_state``); a call shows no tool activity.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from claude_assistant.speech import FrameConverter
from claude_assistant.voice import Declined, FrameSource, NoAnswer

log = logging.getLogger(__name__)

FRAME_S = 0.02
# Playback that fell further behind than this (the loop was busy) restarts
# its clock rather than sending a burst of frames to catch up.
MAX_LAG_S = 0.2
# How long an answered call waits for its audio socket to reopen before it ends ``lost``.
LOST_GRACE_S = 20.0


class _NoActivity:
    """An app call shows no tool activity: what the agent says is spoken, and its debrief is what stays."""

    def show(self, event: Any) -> None:
        pass

    async def close(self) -> None:
        pass


class AppCallEndpoint:
    """One app call, as ``VoiceSession``'s ``VoiceEndpoint``.

    ``connect`` waits for the audio socket until ``ring_s`` after the call
    was made (the phone rings that long, the push's TTL), then raises
    ``NoAnswer``; a socket after that is refused. ``decline`` makes it
    raise ``Declined`` and resolves ``declined`` at once, for a caller that
    should not wait for ``connect``. ``present`` is whether the call was
    answered and has not ended (its socket may be reopening); ``has_socket``
    whether it has a socket now.

    ``on_state(endpoint, state)`` tells the connector what happened:
    ``answered`` (the first socket attached), ``connected`` and ``ended``.

    ``direction`` is ``incoming`` when Claub calls the phone (a reminder or
    an agent), ``outgoing`` when the app started the call with ``POST /calls``
    (from ``device_id``, when it said).
    """

    def __init__(
        self, call_id: str, ring_s: float, *, agent: str, conversation_id: str,
        direction: str = "incoming",
        on_state: Callable[[AppCallEndpoint, str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        topic_id: str = "", title: str = "", reminder_id: str | None = None, device_id: str | None = None,
    ) -> None:
        if direction not in ("incoming", "outgoing"):
            raise ValueError(f"direction must be incoming or outgoing, got {direction!r}")
        self.call_id = call_id
        self.agent = agent
        self.direction = direction
        self.conversation_id = conversation_id
        # Its conversation's topic and the topic's title, the reminder it is about, when it was made and when it
        # connected.
        self.topic_id, self.title, self.reminder_id = topic_id, title, reminder_id
        self.device_id = device_id
        self.lost_grace_s = LOST_GRACE_S
        self.started_at = time.time()
        self.connected_at: float | None = None
        self.ring_s = ring_s
        self.state = "ringing"           # ringing | connected | ended
        self.reason: str | None = None   # why it ended
        self._on_state = on_state
        self._clock = clock
        self._deadline = clock() + ring_s
        self._ws: Any = None
        self._answered = asyncio.Event()
        self._declined = False
        self.declined: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._grace: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task] = set()
        self._on_audio: Callable[[bytes], None] | None = None
        self._incoming = FrameConverter()

    def to_json(self) -> dict:
        """Protocol v2's ``Call``."""
        return {
            "id": self.call_id, "conversation_id": self.conversation_id, "topic_id": self.topic_id, "title": self.title,
            "direction": self.direction, "state": self.state, "reason": self.reason,
            "reminder_id": self.reminder_id, "ring_s": int(self.ring_s), "started_at": self.started_at,
        }

    # --- The socket, as the connector sees it ---

    def can_attach(self) -> bool:
        """A socket may open: the call rings, or was answered and has not ended."""
        if self.state == "ended" or self._declined:
            return False
        return self._answered.is_set() or self._clock() < self._deadline

    def has_socket(self) -> bool:
        return self._ws is not None

    def attach(self, ws: Any) -> bool:
        """An audio socket opened. The first answers the call; a later one replaces the one before (closed
        without ``ended``) and, on a connected call, is told ``connected`` at once. False when the call is
        over or rang out."""
        if not self.can_attach():
            return False
        old, self._ws = self._ws, ws
        self._cancel_grace()
        if not self._answered.is_set():
            self._answered.set()
            self._changed("answered")
            return True
        log.info("Call %s audio socket reopened", self.call_id)
        if old is not None:
            self._background(self._close_quietly(old))
        if self.state == "connected":
            self._background(self._send_json(ws, {"type": "connected"}))
        return True

    def detach(self, ws: Any) -> None:
        """Socket *ws* closed without a hangup. If it was the call's, the call waits ``lost_grace_s`` for a
        new one, then ends ``lost``."""
        if ws is not self._ws:
            return  # replaced already
        self._ws = None
        if self.state == "ended":
            return
        log.info("Call %s audio socket lost; waiting %.0f s for it to reopen", self.call_id, self.lost_grace_s)
        self._grace = asyncio.get_running_loop().call_later(self.lost_grace_s, self._lost)

    def _lost(self) -> None:
        self._grace = None
        if self.state != "ended" and self._ws is None:
            log.info("Call %s audio socket did not reopen", self.call_id)
            self._finish("lost")

    def _cancel_grace(self) -> None:
        if self._grace is not None:
            self._grace.cancel()
            self._grace = None

    def _background(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _send_json(ws: Any, data: dict) -> None:
        with contextlib.suppress(Exception):
            await ws.send_json(data)

    @staticmethod
    async def _close_quietly(ws: Any) -> None:
        with contextlib.suppress(Exception):
            await ws.close()

    def decline(self) -> bool:
        """Decline the ringing call; False once it was answered or ended."""
        if not self.can_attach():
            return False
        self._declined = True
        self._answered.set()
        self._finish("declined")
        if not self.declined.done():
            self.declined.set_result(None)
        return True

    def receive_audio(self, pcm: bytes) -> None:
        """One frame from the phone; dropped until the session listens, and after it stops."""
        on_audio = self._on_audio
        if on_audio is None or self.state == "ended" or not pcm or len(pcm) % 2:
            return
        on_audio(self._incoming.from_phone(pcm))

    async def send_audio(self, pcm: bytes) -> None:
        """One frame to the phone; dropped while the socket is reopening."""
        ws = self._ws
        if ws is None or self.state == "ended":
            return
        try:
            await ws.send_bytes(pcm)
        except Exception as exc:  # the socket went away under the send
            log.info("Call %s audio socket closed while sending: %s", self.call_id, exc)
            self.detach(ws)

    async def end(self, reason: str) -> None:
        """End the call: publish ``ended``, then tell the app why and close its socket."""
        if self.state == "ended":
            return
        self._finish(reason)
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.send_json({"type": "ended", "reason": reason})
            with contextlib.suppress(Exception):
                await self._ws.close()

    def stop_receiving(self) -> None:
        self._on_audio = None

    # --- VoiceEndpoint ---

    async def connect(self, on_audio: Callable[[bytes], None]) -> AppCallAudio:
        if not self._answered.is_set():
            try:
                await asyncio.wait_for(self._answered.wait(), max(0.0, self._deadline - self._clock()))
            except TimeoutError:
                self._finish("unanswered")
                raise NoAnswer(f"call {self.call_id} was not answered within {self.ring_s} s") from None
        if self._declined:
            raise Declined(f"call {self.call_id} was declined")
        if self.state == "ended":  # hung up, lost or replaced before the opening was ready
            raise NoAnswer(f"call {self.call_id} ended ({self.reason}) before it connected")
        self._on_audio = on_audio
        # The session plays its opening next.
        self.state = "connected"
        self.connected_at = time.time()
        if self._ws is not None:
            await self._send_json(self._ws, {"type": "connected"})
        self._changed("connected")
        return AppCallAudio(self)

    def turn_activity(self, workspace: Path) -> _NoActivity:
        return _NoActivity()

    def present(self) -> bool:
        return self._answered.is_set() and not self._declined and self.state != "ended"

    # --- Lifecycle ---

    def _finish(self, reason: str) -> None:
        self.state, self.reason = "ended", reason
        self._cancel_grace()
        self._answered.set()  # a connect still waiting gives up
        self._on_audio = None
        self._changed("ended")

    def _changed(self, state: str) -> None:
        if self._on_state is not None:
            try:
                self._on_state(self, state)
            except Exception:
                log.exception("Call %s state hook failed at %s", self.call_id, state)


class AppCallAudio:
    """A connected app call, as ``VoiceSession``'s ``VoiceAudio``.

    ``play`` runs a task that reads one frame every 20 ms, converts it for
    the phone and sends it, then calls ``after(None)`` (``after(error)`` if
    sending failed) when the source ends or playback is stopped, as
    Discord's player does. Nothing is sent while nothing plays. ``clock``
    and ``sleep`` pace it; tests replace them.
    """

    def __init__(self, endpoint: AppCallEndpoint) -> None:
        self._endpoint = endpoint
        self._outgoing = FrameConverter()
        self._task: asyncio.Task | None = None
        self._resumed = asyncio.Event()
        self._resumed.set()
        self.clock: Callable[[], float] = time.monotonic
        self.sleep = asyncio.sleep

    def play(self, source: FrameSource, after: Callable[[Exception | None], None] | None = None) -> None:
        self.stop_playing()
        self._resumed.set()
        self._task = asyncio.get_running_loop().create_task(self._play(source, after))

    async def _play(self, source: FrameSource, after: Callable[[Exception | None], None] | None) -> None:
        error: Exception | None = None
        try:
            due = self.clock()
            while self._endpoint.present():  # frames are dropped while the socket reopens
                if not self._resumed.is_set():
                    await self._resumed.wait()
                    due = self.clock()
                frame = source.read()
                if not frame:
                    break
                await self._endpoint.send_audio(self._outgoing.to_phone(frame))
                due += FRAME_S
                delay = due - self.clock()
                if delay > 0:
                    await self.sleep(delay)
                elif -delay > MAX_LAG_S:
                    due = self.clock()
        except Exception as exc:
            log.exception("Call %s playback failed", self._endpoint.call_id)
            error = exc
        finally:
            if self._task is asyncio.current_task():
                self._task = None
            if after is not None:
                try:
                    after(error)
                except Exception:
                    log.exception("Call %s playback callback failed", self._endpoint.call_id)

    def pause(self) -> None:
        self._resumed.clear()

    def resume(self) -> None:
        self._resumed.set()

    def stop_playing(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()

    def is_playing(self) -> bool:
        return self._task is not None and not self._task.done() and self._resumed.is_set()

    def is_connected(self) -> bool:
        return self._endpoint.present()

    def stop(self) -> None:
        """Stop playing and receiving."""
        self.stop_playing()
        self._endpoint.stop_receiving()

    async def disconnect(self) -> None:
        """End the call (``ended``, reason ``hangup``) and close the socket."""
        self.stop_playing()
        await self._endpoint.end("hangup")
