"""A scripted agent process and a recording push sender, for the conformance server and the v2 tests.

``ScriptedProcess`` stands in for the Claude CLI behind ``AgentRuntime``
(through its ``process_factory`` seam), so the real connector, core,
runtime and store run unchanged: a turn shows the activity its script
gives (as tool-call events), runs for ``run_s`` seconds (an interrupt ends it at
once with nothing said), and replies ``echo: <the turn's messages>`` (a
steered message joins them; it waits, ``steers_waiting``, until the reply, and
an interrupt keeps it: as the CLI does, the turn then answers just the steered
messages, ``echo: <them>``), the script's text, nothing (``silent``), or
fails (``fail``: the process raises, and so does the one the runtime
restarts for its retry, so the turn ends as ``Agent stalled: <text>``).

``Scripts`` holds the next turns per conversation (``None``: any
conversation without its own), as ``POST /_test/script`` sets them.
``RecordingPush`` is a ``PushSender`` that sends nothing and keeps what it
was given.
"""
from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_assistant.turn_events import OnEvent, TextDelta, ToolDone, ToolUse, TurnResult

# How long an unscripted turn runs.
TURN_S = 0.3


@dataclass
class Scripts:
    """The scripted next turns, by conversation id (None: the default for the rest)."""

    turns: dict[str | None, list[dict]] = field(default_factory=dict)
    # Failures the restarted process must repeat (the runtime retries a failed turn once).
    retry_fail: dict[str, str] = field(default_factory=dict)

    def set(self, conversation_id: str | None, turns: list[dict]) -> None:
        self.turns[conversation_id] = list(turns)

    def next(self, conversation_id: str) -> dict:
        for key in (conversation_id, None):
            if self.turns.get(key):
                return self.turns[key].pop(0)
        return {"outcome": "reply"}

    def clear(self) -> None:
        self.turns.clear()
        self.retry_fail.clear()


