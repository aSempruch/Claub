"""Voice calls: the one call slot that Discord voice-channel calls and app calls share.

``VoiceCalls`` starts a call through a connector (``join_voice``), hands the
voice copy's requests to its text self (``voice_request``, ``text_self_status``)
and, once the call ends, frees the slot and delivers the copy's debrief to the
text agent (``finish_voice``, ``deliver_voice_handoff``). The core owns one, as
``ClaubCore.voice``.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from claude_assistant.config import resolve_voice_name
from claude_assistant.connector import Connector, Request, VoiceCall
from claude_assistant.voice import CallNotAnswered, Declined, VoiceSession

if TYPE_CHECKING:
    from claude_assistant.claub_core import ClaubCore

log = logging.getLogger(__name__)

# Posted in the text channel when the agent itself gives no debrief reply, so
# every call ends with visible confirmation there.
VOICE_DEBRIEF_EMPTY = "Voice call ended. The debrief reached me, but my reply came back empty."
VOICE_DEBRIEF_FAILED = (
    "Voice call ended, but the debrief could not be delivered to this channel's agent. "
    "Check the Claub logs."
)
# join_voice's answer once the call is up.
VOICE_JOINED = (
    "Joined voice channel as {agent}. The voice copy has its own conversation and will report back when you leave."
)

# Shown in the text channel above a request the voice copy sent its text self.
VOICE_REQUEST_HEADER = "\N{MICROPHONE} **Request from the voice call:**\n"
# check_text_self: the running turn's latest steps it lists, and the characters of messages it returns at most.
TEXT_SELF_STEPS = 12
TEXT_SELF_STATUS_CHARS = 12_000


def _status_line(m, agent: str) -> str:
    """One shown message for ``check_text_self``: its time, who wrote it, and its text."""
    when = datetime.fromtimestamp(m.at).strftime("%H:%M")
    who = "User" if m.role == "user" else f"Text-channel you ({agent})" if m.role == "agent" else "Claub notice"
    text = (m.shown or "").strip()
    if m.summary:
        text = f"{m.summary}\n\n{text}"
    return f"[{when}] {who}: {text}"
MAX_VOICE_REQUEST_CHARS = 12000


class VoiceUnavailable(RuntimeError):
    """Calls and quick questions cannot run: the deployment names no voice server."""


class VoiceCalls:
    """The core's voice calls: the one call slot, the voice copy's requests to its text self, and the handoff."""

    def __init__(self, core: ClaubCore) -> None:
        # The connectors a call goes through, and the runtime its voice copy runs on.
        self._core = core
        self._voice_session: VoiceSession | None = None
        # Calls that ended and are handing off (their voice copy writes the summary); the slot is free.
        self._voice_handoffs: dict[asyncio.Task, VoiceSession] = {}
        self._voice_lock = asyncio.Lock()
        self._voice_requests: set[asyncio.Task] = set()
        # Calls being ended outside a turn (nobody was in the channel at the join).
        self._voice_ends: set[asyncio.Task] = set()

    @property
    def voice_session(self) -> VoiceSession | None:
        return self._voice_session

    @staticmethod
    def _log_voice_request_failure(agent_name: str, task: asyncio.Task) -> None:
        """Retrieve a voice request's error, e.g. the call thread was deleted
        mid-call, so it is logged instead of lost as an unretrieved exception."""
        if not task.cancelled() and task.exception() is not None:
            log.error("Voice request for %s failed", agent_name, exc_info=task.exception())

    @property
    def voice_busy(self) -> bool:
        """The one call slot is taken: a call (Discord or app) runs, is being set up, or is ending.

        The app's callers check this right before ``join_voice``, with no
        await between, so they are refused at once instead of waiting for
        the slot as ``join_voice_channel`` does.
        """
        return self._voice_session is not None or self._voice_lock.locked()

    def speech_server(self, agent_name: str, conversation_id: str | None = None) -> tuple[str, str | None]:
        """flash-voice-server's stream listener and the voice to speak with, for calls and quick questions:
        that of *conversation_id*'s topic, else of *agent_name*'s top-level topic."""
        url = (os.environ.get("CLAUB_VOICE_SERVER_URL") or "").strip()
        if not url:
            # No default address: the deployment names the voice server. Only
            # voice needs it, so an instance without calls starts without it.
            raise VoiceUnavailable(
                "CLAUB_VOICE_SERVER_URL is not set: the deployment names no voice server"
            )
        return url, resolve_voice_name(
            self._core.config, self._core.runtime.settings_for(agent_name, conversation_id),
            os.environ.get("CLAUB_VOICE_NAME") or None)

    def voice_in_use(self) -> str:
        session = self._voice_session
        if session is None:
            return "Voice channel is already in use."
        return f"Voice channel is already in use by {session.agent_name}."

    async def start_voice(self, agent_name: str, initial_prompt: str, conversation: str) -> str:
        """An agent's ``join_voice_channel`` from *conversation*.

        With a connector that has a voice channel (Discord) it joins that
        channel. Without one it rings the user (an app call) in
        *conversation*, through the connector that ``rings_user``.
        """
        if self._core.voice_channel_connector() is not None:
            return await self.join_voice(agent_name, initial_prompt)
        ringer = self._core.ringing_connector()
        if ringer is None:
            return "This instance has no voice channel and no phone to call."

        async def ring(call: VoiceCall) -> None:
            if call.ring is not None:
                await call.ring()

        if self.voice_busy:
            return self.voice_in_use()
        try:
            return await self.join_voice(
                agent_name, initial_prompt, via=ringer, on_prepared=ring, conversation_id=conversation)
        except CallNotAnswered as exc:
            return "The user declined the call." if isinstance(exc, Declined) else "The user did not answer the call."

    async def join_voice(
        self, agent_name: str, initial_prompt: str, *, via: Connector | None = None,
        on_prepared: Callable[[VoiceCall], Awaitable[None]] | None = None,
        on_joined: Callable[[], None] | None = None, conversation_id: str | None = None,
        outgoing: bool = False, reminder_id: str | None = None,
    ) -> str:
        """Start a voice call with *agent_name* through *via* (default the connector with a voice channel).

        *conversation_id* is the conversation the call is in (its topic gives
        the voice, the model and the tools), *outgoing* says the user started
        it and *reminder_id* names the reminder it rings for; the connector
        makes its call from them (``Connector.prepare_voice_call``).

        The one entry point for every call, so ``_voice_session`` is the one
        call slot for Discord and app calls alike. ``on_prepared(call)`` is
        awaited once the call exists and holds the slot, before the opening
        is written: an app call rings the phone there, or answers
        ``POST /calls``. ``on_joined()`` runs once the call is up. A call
        that rings and is not answered raises ``NoAnswer`` or ``Declined``
        once the slot is free again. Cancelling the join (a declined app
        call whose opening is still being written) stops the opening and
        frees the slot too.
        """
        if not initial_prompt.strip() or len(initial_prompt) > 4000:
            return "Provide an initial prompt of 1 to 4000 characters."
        try:
            self.speech_server(agent_name)
        except VoiceUnavailable as exc:
            log.error("Voice call for %s refused: %s", agent_name, exc)
            return f"Voice is unavailable: {exc}."
        async with self._voice_lock:
            if self._voice_session is not None:
                return self.voice_in_use()
            # The opening turn runs before the bot joins, and its
            # message_text_self requests need the call's conversation.
            via = via or self._core.voice_channel_connector()
            if via is None:
                return "This instance has no Discord voice channel."
            prepared = await via.prepare_voice_call(
                agent_name, initial_prompt, conversation_id=conversation_id, outgoing=outgoing,
                reminder_id=reminder_id)
            if isinstance(prepared, str):
                return prepared
            endpoint = prepared.endpoint
            # Everything after prepare is guarded: a call that fails here is still
            # abandoned (ended, forgotten, its rings withdrawn), never left ringing.
            try:
                # The call's speech is archived in its conversation, or in one of its own.
                call = prepared.conversation_id or self._core.runtime.new_conversation(agent_name, "voice")
                process = self._core.runtime.builder.build_voice_process(agent_name, call)
                speech_url, voice = self.speech_server(agent_name, call)
                session = VoiceSession(
                    agent_name=agent_name,
                    endpoint=endpoint,
                    process=process,
                    speech_url=speech_url,
                    voice=voice,
                    report=partial(self.deliver_voice_handoff, conversation_id=prepared.conversation_id),
                    record=lambda role, text: self._core.runtime.record(agent_name, call, "voice", role, text),
                    conversation_id=prepared.conversation_id,
                )
                # Set before starting, for the opening turn's message_text_self requests.
                self._voice_session = session
                if on_prepared is not None:
                    await on_prepared(prepared)
                await session.start(initial_prompt)
            except BaseException as exc:  # a cancelled join (a declined app call) frees the slot too
                self._voice_session = None
                if prepared.abandon is not None:
                    try:
                        await prepared.abandon()
                    except Exception:
                        log.exception("Could not end the abandoned call for %s", agent_name)
                if isinstance(exc, CallNotAnswered):
                    log.info("Voice call for %s was not answered: %s", agent_name, type(exc).__name__)
                    raise
                if not isinstance(exc, Exception):
                    log.info("Voice call for %s stopped before it connected", agent_name)
                    raise
                log.exception("Could not join voice channel")
                return f"Could not join voice channel: {type(exc).__name__}"
            if on_joined is not None:
                on_joined()
            # This and "Voice session ended" let deploy scripts wait out a call.
            log.info("Voice session started for %s", agent_name)
            if not endpoint.present():
                self._end_call(self.finish_voice(session))
            return VOICE_JOINED.format(agent=agent_name)

    async def voice_request(self, agent_name: str, message: str, caller: str | None = None) -> str:
        """Queue a voice copy's request as a turn for its text-channel self.

        Returns at once so the call keeps going. The request is shown in the
        text channel and the reply is posted there like any chat reply. Like a
        chat message, it steers into a running chat or voice-request turn.
        The copy is the running call's, or one still handing off (finishing
        what was said before the call ended); *caller*, the copy's
        conversation, tells them apart.
        """
        message = message.strip()
        if not message or len(message) > MAX_VOICE_REQUEST_CHARS:
            return f"Provide a request of 1 to {MAX_VOICE_REQUEST_CHARS} characters."
        session = next((
            s for s in (self._voice_session, *self._voice_handoffs.values())
            if s is not None and s.agent_name == agent_name
            and (caller is None or s.conversation_id in (None, caller))
        ), None)
        if session is None:
            return "No voice session is active for you. This tool is only for your voice copy during a call."
        # The call's conversation, or the voice channel's connector when it has none.
        conversation_id = session.conversation_id
        try:
            connector = self._core.owner(conversation_id) if conversation_id is not None else self._core.home
        except KeyError:
            return "Your text channel is unavailable."
        if not connector.reachable(agent_name):
            return "Your text channel is unavailable."
        prompt = (
            "[Request from your voice-channel self, sent during a live voice call "
            "with the user]\n" + message + "\n\nYour reply is posted in your text "
            "channel for the user, the same as a reply to a message they sent there."
        )
        task = asyncio.create_task(connector.run_request(
            agent_name,
            Request(
                shown=VOICE_REQUEST_HEADER + message,
                prompt=prompt, label="voice request", steerable=True,
                title_source=message,
                kind="voice", said=f"Request from the voice call:\n{message}",
            ),
            conversation_id=conversation_id,
        ))
        self._voice_requests.add(task)
        task.add_done_callback(self._voice_requests.discard)
        task.add_done_callback(partial(self._log_voice_request_failure, agent_name))
        log.info("Voice request queued for %s (len=%d)", agent_name, len(message))
        return (
            "Sent to your text-channel self. Its reply will be posted in your text "
            "channel; check_text_self shows how it is going and what it posted."
        )

    def text_self_status(self, agent_name: str, caller: str | None = None) -> str:
        """What a voice copy's text-channel self is doing and has posted since the call began.

        For ``check_text_self``: whether a turn of the call's conversation is
        running or queued, the running turn's recent steps and the reply it
        has written so far (app calls, where the turn streams to the app), and
        the messages shown in the conversation since the call began (the
        voice requests and the text self's replies), newest kept when long.
        Read-only: the text session is not told and its turn is not touched.
        """
        session = next((
            s for s in (self._voice_session, *self._voice_handoffs.values())
            if s is not None and s.agent_name == agent_name
            and (caller is None or s.conversation_id in (None, caller))
        ), None)
        if session is None:
            return "No voice session is active for you. This tool is only for your voice copy during a call."
        conv = session.conversation_id
        if conv is None:
            return "This call has no conversation of its own, so there is no text-channel work to show."
        parts: list[str] = []
        if self._core.runtime.is_running(conv):
            live = None
            try:
                live = getattr(self._core.owner(conv), "live_turn", lambda _c: None)(conv)
            except KeyError:
                pass
            parts.append("Your text-channel self is working on a turn now.")
            if live is not None:
                steps = [
                    f"- {i['text']}" if i["kind"] == "narration"
                    else f"- {i['label']}" + (f": {i['detail']}" if i.get("detail") else "")
                    for i in live.items[-TEXT_SELF_STEPS:]
                ]
                if steps:
                    parts.append(f"Its latest steps ({len(live.items)} so far):\n" + "\n".join(steps))
                if live.written.strip():
                    parts.append("Its reply so far:\n" + live.written.strip())
        elif self._core.runtime.is_queued(conv):
            parts.append("Your text-channel self has a turn queued; it has not started yet.")
        else:
            parts.append("Your text-channel self is idle: no turn is running.")
        lines = [
            _status_line(m, agent_name) for m in self._core.runtime.store.messages.shown_in(conv)
            if m.at >= session.began_at and m.notice != "activity"
        ]
        if lines:
            kept: list[str] = []
            budget = TEXT_SELF_STATUS_CHARS
            for line in reversed(lines):
                budget -= len(line) + 2
                if budget < 0:
                    break
                kept.append(line)
            kept.reverse()
            if len(kept) < len(lines):
                kept.insert(0, f"({len(lines) - len(kept)} earlier messages left out.)")
            parts.append("Shown in this call's conversation since the call began, oldest first:\n\n" + "\n\n".join(kept))
        else:
            parts.append("Nothing has been posted in this call's conversation since the call began.")
        return "\n\n".join(parts)

    async def deliver_voice_handoff(self, agent_name: str, content: str, conversation_id: str | None = None) -> str:
        """Give the text agent the voice summary and always post the reply.

        The debrief runs in the call's thread (*conversation_id*), after the requests the voice
        copy sent there, or in a new thread when the call has none. The
        agent's reply confirms the debrief arrived; if it is empty or the
        delivery fails, a fixed notice is posted instead. The debrief is saved
        under the agent's workspace first, so it outlives context compaction
        and failed deliveries, and the posted reply is appended to it.
        """
        conv = conversation_id or self._core.runtime.new_conversation(agent_name, "voice")
        record = self._save_voice_debrief(agent_name, content)
        saved_note = (
            f" A copy of this debrief is saved in your workspace at {record.relative_to(self._core.runtime.layout.agent_dir(agent_name))}."
            if record else ""
        )

        replies: list[int] = []

        async def post(text: str) -> None:
            # The reply's recorded message (none when the turn failed or wrote nothing).
            message_id = replies[-1] if replies else None
            if conversation_id is not None:
                try:
                    owner = self._core.owner(conversation_id)
                except KeyError:
                    owner = None
                if owner is None or not await owner.post(agent_name, conversation_id, text, message_id=message_id):
                    log.error("Voice debrief for %s not posted: thread %s is gone", agent_name, conversation_id)
            else:
                await self._core.outreach.post_new_conversation(
                    agent_name, conv, text, kind="voice", title_source=content + "\n\n" + text,
                    message_id=message_id,
                )

        try:
            reply = (await self._core.runtime.run_turn(
                agent_name,
                content + "\n\nThe voice session has ended." + saved_note + " Send the user a "
                "brief message in your text channel confirming you received this debrief, "
                "with the conversation's takeaways or next steps. Your reply will be posted "
                "there, and you must reply with a message.",
                conv=conv, kind="voice", said=content, on_reply=replies.append, priority="chat",
            )).text
        except Exception:
            self._append_voice_debrief(record, VOICE_DEBRIEF_FAILED)
            await post(VOICE_DEBRIEF_FAILED)
            raise
        posted = reply.replace("[NO_POST]", "").replace("[SILENCE]", "").strip() or VOICE_DEBRIEF_EMPTY
        self._append_voice_debrief(record, posted)
        await post(posted)
        return reply

    def _save_voice_debrief(self, agent_name: str, content: str) -> Path | None:
        """Write the debrief to ``voice-debriefs/`` in the agent's workspace."""
        now = datetime.now().astimezone()
        directory = self._core.runtime.layout.agent_dir(agent_name) / "voice-debriefs"
        path = directory / f"{now:%Y-%m-%d-%H%M%S}.md"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# Voice call debrief, {now:%Y-%m-%d %H:%M %Z}\n\n{content.strip()}\n")
        except OSError:
            log.exception("Could not save voice debrief for %s", agent_name)
            return None
        return path

    @staticmethod
    def _append_voice_debrief(path: Path | None, posted: str) -> None:
        if path is None:
            return
        try:
            with path.open("a") as record:
                record.write(f"\n## Posted in the text channel\n\n{posted}\n")
        except OSError:
            log.exception("Could not append to voice debrief %s", path)

    async def finish_voice(self, session: VoiceSession, *, wait: bool = True) -> None:
        """End *session*'s call and free the call slot, then hand off (the voice copy's summary to its text
        self) in a task of its own, so a new call can start meanwhile; *wait* waits for the handoff too."""
        async with self._voice_lock:
            if self._voice_session is not session:
                return
            try:
                await session.hang_up()
            finally:
                self._voice_session = None
                handoff = asyncio.create_task(self._hand_off(session))
                self._voice_handoffs[handoff] = session
                handoff.add_done_callback(lambda task: self._voice_handoffs.pop(task, None))
        if wait:
            await handoff

    def _end_call(self, finishing: Awaitable[None]) -> None:
        """End a call in a task of its own, kept until it is done."""
        task = asyncio.ensure_future(finishing)
        self._voice_ends.add(task)
        task.add_done_callback(self._voice_ends.discard)

    async def _hand_off(self, session: VoiceSession) -> None:
        try:
            await session.hand_off()
        except Exception:
            log.exception("Voice handoff failed for %s", session.agent_name)
        finally:
            # This and "Voice session started" let deploy scripts wait out a call and its handoff.
            log.info("Voice session ended for %s", session.agent_name)

    async def shutdown(self) -> None:
        """End the running call and wait for every handoff, so each debrief is posted while the connectors can."""
        if self._voice_session:
            await self.finish_voice(self._voice_session)
        await asyncio.gather(*self._voice_handoffs, return_exceptions=True)
