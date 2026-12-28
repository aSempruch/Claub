from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import shutil
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord import app_commands

from claude_assistant.claub_core import ClaubCore
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.config import validate_model
from claude_assistant.features import Titles
from claude_assistant.connector import Notice, Request, VoiceCall
from claude_assistant.discord.activity import ToolProgress
from claude_assistant.discord.attachments import download_attachments
from claude_assistant.discord.chunker import chunk_message
from claude_assistant.discord.router import Router
from claude_assistant.discord.voice import DiscordVoiceEndpoint
from claude_assistant.file_sender import extract_files
from claude_assistant.model_catalog import list_models, with_pins
from claude_assistant.providers import ModelOption, authentication_message
from claude_assistant.reach import Reminder
from claude_assistant.reply_summary import flatten
from claude_assistant.thread_titles import generate_title, provisional_title
from claude_assistant.turn_events import Narration, ToolUse, TurnEvent
from claude_assistant.voice import VoiceSession

log = logging.getLogger(__name__)

# Reaction on a chat message that joined the agent's running turn.
_STEERED_REACTION = "\N{RIGHTWARDS ARROW WITH HOOK}\ufe0f"


# Sends a slash command's reply to whoever used it.
_Reply = Callable[[str], Awaitable[Any]]


_TYPING_TIMEOUT = 5.0

# Threads drop out of the channel's list after a week without activity,
# Discord's longest setting; a message in an archived thread reopens it.
THREAD_ARCHIVE_MINUTES = 10080
# Discord rejects thread names over 100 characters.
MAX_THREAD_NAME = 100
# Starter messages in the agent's channel for threads Claub opens itself.
SCHEDULED_ICON = "\N{ALARM CLOCK}"
HEARTBEAT_ICON = "\N{BELL}"
VOICE_ICON = "\N{MICROPHONE}"
# An agent's reach_user message while the app is not ready for outreach.
REMINDER_ICON = "\N{PUSHPIN}"
# The starter icon for each kind of conversation the core opens.
_STARTER_ICONS = {
    "schedule": SCHEDULED_ICON, "heartbeat": HEARTBEAT_ICON, "voice": VOICE_ICON, "reminder": REMINDER_ICON,
}
_THREAD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)
# Messages people write; system notices such as pins are ignored.
_CHAT_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)


@dataclass
class _Progress:
    """How many of a reply's chunks have been sent, across its delivery attempts."""

    sent: int = 0


@contextlib.asynccontextmanager
async def _safe_typing(channel: discord.abc.Messageable):
    """channel.typing() that never drops or stalls the message behind it.

    The typing indicator is cosmetic, so any failure to turn it on is swallowed
    and the body proceeds without it. Discord can return 429 (error 40062) on
    /typing for a specific channel even when the rest of the API works, and the
    HTTP connection itself can hang — one such hang held a message for 2.5 min
    and then dropped it when aiohttp's ConnectionTimeoutError escaped. So the
    call is bounded by a short timeout and every network-level error is caught,
    not just discord.HTTPException.

    The indicator starts in the background, so the body never waits for it: a
    message that steers into a running turn must reach it at once, or the turn
    may end first and the message run as a second turn.
    """
    cm = channel.typing()

    async def start() -> bool:
        try:
            async with asyncio.timeout(_TYPING_TIMEOUT):
                await cm.__aenter__()
            return True
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError, OSError) as e:
            log.warning("typing indicator unavailable for channel %s: %r", channel.id, e)
            return False

    starting = asyncio.create_task(start())
    try:
        yield
    finally:
        starting.cancel()
        # wait() does not raise for the task's own cancellation, so a
        # cancellation of this task still propagates.
        await asyncio.wait({starting})
        if not starting.cancelled() and starting.result():
            await cm.__aexit__(None, None, None)


