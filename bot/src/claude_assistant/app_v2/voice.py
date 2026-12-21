"""Protocol v2's voice and speech routes: ``/calls/*``, ``WS /ask``, ``WS /dictate`` and ``GET /messages/{id}/speech``."""
from __future__ import annotations

import contextlib
import json
import logging
import os
from typing import TYPE_CHECKING

import aiohttp
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.websockets import WebSocket

from claude_assistant.app_v2.request import Refusal, read_body, want
from claude_assistant.app_wire import parse_message_id
from claude_assistant.store.devices import CALLS
from claude_assistant.store.topics import BadSetting, check_setting

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)

# ``GET /messages/{id}/speech``: raw 16-bit little-endian PCM, as the phone's call and ask sockets carry it.
SPEECH_MIME = "audio/L16; rate=16000; channels=1"


class VoiceRoutes:
    """Calls, quick questions (``/ask``), dictation (``/dictate``) and message TTS (``/messages/{id}/speech``)."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.core = v2.core
        self.store = v2.store
        # Named dictations (2.11): they outlive a dropped /dictate socket for a while.
        from claude_assistant.dictation import Dictations  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        self._dictations = Dictations()

    # --- Calls (spec section 9) ---

    def call_json(self) -> dict | None:
        call = self.connector.current_call()
        return call.to_json() if call is not None else None

    async def start_call(self, request: Request) -> Response:
        """``POST /calls``: the user calls, in a conversation or in a new ``voice`` conversation of a topic.

        ``voice_model`` (2.36) becomes the conversation's voice model before the call starts, ``voice_effort``
        (2.38) its voice effort.

        201 with the call once it exists (the client then opens its audio
        socket); ``409 call_in_progress`` while the one call slot is taken
        (with the running app call in ``details.call``), except by this
        device's own call while it has no audio socket (reopening, or never
        opened): that call ends ``lost`` and this one starts. ``409 topic_closed`` /
        ``409 closed`` for a closed topic or conversation, ``503 unavailable``
        when the call cannot start, ``403 no_calls`` for a device registered
        without the ``calls`` capability.
        """
        body = await read_body(request)
        device_id = want(body, "device_id", str, optional=True)
        voice_model = want(body, "voice_model", str, optional=True)
        if voice_model is not None:
            try:
                check_setting("model", voice_model)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        voice_effort = want(body, "voice_effort", str, optional=True)
        if voice_effort is not None:
            try:
                check_setting("effort", voice_effort)
            except BadSetting as exc:
                raise Refusal(400, "bad_request", str(exc)) from None
        device = self.store.devices.get(device_id) if device_id else None
        if device is not None and not device.can(CALLS):
            raise Refusal(403, "no_calls", "This device cannot carry calls.")
        made = None
        if "conversation_id" in body:
            conversation = self.v2.conversation_or_404(body["conversation_id"])
            topic = self.v2.topic_or_404(conversation.topic_id)
        elif "topic_id" in body:
            conversation, topic = None, self.v2.topic_or_404(body["topic_id"])
            if topic.parent_id is None:
                raise Refusal(400, "bad_request", "The root takes no calls; name a topic.")
        else:
            raise Refusal(400, "bad_request", "A call needs a conversation_id or a topic_id.")
        if topic.state != "open":
            raise Refusal(409, "topic_closed", "This topic is closed; reopen it first.")
        agent = self.v2.workspace_of(topic.id)
        if device_id:
            await self.connector.end_stale_call(device_id)
        self._refuse_busy()
        if not (os.environ.get("CLAUB_VOICE_SERVER_URL") or "").strip():
            raise Refusal(503, "unavailable", "Voice is not set up on this server.")
        if conversation is not None:
            self.v2.take_message(conversation)
        if conversation is None:
            # "Call" until the call ends; then it is named from all that was said (``AppConnector.title_call``).
            made = self.connector._new_conversation(agent, "voice", "Call", topic_id=topic.id, title="Call",
                                                    title_later=True)
        if voice_model is not None:
            # Kept as the conversation's voice model, as PATCH would: the call starts on it, and so do later ones.
            self.core.runtime.models.set_conversation_voice_model(made or conversation.id, voice_model)
        if voice_effort is not None:
            self.core.runtime.models.set_conversation_voice_effort(made or conversation.id, voice_effort)
        placed = await self.connector.place_call(agent, made or conversation.id, device_id)
        if isinstance(placed, str):
            if made is not None:
                self.store.conversations.delete_empty(made)
            self._refuse_busy()
            raise Refusal(503, "unavailable", placed)
        log.info("Call %s started by %s in %s", placed.call_id, request.state.actor.name, placed.conversation_id)
        return JSONResponse({"call": placed.to_json()}, status_code=201)

    def _refuse_busy(self) -> None:
        if self.core.voice.voice_busy:
            call = self.call_json()
            raise Refusal(409, "call_in_progress", "A call is already running.",
                          {"call": call} if call is not None else None)

    async def current_call(self, request: Request) -> Response:
        """``GET /calls/current``: the call ringing or up, for a client that starts meanwhile."""
        return JSONResponse({"call": self.call_json()})

    async def decline_call(self, request: Request) -> Response:
        """``POST /calls/{id}/decline``: 204; a call already answered on another device is left alone."""
        call = self.connector._calls.get(request.path_params["id"])
        if call is None:
            raise Refusal(404, "not_found", "There is no such call, or it is over.")
        if call.decline():
            log.info("Call %s declined by %s", call.call_id, request.state.actor.name)
        return Response(status_code=204)

    async def call_audio_socket(self, websocket: WebSocket) -> None:
        """``WS /calls/{id}/audio``: opening it answers the call; 20 ms frames of 16 kHz mono PCM both ways,
        ``hangup`` up, ``connected`` and ``ended`` down. Reopening it replaces the socket of an answered call
        (``AppConnector.serve_call_audio``). ``404`` unknown or over."""
        if await self.v2.authorized_socket(websocket):
            await self.connector.serve_call_audio(websocket, websocket.path_params["id"])

    # --- The quick question (spec section 10) ---

    async def ask_socket(self, websocket: WebSocket) -> None:
        """``WS /ask?topic=`` or ``?conversation=`` or neither (the question is routed): see ``QuickQuestion``."""
        from claude_assistant.app_connector import QuickQuestion  # noqa: PLC0415 (it imports this package)

        if not await self.v2.authorized_socket(websocket):
            return
        params = websocket.query_params
        try:
            conversation = topic = None
            if "conversation" in params:
                conversation = self.v2.conversation_or_404(params["conversation"])
                self.v2.take_message(conversation)
                topic = self.v2.topic_or_404(conversation.topic_id)
            elif "topic" in params:
                topic = self.v2.topic_or_404(params["topic"])
                if topic.parent_id is None:
                    raise Refusal(400, "bad_request", "The root takes no questions; leave topic out to route it.")
            if topic is not None and topic.state != "open":
                raise Refusal(409, "topic_closed", "This topic is closed; reopen it first.")
            agent = self.v2.workspace_of(topic.id) if topic is not None else None
        except Refusal as r:
            await websocket.send_denial_response(r.response())
            return
        await websocket.accept()
        question = QuickQuestion(
            self.connector, websocket, self.v2, agent=agent, topic_id=topic.id if topic is not None else None,
            conversation_id=conversation.id if conversation is not None else None)
        try:
            await question.run()
        except Exception:
            log.exception("Quick question failed")
        finally:
            question.abandon()

    async def dictate_socket(self, websocket: WebSocket) -> None:
        """``WS /dictate[?dictation=<id>]``: speech in, its transcript out, nothing stored; see ``dictation``."""
        from claude_assistant import dictation  # noqa: PLC0415 (the speech stack, as for QuickQuestion)

        actor = await self.v2.authorized_socket(websocket)
        if actor is None:
            return
        dictation_id = websocket.query_params.get("dictation")
        if not dictation.valid_id(dictation_id):
            await websocket.send_denial_response(
                Refusal(400, "invalid", "dictation: 1 to 64 letters, digits, '-' or '_'.").response())
            return
        await websocket.accept()
        if not dictation.available():
            log.error("Dictation refused: neither %s nor %s is set", dictation.SERVER_ENV, dictation.STT_ENV)
            with contextlib.suppress(Exception):
                await websocket.send_text(json.dumps({"type": "ended", "reason": "error"}))
                await websocket.close()
            return
        try:
            await self._dictations.serve(websocket, f"{actor.kind}:{actor.name}", dictation_id,
                                         dictation.server_url(), dictation.stt_url(), self._dictation_words)
        except Exception:
            log.exception("Dictation failed")

    def _dictation_words(self) -> str:
        """Whisper's words to expect: claub.yaml's ``dictation_words``, then the open topics' titles."""
        from claude_assistant.dictation import vocabulary  # noqa: PLC0415

        titles = [t.title for t in self.store.topics.all() if t.state == "open"]
        return vocabulary([*self.core.config.dictation_words, *titles])

    async def speech(self, request: Request) -> Response:
        """``GET /messages/{id}/speech`` (2.31): an agent's stored reply (its summary when it has one) spoken in its
        topic's voice, streamed as 16 kHz mono s16le while it is synthesized; ``204`` when it says nothing aloud
        (``[SILENCE]``). The watch plays a quick command's reply with it."""
        from claude_assistant import speech  # noqa: PLC0415 (the speech stack, as for QuickQuestion)
        from claude_assistant.voice import TTS_PATH, SpeechText  # noqa: PLC0415
        from claude_assistant.voice_calls import VoiceUnavailable  # noqa: PLC0415

        raw = request.path_params["id"]
        message_id = parse_message_id(raw)
        message = self.store.messages.get(message_id) if message_id is not None else None
        if message is None or self.store.conversations.shown(message.conversation_id) is None:
            raise Refusal(404, "not_found", f"There is no message {raw}.")
        if message.role != "agent":
            raise Refusal(400, "bad_request", "Only an agent's reply is spoken.")
        conversation = self.store.conversations.shown(message.conversation_id)
        try:
            url, voice = self.core.voice.speech_server(self.v2.workspace_of(conversation.topic_id), conversation.id)
        except VoiceUnavailable as exc:
            raise Refusal(503, "voice_unavailable", str(exc)) from None
        text = message.summary or message.shown or message.said or ""
        probe = SpeechText()
        if not (probe.feed(text) + probe.finish()).strip():
            return Response(status_code=204)
        http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=3))
        tts = speech.TtsStream(http, url.rstrip("/") + TTS_PATH, voice)
        tts.feed(text)
        tts.finish()

        async def frames():
            converter = speech.FrameConverter()
            try:
                async for frame in tts:
                    yield converter.to_phone(frame)
            finally:
                result = await tts.close()
                if isinstance(result, Exception):
                    log.warning("Speech synthesis failed for message %s: %s", raw, result)
                await http.close()

        return StreamingResponse(frames(), media_type=SPEECH_MIME)
