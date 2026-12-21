"""App voice calls: the call endpoint and its audio, and calls through the connector and the core's one call slot.

The voice session is a stand-in that joins through the endpoint as
``VoiceSession`` does (its opening is ready, then it connects), so nothing
reaches the voice server or starts a CLI. Push is a ``FakePush``. Requests
go through Starlette's TestClient (protocol v2; test_app_v2_calls.py has its
call routes), and async work runs on its portal loop.
"""
from __future__ import annotations

import asyncio
import json
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_assistant import app_voice
from claude_assistant import voice_calls
from claude_assistant.app_voice import AppCallAudio, AppCallEndpoint
from claude_assistant.reach import Step
from claude_assistant.voice import Declined, NoAnswer
from tests.fakes import V2Harness


def eventually(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition never became true")


class States:
    """Records an endpoint's ``on_state`` calls."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str | None]] = []

    def __call__(self, endpoint: AppCallEndpoint, state: str) -> None:
        self.seen.append((state, endpoint.reason))


class FakeSocket:
    """The parts of a Starlette WebSocket the call endpoint uses."""

    def __init__(self) -> None:
        self.sent: list[bytes | dict] = []
        self.closed = False

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed = True

    def texts(self) -> list[dict]:
        return [m for m in self.sent if isinstance(m, dict)]

    def frames(self) -> list[bytes]:
        return [m for m in self.sent if isinstance(m, bytes)]


class FakeSession:
    """Stands in for ``VoiceSession``: its opening is ready at once, then it joins through the endpoint."""

    made: list[FakeSession] = []
    # How long writing the opening takes, before the session connects.
    opening_s = 0.0

    def __init__(self, **kwargs) -> None:
        self.agent_name = kwargs["agent_name"]
        self.endpoint = kwargs["endpoint"]
        self.heard: list[bytes] = []
        self.audio = None
        self.prompt: str | None = None
        self.conversation_id = kwargs.get("conversation_id")
        self.stopped = False
        self.handed_off = False
        self.cancelled = False
        FakeSession.made.append(self)

    async def start(self, initial_prompt: str) -> None:
        self.prompt = initial_prompt
        try:
            await asyncio.sleep(self.opening_s)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.audio = await self.endpoint.connect(self.heard.append)

    # Set to an Event to hold the handoff (the voice copy writing its summary) until it is set.
    handoff_gate: asyncio.Event | None = None

    async def hang_up(self) -> None:
        self.stopped = True
        if self.audio is not None:
            self.audio.stop()
            await self.audio.disconnect()

    async def hand_off(self) -> None:
        if FakeSession.handoff_gate is not None:
            await FakeSession.handoff_gate.wait()
        self.handed_off = True


class Harness(V2Harness):
    """``V2Harness`` with ``FakeSession`` calls, a phone that rings (``dev-1``) and main's ceiling at a call.

    Without *discord* it is an app-only instance. ``calls`` lists each call
    frame the connector sent, as (state, reason); ``frames`` the frames' calls.
    """

    def __init__(self, tmp_path: Path, monkeypatch, *, discord: bool = True) -> None:
        FakeSession.made = []
        FakeSession.opening_s = 0.0
        FakeSession.handoff_gate = None
        super().__init__(tmp_path, monkeypatch)
        if not discord:
            self.core._connectors.remove(self.discord)
            self.discord = None
        monkeypatch.setattr(voice_calls, "VoiceSession", FakeSession)
        monkeypatch.setattr(self.core.runtime.builder, "build_voice_process", lambda agent, conv: MagicMock())
        self.frames: list[dict] = []
        sent = self.app._call_frame

        def record(endpoint: AppCallEndpoint) -> None:
            self.frames.append(endpoint.to_json())
            sent(endpoint)

        monkeypatch.setattr(self.app, "_call_frame", record)
        self.store.devices.register("dev-1", kind="fcm", target="tok-1", name="S24",
                                    capabilities=["calls", "silent_push"])
        self.store.topics.set_setting(self.topic(), "ceiling", "call", actor="test")

    def calls(self, call_id: str | None = None) -> list[tuple[str, str | None]]:
        return [(c["state"], c["reason"]) for c in self.frames if call_id is None or c["id"] == call_id]

    def pushed(self, type_: str) -> list[tuple[dict, int]]:
        return [(data, ttl) for _, data, ttl in self.push.sent if data["type"] == type_]

    def audio(self, call_id: str):
        return self.client.websocket_connect(f"/app/v2/calls/{call_id}/audio", headers=self.headers)

    def place(self, device_id: str | None = None) -> str:
        """The user calls main from the app (from *device_id*); returns the call's id."""
        r = self.post("/calls", {"topic_id": self.topic(), **({"device_id": device_id} if device_id else {})})
        assert r.status_code == 201, r.text
        return r.json()["call"]["id"]

    def set_ring_s(self, seconds: int) -> None:
        self.run(self.core.reach_engine.update_settings, {"escalation": {"ring_s": seconds}})


@pytest.fixture(autouse=True)
def _voice_server(monkeypatch):
    """The deployment names the voice server; calls here never reach it."""
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _tone_frame(value: int = 3000) -> bytes:
    return struct.pack("<320h", *([value, -value] * 160))


# --- The endpoint and its audio ---


def _endpoint(ring_s: float = 45, **kwargs) -> tuple[AppCallEndpoint, States]:
    states = States()
    return AppCallEndpoint("call_1", ring_s, agent="main", conversation_id="c_1", on_state=states, **kwargs), states


@pytest.mark.asyncio
async def test_call_connects_when_socket_attaches() -> None:
    endpoint, states = _endpoint(topic_id="t_1", title="Main")
    assert endpoint.to_json()["state"] == "ringing" and endpoint.to_json()["conversation_id"] == "c_1"
    assert not endpoint.present()
    heard: list[bytes] = []
    connecting = asyncio.create_task(endpoint.connect(heard.append))
    await asyncio.sleep(0.01)
    assert not connecting.done()  # still ringing

    ws = FakeSocket()
    assert endpoint.attach(ws)
    audio = await asyncio.wait_for(connecting, 1)
    assert isinstance(audio, AppCallAudio) and audio.is_connected()
    assert endpoint.present() and endpoint.connected_at is not None
    assert ws.texts() == [{"type": "connected"}]
    assert states.seen == [("answered", None), ("connected", None)]

    # The phone's 16 kHz mono frames reach the session as 48 kHz stereo.
    endpoint.receive_audio(_tone_frame())
    assert [len(frame) for frame in heard] == [3840]

    await audio.disconnect()
    assert ws.texts()[-1] == {"type": "ended", "reason": "hangup"} and ws.closed
    assert states.seen[-1] == ("ended", "hangup") and endpoint.to_json()["reason"] == "hangup"
    assert not endpoint.present() and not audio.is_connected()


@pytest.mark.asyncio
async def test_socket_opened_before_the_opening_is_ready_connects_at_once() -> None:
    """An outgoing call: the app opens the socket right after the 201, before the opening can play."""
    endpoint, _ = _endpoint(direction="outgoing")
    ws = FakeSocket()
    assert endpoint.attach(ws)
    assert ws.texts() == []  # "connected" waits for the opening
    endpoint.receive_audio(_tone_frame())  # nobody listens yet: dropped
    audio = await asyncio.wait_for(endpoint.connect(lambda pcm: None), 1)
    assert audio.is_connected() and ws.texts() == [{"type": "connected"}]
    assert endpoint.to_json()["direction"] == "outgoing"


@pytest.mark.asyncio
async def test_endpoint_times_out_or_is_declined() -> None:
    endpoint, states = _endpoint(0.05)
    with pytest.raises(NoAnswer):
        await endpoint.connect(lambda pcm: None)
    assert states.seen == [("ended", "unanswered")]
    assert not endpoint.attach(FakeSocket())  # too late

    endpoint, states = _endpoint()
    connecting = asyncio.create_task(endpoint.connect(lambda pcm: None))
    await asyncio.sleep(0)
    assert endpoint.decline()
    with pytest.raises(Declined):
        await asyncio.wait_for(connecting, 1)
    assert states.seen == [("ended", "declined")] and endpoint.declined.done()
    assert not endpoint.attach(FakeSocket()) and not endpoint.decline()


@pytest.mark.asyncio
async def test_attach_after_ring_s_is_refused() -> None:
    """The ring deadline holds on attach too, even before ``connect`` notices it passed."""
    clock = FakeClock()
    endpoint, _ = _endpoint(clock=clock)
    clock.now += 44.9
    assert endpoint.can_attach()
    clock.now += 0.2
    assert not endpoint.can_attach() and not endpoint.attach(FakeSocket())
    assert not endpoint.has_socket()
    assert not endpoint.decline()


@pytest.mark.asyncio
async def test_a_lost_socket_reopens_and_the_call_carries_on() -> None:
    endpoint, states = _endpoint()
    endpoint.lost_grace_s = 0.05
    first = FakeSocket()
    endpoint.attach(first)
    audio = await endpoint.connect(lambda pcm: None)
    endpoint.detach(first)  # closed without a hangup
    assert endpoint.present() and audio.is_connected() and not endpoint.has_socket()
    await endpoint.send_audio(b"\x00" * 640)  # dropped while reopening
    second = FakeSocket()
    assert endpoint.attach(second)
    await asyncio.sleep(0.1)  # past the grace time: it was cancelled
    assert second.texts() == [{"type": "connected"}] and endpoint.to_json()["state"] == "connected"
    await endpoint.send_audio(b"\x00" * 640)
    assert first.frames() == [] and len(second.frames()) == 1

    # A newer socket replaces an open one, which closes without "ended"; the old one going away is no loss.
    third = FakeSocket()
    assert endpoint.attach(third)
    await asyncio.sleep(0)
    assert second.closed and second.texts() == [{"type": "connected"}]
    endpoint.detach(second)
    await asyncio.sleep(0.1)
    assert endpoint.present() and endpoint.has_socket()
    assert states.seen == [("answered", None), ("connected", None)]


@pytest.mark.asyncio
async def test_a_socket_that_does_not_reopen_ends_the_call_lost() -> None:
    endpoint, states = _endpoint()
    endpoint.lost_grace_s = 0.05
    ws = FakeSocket()
    endpoint.attach(ws)
    audio = await endpoint.connect(lambda pcm: None)
    endpoint.detach(ws)
    await asyncio.sleep(0.1)
    assert states.seen[-1] == ("ended", "lost") and not endpoint.present() and not audio.is_connected()
    assert not endpoint.can_attach() and not endpoint.attach(FakeSocket())


@pytest.mark.asyncio
async def test_a_call_that_ends_before_its_opening_connects_raises_noanswer() -> None:
    """Hung up, lost or replaced while the opening is written: the session never joins."""
    endpoint, _ = _endpoint(direction="outgoing")
    endpoint.attach(FakeSocket())
    await endpoint.end("lost")
    with pytest.raises(NoAnswer):
        await asyncio.wait_for(endpoint.connect(lambda pcm: None), 1)


def test_a_bad_direction_is_refused() -> None:
    with pytest.raises(ValueError):
        AppCallEndpoint("call_1", 45, agent="main", conversation_id="c_1", direction="sideways")


@pytest.mark.asyncio
async def test_a_call_shows_no_tool_activity(tmp_path) -> None:
    from claude_assistant.turn_events import ToolUse

    endpoint, states = _endpoint()
    activity = endpoint.turn_activity(tmp_path)
    activity.show(ToolUse("Read", {"file_path": f"{tmp_path}/notes.md"}))
    await activity.close()
    assert states.seen == []


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class Frames:
    """A frame source of *count* 48 kHz stereo frames, then the end."""

    def __init__(self, count: int, on_read=None) -> None:
        self.left = count
        self.on_read = on_read

    def read(self) -> bytes:
        if self.on_read is not None:
            self.on_read()
        if not self.left:
            return b""
        self.left -= 1
        return struct.pack("<1920h", *([4000, 4000] * 960))


async def _connected_audio(clock: FakeClock) -> tuple[AppCallAudio, FakeSocket]:
    endpoint, _ = _endpoint()
    ws = FakeSocket()
    endpoint.attach(ws)
    audio = await endpoint.connect(lambda pcm: None)
    audio.clock, audio.sleep = clock, clock.sleep
    ws.sent.clear()
    return audio, ws


@pytest.mark.asyncio
async def test_playback_paces_and_converts() -> None:
    clock = FakeClock()
    audio, ws = await _connected_audio(clock)
    ended = asyncio.get_running_loop().create_future()
    audio.play(Frames(50), after=ended.set_result)
    assert audio.is_playing()
    assert await asyncio.wait_for(ended, 1) is None

    # Every frame went out as one 640-byte 16 kHz mono frame, in real time.
    assert [len(frame) for frame in ws.frames()] == [640] * 50
    assert sum(clock.sleeps) == pytest.approx(50 * 0.02)
    assert all(s == pytest.approx(0.02) for s in clock.sleeps)
    assert not audio.is_playing()

    # A slow send falls behind; the next frames catch up without sleeping.
    clock.sleeps.clear()
    ws.sent.clear()
    done = asyncio.get_running_loop().create_future()
    reads = iter(range(100))

    def slow() -> None:
        if next(reads) == 0:
            clock.now += 0.1  # five frames' time lost
    audio.play(Frames(10, on_read=slow), after=done.set_result)
    await asyncio.wait_for(done, 1)
    assert len(ws.frames()) == 10
    assert sum(clock.sleeps) == pytest.approx(10 * 0.02 - 0.1)


@pytest.mark.asyncio
async def test_playback_pause_resume_and_stop() -> None:
    clock = FakeClock()
    audio, ws = await _connected_audio(clock)
    stopped = asyncio.get_running_loop().create_future()
    audio.play(Frames(1000), after=stopped.set_result)
    for _ in range(5):
        await asyncio.sleep(0)
    audio.pause()
    assert not audio.is_playing()
    for _ in range(3):
        await asyncio.sleep(0)
    sent = len(ws.frames())
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(ws.frames()) == sent  # nothing while paused
    audio.resume()
    assert audio.is_playing()
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(ws.frames()) > sent
    audio.stop_playing()
    assert await asyncio.wait_for(stopped, 1) is None  # after runs when playback is stopped too
    assert not audio.is_playing()

    # stop() ends receiving as well; disconnect says why and closes.
    heard: list[bytes] = []
    audio._endpoint._on_audio = heard.append
    audio.stop()
    audio._endpoint.receive_audio(_tone_frame())
    assert heard == []
    await audio.disconnect()
    assert ws.texts()[-1]["type"] == "ended" and ws.closed


# --- Calls through the connector and the core ---


def test_a_socket_closed_without_a_hangup_can_reopen_or_ends_the_call_lost(h, monkeypatch) -> None:
    monkeypatch.setattr(app_voice, "LOST_GRACE_S", 0.5)
    call_id = h.place()
    with h.audio(call_id) as ws:
        assert ws.receive_json() == {"type": "connected"}
        session = FakeSession.made[0]
        assert session.prompt == "[The user started a voice call from the app]"
    with h.audio(call_id) as ws:  # within the grace time
        assert ws.receive_json() == {"type": "connected"}
        ws.send_bytes(_tone_frame())
        eventually(lambda: len(session.heard) == 1)
        assert h.core.voice.voice_session is session and not session.stopped
    eventually(lambda: h.core.voice.voice_session is None)
    eventually(lambda: session.handed_off)
    assert h.calls(call_id) == [("ringing", None), ("connected", None), ("ended", "lost")]


def test_a_new_call_from_the_same_device_replaces_its_call_without_a_socket(h, monkeypatch) -> None:
    """Its socket died and the phone calls again: the old call ends lost at once, and its handoff does not hold
    up the new one. Another device is still refused while a call has its socket."""
    h.store.devices.register("dev-2", kind="fcm", target="tok-2", name="Pixel", capabilities=["calls"])
    FakeSession.handoff_gate = gate = asyncio.Event()
    old = h.place("dev-1")
    with h.audio(old) as ws:
        assert ws.receive_json() == {"type": "connected"}
    eventually(lambda: not h.app.current_call().has_socket())
    assert h.post("/calls", {"topic_id": h.topic(), "device_id": "dev-2"}).status_code == 409

    new = h.place("dev-1")
    assert new != old and h.calls(old)[-1] == ("ended", "lost")
    first, second = FakeSession.made
    assert first.stopped and not first.handed_off  # still handing off
    with h.audio(new) as ws:
        assert ws.receive_json() == {"type": "connected"}
        assert h.core.voice.voice_session is second
        for device in ("dev-1", "dev-2"):  # a call with its socket is never replaced
            r = h.post("/calls", {"topic_id": h.topic(), "device_id": device})
            assert r.status_code == 409 and r.json()["details"]["call"]["id"] == new
        ws.send_text(json.dumps({"type": "hangup"}))
        assert ws.receive_json() == {"type": "ended", "reason": "hangup"}
    eventually(lambda: h.core.voice.voice_session is None)
    h.client.portal.call(gate.set)
    eventually(lambda: first.handed_off and second.handed_off)


def _ring(h: Harness, text: str = "Flight in an hour"):
    """An open reminder whose escalation rings now; returns it and the call push."""
    r = h.run(h.core.reach_engine.reach_user, "main", text, step=Step.CALL, reminder=True, top_step=None)
    eventually(lambda: h.pushed("call"))
    return r, h.pushed("call")[0]


def test_agent_call_rings_with_the_opening_prepared(h) -> None:
    r, (data, ttl) = _ring(h)
    assert ttl == 45 and data["ring_s"] == "45"
    assert data["call_id"].startswith("call_") and data["conversation_id"] == r.conversation_id
    session = FakeSession.made[0]
    # The opening is written while the phone rings, before anyone answers.
    assert session.prompt == (
        "[You are calling the user about this reminder: Flight in an hour] Open by telling them why you called."
    )
    assert h.core.voice.voice_session is session and session.audio is None
    assert h.calls() == [("ringing", None)] and h.frames[0]["reminder_id"] == r.id
    assert h.pushed("reminder") == []  # the ring is the alert, not a nag
    assert h.reach.get(r.id).step is Step.CALL

    with h.audio(data["call_id"]) as ws:  # answering
        assert ws.receive_json() == {"type": "connected"}
        # Other devices stop ringing.
        eventually(lambda: [d for d, _ in h.pushed("cancel")] == [{"type": "cancel", "call_id": data["call_id"]}])
        ws.send_text(json.dumps({"type": "hangup"}))
        ws.receive_json()
    eventually(lambda: h.core.voice.voice_session is None)
    # Answered, so it does not ring again; the reminder stays open for the user to close.
    after = h.reach.get(r.id)
    assert after.state == "open" and after.next_escalation_at is None
    assert [o.event for o in after.outcomes] == ["delivered", "seen"]


def test_unanswered_call_raises_noanswer_and_records_outcome(h) -> None:
    h.set_ring_s(1)
    r, (data, ttl) = _ring(h)
    assert ttl == 1
    eventually(lambda: h.core.voice.voice_session is None, timeout=5)
    eventually(lambda: [o.event for o in h.reach.get(r.id).outcomes] == ["delivered", "unanswered"])
    after = h.reach.get(r.id)
    assert after.state == "open" and after.step is Step.CALL and after.call_attempts == 1
    assert after.next_escalation_at is not None  # retried once, after nag_repeat_s
    assert h.calls() == [("ringing", None), ("ended", "unanswered")]
    eventually(lambda: [d for d, _ in h.pushed("cancel")] == [{"type": "cancel", "call_id": data["call_id"]}])
    with pytest.raises(Exception):
        with h.audio(data["call_id"]):
            pass


def test_calls_carry_their_direction(h) -> None:
    """``incoming`` when Claub calls the phone (a reminder, or an agent), ``outgoing`` for POST /calls."""
    def directions(call_id: str) -> list[tuple[str, str]]:
        return [(c["state"], c["direction"]) for c in h.frames if c["id"] == call_id]

    call_id = h.place()
    with h.audio(call_id) as ws:
        ws.receive_json()
        ws.send_text(json.dumps({"type": "hangup"}))
        ws.receive_json()
    eventually(lambda: h.core.voice.voice_session is None)
    eventually(lambda: directions(call_id)[-1:] == [("ended", "outgoing")])
    assert directions(call_id) == [("ringing", "outgoing"), ("connected", "outgoing"), ("ended", "outgoing")]

    # An agent-initiated call, prepared without POST /calls, in the agent's current conversation.
    async def agent_call():
        call = await h.app.prepare_voice_call("main", "[You are calling the user]")
        await call.abandon()
        return call.endpoint.call_id, call.conversation_id

    agent_call_id, conversation = h.run(agent_call)
    assert directions(agent_call_id) == [("ringing", "incoming"), ("ended", "incoming")]
    assert h.core.owner(conversation) is h.app


def test_a_call_that_connected_leaves_a_call_notice(h) -> None:
    call_id = h.place()
    conversation = h.frames[0]["conversation_id"]
    with h.audio(call_id) as ws:
        ws.receive_json()
        ws.send_text(json.dumps({"type": "hangup"}))
        ws.receive_json()
    eventually(lambda: h.core.voice.voice_session is None)
    last = h.store.messages.last_shown(conversation)
    assert (last.role, last.notice, last.shown) == ("notice", "call", "Call, 1 min")
    assert h.store.conversations.get(conversation).origin == "voice"


def _hang_up_after(h, call_id: str, said: list[tuple[str, str]]) -> None:
    """Answer *call_id*, say *said* ((role, text) pairs) in its conversation, hang up and wait for the end."""
    conversation = next(c["conversation_id"] for c in h.frames if c["id"] == call_id)
    with h.audio(call_id) as ws:
        ws.receive_json()
        for role, text in said:
            h.store.messages.record(conversation, role, "voice", said=text)
        ws.send_text(json.dumps({"type": "hangup"}))
        ws.receive_json()
    eventually(lambda: h.core.voice.voice_session is None)


def test_a_new_calls_conversation_is_named_from_the_whole_call_once_it_ends(h, monkeypatch) -> None:
    """"Call" only while the call runs; at its end a title from everything said, so a false start that
    opened it does not name it."""
    sources: list[str] = []

    async def title(source, model, providers):
        sources.append(source)
        return "Coding Model Fallbacks"

    monkeypatch.setattr("claude_assistant.app_connector.generate_title", title)
    call_id = h.place()
    conversation = h.frames[0]["conversation_id"]
    assert h.store.conversations.get(conversation).title == "Call"
    _hang_up_after(h, call_id, [("user", "Hello? Can you hear me?"), ("agent", "Yes, I'm here."),
                                ("user", "Compare pay-as-you-go model providers like OpenRouter.")])
    eventually(lambda: h.store.conversations.get(conversation).title == "Coding Model Fallbacks")
    assert not h.store.conversations.get(conversation).title_provisional
    assert sources == ["User: Hello? Can you hear me?\n\nAgent: Yes, I'm here.\n\n"
                       "User: Compare pay-as-you-go model providers like OpenRouter."]


def test_a_call_with_nothing_said_stays_call(h, monkeypatch) -> None:
    asked = []

    async def title(source, model, providers):
        asked.append(source)
        return "Anything"

    monkeypatch.setattr("claude_assistant.app_connector.generate_title", title)
    call_id = h.place()
    conversation = h.frames[0]["conversation_id"]
    _hang_up_after(h, call_id, [])
    time.sleep(0.2)
    assert h.store.conversations.get(conversation).title == "Call" and asked == []


def test_a_call_in_a_named_conversation_keeps_its_name(h) -> None:
    conversation = h.store.conversations.create(h.topic(), "chat", link=("app", None), title="Lisbon trip").id
    r = h.post("/calls", {"conversation_id": conversation})
    assert r.status_code == 201, r.text
    call_id = r.json()["call"]["id"]
    _hang_up_after(h, call_id, [("user", "Book the flights for Lisbon.")])
    time.sleep(0.2)
    assert h.store.conversations.get(conversation).title == "Lisbon trip"


def test_decline_during_the_opening_frees_the_slot_at_once(h) -> None:
    """A decline snoozes at once and stops the opening, so the next call can ring without waiting it out."""
    FakeSession.opening_s = 20.0
    r, (data, _) = _ring(h)
    session = FakeSession.made[0]
    started = time.monotonic()
    assert h.post(f"/calls/{data['call_id']}/decline").status_code == 204
    eventually(lambda: h.core.voice.voice_session is None and not h.core.voice.voice_busy, timeout=2)
    eventually(lambda: h.reach.get(r.id).state == "snoozed", timeout=2)
    assert time.monotonic() - started < 2
    assert session.cancelled and session.audio is None
    assert [o.event for o in h.reach.get(r.id).outcomes] == ["delivered", "declined"]
    assert h.calls() == [("ringing", None), ("ended", "declined")]

    # The next reminder's call rings straight away.
    FakeSession.opening_s = 0.0
    other = h.run(h.core.reach_engine.reach_user, "main", "Bins out", step=Step.CALL, reminder=True, top_step=None)
    eventually(lambda: len(h.pushed("call")) == 2)
    next_call = h.pushed("call")[1][0]["call_id"]
    assert next_call != data["call_id"]
    assert FakeSession.made[1].prompt.startswith("[You are calling the user about this reminder: Bins out]")
    assert [o.event for o in h.reach.get(other.id).outcomes] == ["delivered"]
    assert h.post(f"/calls/{next_call}/decline").status_code == 204
    eventually(lambda: h.core.voice.voice_session is None)


def test_second_call_is_refused_either_way(h) -> None:
    # An app call while a Discord voice session runs: 409, and the Discord call carries on.
    discord_session = SimpleNamespace(agent_name="main", endpoint=object(), stop=AsyncMock())
    h.core.voice._voice_session = discord_session
    resp = h.post("/calls", {"topic_id": h.topic()})
    assert resp.status_code == 409 and resp.json()["error"] == "call_in_progress"
    assert h.core.voice.voice_session is discord_session
    discord_session.stop.assert_not_awaited()
    assert FakeSession.made == [] and h.calls() == []
    # A reminder that would ring is shown as a nag instead.
    h.run(h.core.reach_engine.reach_user, "main", "Flight", step=Step.CALL, reminder=True, top_step=None)
    eventually(lambda: h.pushed("reminder"))
    assert h.pushed("call") == [] and h.pushed("reminder")[0][0]["step"] == "nag"
    assert h.core.voice.voice_session is discord_session
    h.core.voice._voice_session = None

    # A Discord join during an app call: "in use", and the app call carries on.
    call_id = h.place()
    with h.audio(call_id) as ws:
        assert ws.receive_json() == {"type": "connected"}
        session = FakeSession.made[0]
        assert h.run(h.core.voice.join_voice, "main", "Say hi") == "Voice channel is already in use by main."
        h.discord.prepare_voice_call.assert_not_awaited()
        assert h.core.voice.voice_session is session and not session.stopped
        ws.send_bytes(_tone_frame())
        eventually(lambda: len(session.heard) == 1)
        # And a second app call is refused too.
        assert h.post("/calls", {"topic_id": h.topic()}).status_code == 409
        ws.send_text(json.dumps({"type": "hangup"}))
        ws.receive_json()
    eventually(lambda: h.core.voice.voice_session is None)


def test_app_voice_has_no_discord_dependency() -> None:
    source = Path(app_voice.__file__).read_text()
    assert "import discord" not in source and "voice_recv" not in source


@pytest.mark.asyncio
async def test_the_conformance_servers_scripted_call_ends_through_finish_voice(tmp_path) -> None:
    """``VoiceCalls.finish_voice`` hangs up; the conformance server's scripted session (``ConformanceServer.close``,
    ``end_stale_call``) ends the call like the real one."""
    from claude_assistant.config import AssistantConfig
    from claude_assistant.scripted import ScriptedVoiceSession
    from tests.test_claub_core import _core

    endpoint, states = _endpoint()
    ws = FakeSocket()
    endpoint.attach(ws)
    session = ScriptedVoiceSession(agent_name="main", endpoint=endpoint)
    await session.start("hi")
    core = _core(AssistantConfig(), tmp_path)
    core.voice._voice_session = session
    await core.voice.finish_voice(session)
    assert states.seen[-1] == ("ended", "hangup") and core.voice.voice_session is None