class DiscordConnector:
    """Claub's Discord connector: agents' channels, threads, webhooks and voice channel."""

    name = "discord"
    serves_as_home = True     # its channels are always there to post in
    has_voice_channel = True  # agents' calls join the configured voice channel
    rings_user = False
    keeps_reminders = False   # a reach_user message is an ordinary post
    show_secret = None

    def __init__(self, core: ClaubCore, token: str) -> None:
        self.core = core
        self.router = Router(core.runtime.store, core.runtime.known)
        self._token = token

        # Background work the connector starts (thread titles, ending a voice call): kept until done.
        self._tasks: set[asyncio.Task] = set()
        # Activity message of each conversation's running chat turn, when shown.
        self._tool_progress: dict[str, ToolProgress] = {}
        self._webhooks: dict[int, discord.Webhook] = {}  # channel_id -> webhook

        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        self._client = discord.Client(intents=intents)
        self._tree = app_commands.CommandTree(self._client)
        self._slash_sync_task: asyncio.Task | None = None
        self._model_options_task: asyncio.Task | None = None
        self._model_options: list[ModelOption] = []
        # Set at the first on_ready: notices sent before then would find no channel.
        self._first_ready = asyncio.Event()
        self._setup_events()
        self._register_slash_commands()

    def _setup_events(self) -> None:
        # setup_hook fires once before the gateway connects; on_ready fires
        # on every (re)connect. Putting init in setup_hook avoids syncing the
        # slash commands and listing models again on Discord reconnects. The
        # core starts its own tasks once, before the client connects.
        async def setup_hook() -> None:
            self._slash_sync_task = asyncio.create_task(self._sync_slash_commands())
            self._model_options_task = asyncio.create_task(self._load_model_options())

        self._client.setup_hook = setup_hook  # type: ignore[method-assign]

        @self._client.event
        async def on_ready() -> None:
            log.info("Discord connected as %s", self._client.user)
            self._first_ready.set()

        @self._client.event
        async def on_message(message: discord.Message) -> None:
            if message.author == self._client.user or message.author.bot:
                return
            if not self._allowed(message.author.id):
                return
            await self._handle_message(message)

        @self._client.event
        async def on_voice_state_update(member, before, after) -> None:
            session, endpoint = self._voice_call()
            if not session or not endpoint or before.channel != endpoint.channel or after.channel == endpoint.channel:
                return
            if self._client.user and member.id == self._client.user.id:
                self._spawn(self.core.voice.finish_voice(session), "Ending the voice call")
                return
            if member.id not in endpoint.allowed_user_ids:
                return
            if endpoint.present():
                return
            self._spawn(self.core.voice.finish_voice(session), "Ending the voice call")

    def _allowed(self, user_id: int) -> bool:
        """Whether *user_id* may use the bot: only users in ``allowed_user_ids`` (empty: nobody)."""
        return str(user_id) in self.core.config.allowed_user_ids

    def _spawn(self, coro: Coroutine[Any, Any, Any], what: str) -> asyncio.Task:
        """Run *coro* in the background, keeping a reference until it ends and logging its failure."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def done(task: asyncio.Task) -> None:
            self._tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                log.error("%s failed", what, exc_info=task.exception())

        task.add_done_callback(done)
        return task

    def _voice_call(self) -> tuple[VoiceSession | None, DiscordVoiceEndpoint | None]:
        """The live voice session and its voice channel, when the call is in Discord."""
        session = self.core.voice.voice_session
        endpoint = session.endpoint if session is not None else None
        if not isinstance(endpoint, DiscordVoiceEndpoint):
            return None, None
        return session, endpoint

    # --- Connector ---

    def _thread_id(self, conversation_id: str) -> int | None:
        """The thread a conversation is in (its ``discord`` link), if it has one."""
        external = self.core.runtime.store.conversations.external_id(conversation_id, self.name)
        return int(external) if external is not None and external.isdigit() else None

    def reachable(self, agent: str) -> bool:
        return self._agent_channel(agent) is not None

    def outreach_ready(self) -> bool:
        """Never: Discord is ``home``, where outreach goes when no other connector is ready."""
        return False

    async def run_request(
        self, agent: str, request: Request, *, conversation_id: str | None = None,
        on_conversation: Callable[[str], None] | None = None,
    ) -> str | None:
        """Show a request, run it in a thread's conversation, post the reply there.

        Used for requests that did not arrive as a Discord message (the voice
        copy's requests to its text self).
        Without *conversation_id*, the request is shown in the agent's channel
        and opens a new thread, titled from its ``title_source``; with one, it
        continues that conversation's thread, which must be one of the agent's.
        ``on_conversation`` is given the conversation either way. Returns the
        reply, or None when the turn failed or was dropped; failures are
        reported in the thread.

        A ``steerable`` request is treated like a chat message: it steers into
        a running chat turn (returning None, since that turn posts the joined
        reply), and its own turn accepts steers. The archive keeps ``said``,
        the request without its prompt instructions, as a ``kind`` message.
        """
        channel = self._agent_channel(agent)
        if channel is None:
            raise RuntimeError(f"The Discord channel for {agent} is unavailable.")
        thread = None
        if conversation_id is not None:
            thread_id = self._thread_id(conversation_id)
            thread = await self._find_thread(thread_id) if thread_id is not None else None
            if thread is None or thread.parent_id != channel.id:
                raise ValueError(
                    f"thread {conversation_id} is not one of {agent}'s threads; leave "
                    "thread_id out to start a new conversation"
                )
        label = request.label
        shown_message = None
        chunks = chunk_message(request.shown)
        try:
            if thread is None:
                shown_message = await channel.send(
                    chunks[0], allowed_mentions=discord.AllowedMentions.none(),
                )
                chunks = chunks[1:]
                thread = await self._open_thread(shown_message, request.title_source or request.shown)
            for chunk in chunks:
                shown_message = await thread.send(
                    chunk, allowed_mentions=discord.AllowedMentions.none(),
                )
        except _THREAD_ERRORS:
            log.warning("Could not show %s for %s", label, agent, exc_info=True)
            if thread is None:
                return None
        conv = self.core.runtime.conversation_for(agent, self.name, thread.id, origin=request.kind)
        if on_conversation is not None:
            on_conversation(conv)
        return await self._run_request_turn(
            thread, conv, agent, shown_message,
            prompt=request.prompt, label=label, steerable=request.steerable,
            kind=request.kind, said=request.said,
        )

    async def _run_request_turn(
        self, thread: discord.Thread, conv: str, agent_name: str, shown_message: Any, *,
        prompt: str, label: str, steerable: bool, kind: str, said: str,
    ) -> str | None:
        """Run a shown request in conversation *conv* (*thread*'s) and post the reply there."""
        async with _safe_typing(thread):
            async with self._showing_tools(thread, agent_name, conv) as on_event:
                outcome = await self.core.run_conversation_turn(
                    agent_name, conv, prompt, kind=kind, said=said,
                    steerable=steerable, label=label, on_event=on_event,
                )
            if outcome.status == "failed":
                await thread.send(outcome.text)
        if outcome.status == "steered":
            self._split_tool_progress(conv)
            if shown_message is not None:
                try:
                    await shown_message.add_reaction(_STEERED_REACTION)
                except (discord.HTTPException, aiohttp.ClientError, OSError):
                    log.warning("Could not mark steered %s for %s", label, agent_name)
        if outcome.status != "replied":
            return None
        await self._deliver_result(thread, agent_name, outcome.raw)
        return outcome.raw

    # --- Message handling ---

    async def _handle_message(self, message: discord.Message) -> None:
        content = message.content.strip()
        voice_session, voice_endpoint = self._voice_call()
        if voice_session and voice_endpoint and message.channel.id == voice_endpoint.channel.id:
            if message.author.id in voice_endpoint.allowed_user_ids and (content or message.attachments):
                await self._handle_voice_chat_message(message, voice_session, content)
            return

        agent_name, conv = self._resolve(message.channel)
        if agent_name is None or message.type not in _CHAT_MESSAGE_TYPES:
            return
        if conv is not None:
            await self._handle_agent_message(
                message, agent_name, content, channel=message.channel, conv=conv,
            )
            return

        # A message in the agent's channel starts a new conversation, in a
        # thread on that message.
        title_source = content or " ".join(a.filename for a in message.attachments)
        try:
            thread = await self._open_thread(message, title_source)
        except _THREAD_ERRORS as e:
            log.warning("Could not open a thread for %s", agent_name, exc_info=True)
            await message.channel.send(f"Could not open a thread for this conversation: {e}")
            return
        await self._handle_agent_message(
            message, agent_name, content, channel=thread,
            conv=self.core.runtime.conversation_for(agent_name, self.name, thread.id),
        )

    async def _handle_voice_chat_message(
        self, message: discord.Message, session: VoiceSession, content: str
    ) -> None:
        attachment_dir = None
        if message.attachments:
            try:
                footer = await download_attachments(
                    message, session.agent_name, self.core.runtime.layout.attachments_dir, voice=True,
                )
            except ValueError as exc:
                await message.channel.send(str(exc))
                return
            except Exception:
                log.exception("Could not download voice chat attachments")
                await message.channel.send("Could not save the attachments for the voice agent.")
                return
            content += footer
            attachment_dir = self.core.runtime.layout.attachments_dir / session.agent_name / str(message.id)
        image_paths = [Path(path) for path in re.findall(
            r'^- (/[^\n]+?) \(image/[^\n]+\)$', footer, re.MULTILINE
        )] if message.attachments else []
        if not session.queue_chat_message(content, attachment_dir, image_paths):
            if attachment_dir is not None:
                shutil.rmtree(attachment_dir, ignore_errors=True)
            await message.channel.send("The voice session ended or its input queue is full. Please retry.")

    async def _handle_agent_message(
        self, message: discord.Message, agent_name: str, content: str, *,
        conv: str, channel: discord.abc.Messageable | None = None,
    ) -> None:
        """Run a chat message in conversation *conv*, replying in *channel* (default the message's)."""
        channel = channel or message.channel
        log.info(
            "Handling message for %s (chan=%s, conv=%s, len=%d)",
            agent_name, message.channel.id, conv, len(content),
        )
        # Read before the download, so a /clear sent meanwhile drops this message.
        clear_count = self.core.runtime.clear_count(conv)
        footer = await download_attachments(message, agent_name, self.core.runtime.layout.attachments_dir)
        if footer:
            content = (content + footer) if content else footer.lstrip()
        async with _safe_typing(channel):
            async with self._showing_tools(channel, agent_name, conv) as on_event:
                outcome = await self.core.run_conversation_turn(
                    agent_name, conv, content, kind="chat", steerable=True,
                    clear_count=clear_count, on_event=on_event,
                )
            if outcome.status == "failed":
                await channel.send(outcome.text)
        if outcome.status == "steered":
            self._split_tool_progress(conv)
            try:
                await message.add_reaction(_STEERED_REACTION)
            except discord.HTTPException:
                log.warning("Could not mark steered message for %s", agent_name)
        elif outcome.status == "replied":
            await self._deliver_result(channel, agent_name, outcome.raw)

    def _split_tool_progress(self, conv: str) -> None:
        """After a steer, later tool calls go below the steered message, where they are seen."""
        progress = self._tool_progress.get(conv)
        if progress is not None:
            progress.split()

    @contextlib.asynccontextmanager
    async def _showing_tools(self, channel: discord.TextChannel, agent_name: str, conv: str):
        """Yield the turn's event consumer, which shows conversation *conv*'s turn as it runs.

        The tool calls and the text written before them post in the channel
        in order; the reply then holds only the text after the last call. The
        activity messages are final on exit, so they always land before the reply.
        """
        # Silent, so only the reply that follows notifies.
        progress = ToolProgress(
            lambda text: self._send_response(channel, agent_name, text, silent=True),
            workspace=self.core.runtime.layout.agent_dir(agent_name).absolute(),
        )

        def on_event(event: TurnEvent) -> None:
            if isinstance(event, ToolUse | Narration):
                # Registered once the turn shows something, not on entry: a message
                # that steers into the running turn passes through here too, and
                # must not take over that turn's progress, which it splits.
                self._tool_progress[conv] = progress
                progress.show(event)

        try:
            yield on_event
        finally:
            if self._tool_progress.get(conv) is progress:
                del self._tool_progress[conv]
            await progress.close()

    # --- Threads ---

    def _route(self, channel: Any) -> tuple[str | None, int | None]:
        """The agent a channel or thread belongs to, and the thread's ID (None in the channel itself)."""
        if isinstance(channel, discord.Thread):
            return self.router.route(str(channel.parent_id)), channel.id
        return self.router.route(str(channel.id)), None

    def _resolve(self, channel: Any) -> tuple[str | None, str | None]:
        """The agent a channel or thread belongs to, and the thread's conversation.

        The conversation is None in the agent's channel itself, where every
        message starts a new one. A thread's conversation is made the first
        time it is asked for (one transaction, so two messages racing for a
        new thread share one).
        """
        agent_name, thread_id = self._route(channel)
        if agent_name is None or thread_id is None:
            return agent_name, None
        return agent_name, self.core.runtime.conversation_for(agent_name, self.name, thread_id)

    def _agent_channel(self, agent_name: str) -> discord.TextChannel | None:
        channel_id = self.core.runtime.channel_of(agent_name, self.name)
        channel = self._client.get_channel(int(channel_id)) if channel_id else None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _find_thread(self, thread_id: int) -> discord.Thread | None:
        """A thread by ID, fetched from Discord when not cached (archived threads are not)."""
        thread = self._client.get_channel(thread_id)
        if thread is None:
            try:
                thread = await self._client.fetch_channel(thread_id)
            except _THREAD_ERRORS:
                log.warning("Could not fetch thread %s", thread_id, exc_info=True)
                return None
        return thread if isinstance(thread, discord.Thread) else None

    def _save_title(self, thread: discord.Thread, title: str) -> None:
        agent_name, conv = self._resolve(thread)
        if agent_name is None or conv is None:
            return
        self.core.runtime.set_title(agent_name, conv, title)

    async def _open_thread(self, starter: discord.Message, title_source: str) -> discord.Thread:
        """Open a thread on *starter* under a provisional name cut from *title_source*.

        Its 2-4 word title comes from a small model call in the background,
        started at once so it usually lands while the first turn is running;
        its claude CLI runs alongside the agent's (on the fixed token).
        """
        thread = await starter.create_thread(
            name=provisional_title(title_source)[:MAX_THREAD_NAME],
            auto_archive_duration=THREAD_ARCHIVE_MINUTES,
        )
        self._spawn(self._retitle(thread, title_source), "Retitling a thread")
        return thread

    async def _title(self, title_source: str, agent: str | None = None, conv: str | None = None) -> str:
        """A thread name for *title_source*: the small model's title, else (``titles.enabled: false``, or the
        call failed) the name cut from it."""
        model = self.core.small_model_for(agent, conv) if agent else self.core.small_model
        providers = self.core.config.providers
        title = await generate_title(title_source, model, providers) if self.core.feature(Titles) is not None else None
        return title or provisional_title(title_source)

    async def _retitle(self, thread: discord.Thread, title_source: str) -> None:
        if self.core.feature(Titles) is None:
            return  # titles.enabled: false keeps the name cut from the message, with no model call
        try:
            agent_name, conv = self._resolve(thread)
            model = self.core.small_model_for(agent_name, conv) if agent_name else self.core.small_model
            title = await generate_title(title_source, model, self.core.config.providers)
            if title:
                self._save_title(thread, title)
            if title and title != thread.name:
                await thread.edit(name=title)
        except Exception:
            log.warning("Could not retitle thread %s", thread.id, exc_info=True)

    async def post_new_conversation(
        self, agent: str, conversation_id: str, text: str, *, kind: str, title_source: str,
        reminder_id: str | None = None, message_id: int | None = None,
    ) -> str | None:
        """Post a reply from a conversation that has no thread yet.

        For turns Claub starts itself (schedules, heartbeats, a voice
        debrief): a titled starter goes in the agent's channel, and the reply
        in a thread on it, linked to the conversation so a reply there
        continues it. Returns the conversation. When the thread cannot be
        opened the reply is posted in the channel instead, the conversation
        stays without a thread, and None is returned. Discord has no
        reminders, so *reminder_id* is ignored, and keeps its own record of
        what it shows, so *message_id* is too.
        """
        channel = self._agent_channel(agent)
        if channel is None:
            log.error("Channel not found for agent %s", agent)
            return None
        title = await self._title(title_source, agent, conversation_id)
        try:
            starter = await self._send_response(channel, agent, f"{_STARTER_ICONS[kind]} **{title}**")
            # A webhook's message is not bound to the bot's connection, so the
            # thread is opened through the channel.
            thread = await channel.get_partial_message(starter.id).create_thread(
                name=title[:MAX_THREAD_NAME], auto_archive_duration=THREAD_ARCHIVE_MINUTES,
            )
        except _THREAD_ERRORS:
            log.warning("Could not open a thread for %s; replying in its channel", agent, exc_info=True)
            await self._deliver_result(channel, agent, text)
            return None
        self.core.runtime.link(agent, conversation_id, self.name, str(thread.id))
        self.core.runtime.set_title(agent, conversation_id, title)
        await self._deliver_result(thread, agent, text)
        return conversation_id

    async def post(
        self, agent: str, conversation_id: str, text: str, *, reminder_id: str | None = None,
        message_id: int | None = None,
    ) -> bool:
        """Post the agent's *text* in an existing thread, in chunks with a retry; False when the thread is gone."""
        thread_id = self._thread_id(conversation_id)
        thread = await self._find_thread(thread_id) if thread_id is not None else None
        if thread is None:
            return False
        await self._deliver_result(thread, agent, text)
        return True

    @contextlib.asynccontextmanager
    async def showing_turn(self, agent: str, conversation_id: str, turn_id: int | None):
        """Show a turn the agent's process began on its own in its thread as it runs (``_showing_tools``)."""
        thread_id = self._thread_id(conversation_id)
        thread = await self._find_thread(thread_id) if thread_id is not None else None
        if thread is None:
            yield None
            return
        async with self._showing_tools(thread, agent, conversation_id) as on_event:
            yield on_event

    async def note(self, agent: str, conversation_id: str, notice: Notice) -> bool:
        """Post Claub's *notice* in an existing thread as one silent message; False when the thread is gone.

        A passing remark (an idle compaction) is subtext.
        """
        thread_id = self._thread_id(conversation_id)
        thread = await self._find_thread(thread_id) if thread_id is not None else None
        if thread is None:
            return False
        text = f"-# {notice.text}" if notice.passing else notice.text
        try:
            await self._send_response(thread, agent, text, silent=True)
        except _THREAD_ERRORS:
            log.warning("Could not post in thread %s", conversation_id, exc_info=True)
            return False
        return True

    async def has_conversation(self, agent: str, conversation_id: str) -> bool:
        thread_id = self._thread_id(conversation_id)
        return thread_id is not None and await self._find_thread(thread_id) is not None

    def retitle_kept(self, agent: str | None, conversation_id: str) -> None:
        """Nothing: a thread is titled when it opens, ephemeral or not."""

    async def prepare_voice_call(
        self, agent: str, initial_prompt: str, *, conversation_id: str | None = None, outgoing: bool = False,
        reminder_id: str | None = None,
    ) -> VoiceCall | str:
        """The configured voice channel with the people allowed on the call, and its thread.

        Returns why not instead when the channel is gone or nobody allowed
        is in it.
        """
        channel = self._client.get_channel(int(self.core.config.voice_channel_id))
        if not isinstance(channel, discord.VoiceChannel):
            return "Configured voice channel is unavailable."
        allowed = {int(x) for x in self.core.config.allowed_user_ids}
        if not allowed:
            return "Nobody may use the voice channel: allowed_user_ids is empty."
        participants = {m.id for m in channel.members if not m.bot} & allowed
        if not participants:
            return "Join the configured voice channel first."
        thread = await self._voice_call_thread(agent, initial_prompt)
        conversation = (
            self.core.runtime.conversation_for(agent, self.name, thread.id, origin="voice") if thread else None
        )
        return VoiceCall(DiscordVoiceEndpoint(channel, participants), conversation)

    async def _voice_call_thread(self, agent_name: str, initial_prompt: str) -> discord.Thread | None:
        """Thread for a voice call's requests and debrief.

        The text agent joins voice from inside one of its turns, so the call
        continues the agent's most recently active thread. Without one, a
        new thread is opened in the agent's channel.
        """
        current = self.core.runtime.last_active(agent_name, self.name)
        thread_id = self._thread_id(current) if current is not None else None
        if thread_id is not None:
            thread = await self._find_thread(thread_id)
            if thread is not None:
                return thread
        channel = self._agent_channel(agent_name)
        if channel is None:
            return None
        try:
            starter = await self._send_response(channel, agent_name, f"{VOICE_ICON} **Voice call**")
            return await self._open_thread(
                channel.get_partial_message(starter.id), initial_prompt,
            )
        except _THREAD_ERRORS:
            log.warning("Could not open a voice call thread for %s", agent_name, exc_info=True)
            return None

    # --- Commands ---

    def _register_slash_commands(self) -> None:
        """Discord slash commands: /clear, /stop, /compact and /model.

        They are global application commands, and the application's bot token
        is shared with other Claub instances. Every instance receives every
        interaction, so each answers only in channels it routes and stays
        silent elsewhere, leaving the interaction to the owning instance.
        """
        tree = self._tree

        @tree.command(name="clear", description="Start this thread's conversation over")
        @app_commands.guild_only()
        async def clear(interaction: discord.Interaction) -> None:
            await self._run_slash_command(interaction, self._handle_reset)

        @tree.command(name="stop", description="Stop this thread's turn (in the channel: every running turn of its agent)")
        @app_commands.guild_only()
        async def stop(interaction: discord.Interaction) -> None:
            await self._run_slash_command(interaction, self._handle_stop)

        @tree.command(name="compact", description="Summarize this thread's conversation to free context")
        @app_commands.guild_only()
        async def compact(interaction: discord.Interaction) -> None:
            await self._run_slash_command(interaction, self._handle_compact)

        @tree.command(name="model", description="Show or switch the model for this thread or channel")
        @app_commands.guild_only()
        @app_commands.describe(name="Model to switch to, or reset for the configured default")
        async def model(interaction: discord.Interaction, name: str | None = None) -> None:
            arg = (name or "").strip()
            await self._run_slash_command(
                interaction, lambda channel, reply: self._handle_model(channel, arg, reply)
            )

        @model.autocomplete("name")
        async def model_autocomplete(
            interaction: discord.Interaction, current: str
        ) -> list[app_commands.Choice[str]]:
            return [
                app_commands.Choice(name=o.label, value=o.value)
                for o in self._model_choices(current)
            ]

    def _model_choices(self, current: str) -> list[ModelOption]:
        """/model autocomplete entries matching what the user has typed so far."""
        options = [*with_pins(self._model_options, self.core.reach_engine.pinned_models()),
                   ModelOption("reset", "reset — back to the claub.yaml model")]
        needle = current.strip().lower()
        # Discord shows at most 25 choices.
        return [o for o in options if needle in o.value.lower() or needle in o.label.lower()][:25]

    async def _load_model_options(self) -> None:
        try:
            self._model_options = await list_models(providers=self.core.config.providers)
        except Exception:
            log.warning("Could not list models for /model", exc_info=True)
            return
        log.info("Loaded %d model(s) for /model", len(self._model_options))

    async def _sync_slash_commands(self) -> None:
        """Replace the application's global commands with this bot's set."""
        try:
            async with asyncio.timeout(60):
                synced = await self._tree.sync()
        except (discord.DiscordException, aiohttp.ClientError, TimeoutError):
            log.exception("Could not register slash commands")
            return
        log.info("Registered %d slash command(s)", len(synced))

    async def _run_slash_command(
        self,
        interaction: discord.Interaction,
        handler: Callable[[Any, _Reply], Awaitable[None]],
    ) -> None:
        """Run a command handler for a slash command used in one of our channels.

        The handler's first reply fills in the interaction's response; any
        further replies are posted to the channel.
        """
        if not self._allowed(interaction.user.id):
            return
        channel = interaction.channel
        if channel is None or self._route(channel)[0] is None:
            return
        # Discord fails an interaction left unanswered for 3 s, and /clear or
        # /stop can take longer while the agent process shuts down.
        await interaction.response.defer(thinking=True)
        answered = False

        async def reply(text: str) -> None:
            nonlocal answered
            if answered:
                await channel.send(text)
                return
            answered = True
            await interaction.edit_original_response(content=text)

        try:
            await handler(channel, reply)
        finally:
            if not answered:
                with contextlib.suppress(discord.HTTPException):
                    await interaction.delete_original_response()

    # Reply to a conversation command used in the agent's channel itself.
    NOT_IN_THREAD = (
        "Each message in this channel starts its own conversation thread. "
        "Use `/{command}` inside a thread to act on that conversation."
    )

    async def _handle_reset(self, channel: discord.abc.Messageable, reply: _Reply) -> None:
        agent_name, conv = self._resolve(channel)
        if agent_name is None:
            return
        if conv is None:
            await reply(self.NOT_IN_THREAD.format(command="clear"))
            return

        await self.core.runtime.clear_conversation(agent_name, conv)
        await reply("Conversation cleared. The next message here starts it over.")

    async def _handle_stop(self, channel: discord.abc.Messageable, reply: _Reply) -> None:
        """In a thread, stop its conversation's turn; in the channel, every running turn of the agent.

        A stop interrupts the turn and kills nothing else (see
        ``AgentRuntime.stop_conversation``); the conversations go on.
        """
        agent_name, conv = self._resolve(channel)
        if agent_name is None:
            return

        log.info("/stop received for %s (chan=%s, conv=%s)", agent_name, channel.id, conv)
        if conv is not None:
            stopped = await self.core.runtime.stop_conversation(conv)
            await reply("Stopped." if stopped else "Nothing is running in this thread.")
            return
        stopped = await self.core.runtime.stop_agent(agent_name)
        await reply(
            f"Stopped {len(stopped)} running turn{'s' if len(stopped) != 1 else ''} of `{agent_name}`."
            if stopped else f"Nothing of `{agent_name}` is running."
        )

    async def _handle_compact(self, channel: discord.abc.Messageable, reply: _Reply) -> None:
        agent_name, conv = self._resolve(channel)
        if agent_name is None:
            return
        if conv is None:
            await reply(self.NOT_IN_THREAD.format(command="compact"))
            return

        log.info("/compact received for %s (chan=%s)", agent_name, channel.id)
        if self.core.runtime.is_running(conv):
            # Turns queue on the conversation's FIFO lock, so the literal
            # "/compact" lands after the current turn rather than in it.
            # Say so — otherwise this looks hung for the length of the turn.
            await reply(
                f"`{agent_name}` is mid-turn — compacting when it finishes."
            )
        else:
            await reply("Compacting this conversation…")
        # Later notices go to the channel: a slash command's interaction token
        # expires after 15 minutes, and a queued compaction can outlast that.
        async with _safe_typing(channel):
            try:
                # raw=True: send the literal "/compact" slash command without the
                # first-message time prefix that would otherwise corrupt it.
                result = (await self.core.runtime.run_turn(agent_name, "/compact", raw=True, conv=conv)).text
            except AuthenticationError as exc:
                log.error("Backend %s authentication failed for %s", exc.backend, agent_name)
                await channel.send(authentication_message(exc.backend))
                return
            except RuntimeError as e:
                log.exception("Compaction failed for %s", agent_name)
                await channel.send(f"Compaction failed: {e}")
                return

        # A successful compaction returns an empty result; the CLI returns a
        # short message (e.g. "Not enough messages to compact.") when it no-ops.
        await channel.send(result.strip() or "Compaction complete.")

    async def _handle_model(
        self, channel: discord.abc.Messageable, arg: str, reply: _Reply
    ) -> None:
        """Show the model (empty ``arg``), switch it, or ``reset`` the override.

        In a thread this is the thread's own model. In the agent's channel it
        is the agent's default, which new threads and threads without their
        own model use.
        """
        agent_name, conv = self._resolve(channel)
        if agent_name is None:
            return

        runtime = self.core.runtime
        # The agent's own model (its topic's), else the instance's.
        config_model = runtime.models.topic_model(agent_name) or self.core.config.model
        # A thread's own model is its conversation's; the channel's is the agent topic's default.
        channel_model = runtime.models.agent_model(agent_name)
        own = runtime.models.conversation_model(conv) if conv else channel_model
        # What applies here once this level's own override is gone.
        fallback = (channel_model if conv else None) or config_model or "CLI default"
        scope = "this thread" if conv else "new conversations"

        def save(model: str | None) -> None:
            if conv:
                runtime.models.set_conversation_model(conv, model)
            else:
                runtime.models.set_agent_model(agent_name, model)

        if not arg:
            if own:
                await reply(f"Model: `{own}` ({'thread override' if conv else 'channel override'})")
            elif conv and channel_model:
                await reply(f"Model: `{channel_model}` (channel override)")
            elif config_model:
                await reply(f"Model: `{config_model}` (config default)")
            else:
                await reply("Model: CLI default")
            return

        previous = own or fallback
        if arg == "reset":
            save(None)
            head = f"Model for {scope} reset to `{fallback}` (was `{previous}`)."
        else:
            try:
                validate_model(arg)
            except ValueError as exc:
                await reply(str(exc))
                return
            save(arg)
            head = f"Model for {scope} set to `{arg}` (was `{previous}`)."

        log.info("/model for %s: %r", conv or agent_name, arg)
        # Deliberately no process teardown here: stopping mid-turn kills the
        # in-flight message, and because /model also marked the agent reaped,
        # run_turn re-raised instead of retrying — the reply was lost.
        # _process_for notices the model mismatch and restarts each process
        # once its current turn drains.
        when = (
            "Takes effect after the current turn finishes."
            if (self.core.runtime.is_running(conv) if conv else self.core.runtime.is_busy(agent_name))
            else "Takes effect on your next message."
        )
        await reply(f"{head} {when}")

    # --- Webhook sending ---

    async def _get_or_create_webhook(
        self, channel: discord.TextChannel
    ) -> discord.Webhook:
        """Return a cached webhook for the channel, creating one if needed."""
        if channel.id in self._webhooks:
            return self._webhooks[channel.id]
        for wh in await channel.webhooks():
            if wh.name == "claub-agent":
                self._webhooks[channel.id] = wh
                return wh
        wh = await channel.create_webhook(name="claub-agent")
        self._webhooks[channel.id] = wh
        return wh

    # Per-attempt cap on delivering one agent reply to Discord. During the
    # 2026-07-16 Discord API incident a webhook send hung indefinitely inside
    # discord.py (no total timeout on its HTTP calls), silently discarding the
    # reply and parking the handler task.
    DELIVER_TIMEOUT_S = 60.0

    async def _deliver_result(
        self,
        channel: discord.TextChannel,
        agent_name: str,
        result: str,
    ) -> None:
        """Deliver an agent reply with a timeout and one retry; log loudly on loss.

        The retry resumes at the first chunk not yet sent, so a reply is never posted twice.
        """
        progress = _Progress()
        for attempt in (1, 2):
            try:
                async with asyncio.timeout(self.DELIVER_TIMEOUT_S):
                    await self._send_chunked(channel, agent_name, result, progress)
                return
            except Exception:
                if attempt == 1:
                    log.warning(
                        "Delivering reply for %s failed, retrying once", agent_name,
                        exc_info=True,
                    )
                else:
                    log.error(
                        "Reply from %s LOST after retry (len=%d) — Discord send failed twice",
                        agent_name, len(result),
                        exc_info=True,
                    )

    async def _send_chunked(
        self,
        channel: discord.TextChannel,
        agent_name: str,
        result: str,
        progress: _Progress,
    ) -> None:
        """Chunk a result and send the non-empty pieces *progress* has not counted as sent yet."""
        result, paths = extract_files(result, self.core.runtime.layout.agent_file_roots(agent_name))
        result = flatten(result)  # Discord cannot fold a report under its summary: both, summary first
        # Built for each attempt: a discord.File is read once, so a retry needs new ones.
        files = []
        for path in paths:
            try:
                files.append(discord.File(path))
            except Exception:
                log.exception("Failed to open file for attachment: %s", path)
        chunks = chunk_message(result)
        if not chunks or all(not c.strip() for c in chunks):
            if files:
                # No text but have files — send files alone
                await self._send_response(channel, agent_name, "", files=files)
            else:
                log.warning("Agent %s returned empty response", agent_name)
            return
        for i, chunk in enumerate(chunks):
            if i < progress.sent:
                continue
            if chunk.strip():
                # Attach files to the last chunk
                chunk_files = files if i == len(chunks) - 1 else None
                await self._send_response(channel, agent_name, chunk, files=chunk_files)
            progress.sent = i + 1

    async def _send_response(
        self,
        channel: discord.TextChannel,
        agent_name: str,
        content: str,
        files: list[discord.File] | None = None,
        silent: bool = False,
    ) -> discord.Message | discord.WebhookMessage | None:
        """Send a message as the agent, using app identity or webhook per config.

        ``silent`` posts it without a push notification.
        """
        if not self.core.runtime.display_name(agent_name):
            kwargs: dict = {}
            if content:
                kwargs["content"] = content
            if files:
                kwargs["files"] = files
            if kwargs:
                if silent:
                    kwargs["silent"] = True
                return await channel.send(**kwargs)
            return None
        return await self._webhook_send(channel, agent_name, content, files=files, silent=silent)

    async def _webhook_send(
        self,
        channel: discord.TextChannel,
        agent_name: str,
        content: str,
        files: list[discord.File] | None = None,
        silent: bool = False,
    ) -> discord.WebhookMessage:
        """Send a message as the agent via webhook with custom name/avatar.

        Webhooks belong to a text channel; a thread's messages go through its
        parent channel's webhook.
        """
        display_name = self.core.runtime.display_name(agent_name)
        avatar_url = self.core.runtime.avatar_url(agent_name)
        kwargs: dict = {}
        conv = None
        if isinstance(channel, discord.Thread):
            if channel.parent is None:
                raise RuntimeError(f"Parent channel of thread {channel.id} is unavailable")
            webhook = await self._get_or_create_webhook(channel.parent)
            kwargs["thread"] = channel
            linked = self.core.runtime.store.conversations.by_link(self.name, str(channel.id))
            conv = linked.id if linked else None
        else:
            webhook = await self._get_or_create_webhook(channel)
        if content:
            kwargs["content"] = content
        if files:
            kwargs["files"] = files
        if silent:
            kwargs["silent"] = True
        if display_name:
            username = display_name
            tag = " · ".join(
                p for p in (self.core.runtime.models.effective_model(agent_name, conv),
                            self.core.runtime.context_tag(agent_name, conv)) if p
            )
            if tag:
                username = f"{username} [{tag}]"
            kwargs["username"] = username[:80]  # Discord webhook username limit
        if avatar_url:
            kwargs["avatar_url"] = avatar_url
        # wait=True is load-bearing for chunk ordering: with the default wait=0
        # Discord 204s on *accepting* the execution, not on creating the message,
        # so back-to-back chunks race and a long chunk can land after a short one
        # (2026-07-29: a 2-chunk reply arrived tail-first). wait=True makes each
        # send resolve only once the message exists, serializing the chunk loop.
        return await webhook.send(wait=True, **kwargs)

    # --- Utilities ---

    async def deliver_reach(self, agent: str, reminder: Reminder) -> None:
        """Discord has no steps: the reach server is never mounted for it, and the core posts there instead."""
        raise NotImplementedError("Discord does not deliver reminders")

    async def notify(self, agent: str, text: str, *, failure: bool = True) -> None:
        channel_id = self.core.runtime.channel_of(agent, self.name)
        if not channel_id:
            return
        channel = self._client.get_channel(int(channel_id))
        if channel and isinstance(channel, discord.TextChannel):
            await channel.send(text)

    async def alert(self, agent: str, text: str) -> None:
        """A notice about Claub itself, posted in *agent*'s channel like any notice (``notify``)."""
        await self.notify(agent, text)

    def connected(self) -> bool:
        """Logged in and the gateway is up (for ``/status``)."""
        return self._client.is_ready() and not self._client.is_closed()

    async def wait_until_connected(self) -> None:
        """Return once the client has been ready at least once, so channels resolve."""
        await self._first_ready.wait()

    # --- Lifecycle ---

    async def run(self) -> None:
        """Connect to Discord and handle its events until the client closes."""
        await self._client.start(self._token)

    async def close(self) -> None:
        for task in (self._slash_sync_task, self._model_options_task):
            if task:
                task.cancel()
        await self._client.close()