class ScriptedProcess:
    """An ``AgentProcess`` for one conversation that follows ``Scripts`` (see the module docstring)."""

    def __init__(self, agent: str, conversation_id: str, scripts: Scripts, *, model: str | None = None) -> None:
        self.agent_name = agent
        self.conversation_id = conversation_id
        self.scripts = scripts
        self.model = model
        # Runs no CLI, so nowhere; the runtime records it as the session's directory.
        self.cwd = Path(tempfile.gettempdir())
        self.is_alive = False
        self.session_id: str | None = None
        self.context_pct: float | None = None
        self.turn_model: str | None = None
        self.reap_threshold = 3600.0
        self.background: list = []  # the CLI's background tasks: a script runs none
        self.on_background = None
        self.on_steers = None
        self.on_title = None
        self._inputs: list[str] | None = None
        self._steered: list[str] = []
        self._on_taken: list[Callable[[bool], None]] = []
        self._interrupted: asyncio.Event | None = None

    @property
    def busy(self) -> bool:
        return self._inputs is not None

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        self.is_alive = True
        self.session_id = session_id or f"scripted-{self.conversation_id}-{time.monotonic_ns()}"

    async def stop(self, run_hooks: bool = True) -> None:
        self.is_alive = False
        if self._interrupted is not None:
            self._interrupted.set()

    async def prepare(self) -> None:
        pass

    async def wait_until_idle(self) -> None:
        while self.busy:
            await asyncio.sleep(0.01)

    def discard_private_files(self) -> None:
        pass

    async def set_effort(self, effort: str) -> bool:
        """False: a new effort restarts it at the next turn."""
        return False

    async def interrupt(self) -> bool:
        if self._interrupted is None:
            return False
        self._interrupted.set()
        return True

    @property
    def steers_waiting(self) -> int:
        return len(self._steered)

    def _set_steered(self, steered: list[str]) -> None:
        self._steered = steered
        if not steered and self.busy:
            taken, self._on_taken = self._on_taken, []
            for on_taken in taken:
                on_taken(False)
        if self.on_steers is not None:
            self.on_steers()

    async def steer(self, content: str, on_taken: Callable[[bool], None] | None = None) -> bool:
        if self._inputs is None:
            return False
        self._inputs.append(content)
        if on_taken is not None:
            self._on_taken.append(on_taken)
        self._set_steered([*self._steered, content])
        return True

    async def task_view(self, task_id: str) -> dict | None:
        return None

    async def send_message(self, content: str, *, raw: bool = False, steerable: bool = False,
                           on_event: OnEvent | None = None) -> TurnResult:
        if raw:
            return TurnResult("")
        if self.conversation_id in self.scripts.retry_fail:
            raise RuntimeError(self.scripts.retry_fail.pop(self.conversation_id))
        script = self.scripts.next(self.conversation_id)
        self._inputs = [_said(content)]
        self._interrupted = asyncio.Event()
        try:
            for n, item in enumerate(script.get("activity") or ()):
                if on_event is not None:
                    # Each call ends as the next is made; a ``queued`` one was made with the one before it, and waits.
                    if n and not item.get("queued"):
                        on_event(ToolDone(f"call_{n - 1}"))
                    on_event(ToolUse(item.get("tool", "Read"), {"file_path": item.get("detail", "")}, id=f"call_{n}"))
            try:
                await asyncio.wait_for(self._interrupted.wait(), float(script.get("run_s", TURN_S)))
                if not self._steered or not self.is_alive:
                    return TurnResult("")  # interrupted (or stopped): the CLI ends the turn with nothing more said
                # The CLI keeps the steered messages through an interrupt and answers them next.
                steered = self._steered
                self._set_steered([])
                return TurnResult("echo: " + "\n".join(steered))
            except TimeoutError:
                pass
            outcome = script.get("outcome", "reply")
            if outcome == "fail":
                text = script.get("text") or "the script said fail"
                self.scripts.retry_fail[self.conversation_id] = text
                raise RuntimeError(text)
            if outcome == "silent":
                return TurnResult("")
            if self._steered:  # the reply takes them in
                self._set_steered([])
            reply = script.get("text") or "echo: " + "\n".join(self._inputs)
            if on_event is not None:
                for i in range(0, len(reply), max(1, len(reply) // 3)):
                    on_event(TextDelta(reply[i:i + max(1, len(reply) // 3)]))
            return TurnResult(reply)
        finally:
            self._inputs = None
            self._interrupted = None
            self._on_taken = []
            if self._steered:
                self._set_steered([])


def _said(content: str) -> str:
    """The message as the user wrote it: the prompt before Claub's own additions (an attachment footer, the
    spoken-answer request), which start after a blank line, and without the embedding apps' context before it."""
    from claude_assistant.embeds import without_context  # noqa: PLC0415 (scripted imports little at load)

    return without_context(content).split("\n\n", 1)[0]


class RecordingPush:
    """A ``PushSender`` that sends nothing and records every send (``GET /_test/pushes`` reads them)."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str:
        self.sent.append({"token": token, "data": dict(data), "ttl_s": ttl_s, "at": time.time()})
        return "ok"


class RecordingWebPush(RecordingPush):
    """The Web Push sender of the conformance server: a key of the right shape, and nothing sent."""

    public_key = "B" + "Fake" * 21 + "FA"


class ScriptedRouter:
    """A ``MessageRouter`` that answers the scripted decisions in order (``POST /_test/route``), then the
    first candidate topic with a new conversation. ``fail`` raises, as a router that failed."""

    def __init__(self) -> None:
        self.decisions: list[dict] = []
        self.asked: list[str] = []

    async def decide(self, text, topics, conversations):
        from claude_assistant.message_router import Decision  # noqa: PLC0415

        self.asked.append(text)
        if self.decisions:
            d = self.decisions.pop(0)
            if d.get("fail"):
                raise RuntimeError("the scripted router failed")
            return Decision(d.get("topic_id"), d.get("conversation_id"), d.get("reason") or "scripted")
        return Decision(topics[0].id if topics else None, None, "the first topic, a new conversation")


class ScriptedVoiceSession:
    """Stands in for ``VoiceSession`` in the conformance server: no speech model, no agent process.

    Its opening is ready ``connect_delay_s`` after the call was made; it
    then joins through the call's endpoint (waiting for the audio socket,
    as the real session does) and plays nothing.
    """

    connect_delay_s = 0.0

    def __init__(self, **kwargs: Any) -> None:
        self.agent_name = kwargs["agent_name"]
        self.endpoint = kwargs["endpoint"]
        self.conversation_id = kwargs.get("conversation_id")
        self.audio: Any = None

    async def start(self, initial_prompt: str) -> None:
        await asyncio.sleep(self.connect_delay_s)
        self.audio = await self.endpoint.connect(lambda pcm: None)

    async def hang_up(self) -> None:
        if self.audio is not None:
            self.audio.stop()
            await self.audio.disconnect()

    async def hand_off(self) -> None:
        pass


class ScriptedVoiceServer:
    """flash-voice-server's STT and TTS streams for the conformance server, on a loopback port.

    STT answers the first audio with a ``partial`` (the transcript's first
    word) and ``stop`` with the ``transcript`` (an ``error`` when
    ``recognition`` is ``error``). TTS renders 0.1 s of 24 kHz mono per text.
    It also stands in for claub-stt (dictation, ``stt_url``): ``POST
    /v1/transcribe`` answers the ``transcript`` (500 when ``recognition`` is
    ``error``).
    """

    def __init__(self) -> None:
        self.transcript = "hello there"
        self.recognition = "ok"
        self.url = ""
        self.stt_url = ""
        self._runner: Any = None

    async def start(self) -> None:
        from aiohttp import web  # noqa: PLC0415 (only the conformance server serves this)

        app = web.Application()
        app.router.add_get("/v1/stt/stream", self._stt)
        app.router.add_get("/v1/tts/stream", self._tts)
        app.router.add_post("/v1/transcribe", self._transcribe)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}"
        self.stt_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _transcribe(self, request: Any) -> Any:
        from aiohttp import web  # noqa: PLC0415

        await request.read()
        if self.recognition == "error":
            return web.json_response({"error": "recognition_failed"}, status=500)
        return web.json_response({"text": self.transcript})

    async def _stt(self, request: Any) -> Any:
        import json  # noqa: PLC0415

        import aiohttp  # noqa: PLC0415
        from aiohttp import web  # noqa: PLC0415

        ws = web.WebSocketResponse()
        await ws.prepare(request)
        heard = False
        async for message in ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                if not heard:
                    heard = True
                    await ws.send_str(json.dumps({"type": "partial", "text": self.transcript.split(" ")[0]}))
            elif json.loads(message.data).get("type") == "stop":
                if self.recognition == "error":
                    await ws.send_str(json.dumps({"type": "error", "message": "scripted recognition error"}))
                else:
                    await ws.send_str(json.dumps({"type": "final", "text": self.transcript}))
                await ws.close()
        return ws

    async def _tts(self, request: Any) -> Any:
        import json  # noqa: PLC0415

        from aiohttp import web  # noqa: PLC0415

        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = json.loads(message.data)
            if data["type"] == "text":
                await ws.send_str(json.dumps({"type": "sentence", "text": data["text"].strip(), "rate": 24000,
                                              "width": 2, "channels": 1}))
                await ws.send_bytes(b"\x10\x00" * 2400)
            elif data["type"] == "end":
                await ws.send_str(json.dumps({"type": "done"}))
                await ws.close()
        return ws
