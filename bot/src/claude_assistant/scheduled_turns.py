"""Turns Claub starts itself: schedule firings, heartbeat wakes, memory tidy-ups, continuations and restart wakes.

``ScheduledTurns`` runs each on the agents' ``AgentRuntime`` and posts its
reply where it belongs: a firing or a heartbeat in a new conversation through
the core's ``outreach``, a turn in an existing conversation through its
``owner`` (``turn_in_conversation``). The scheduler, the continuation lane and
the heartbeat loops (started by the core) call it. The core owns one, as
``ClaubCore.scheduled_turns``.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from claude_assistant.agent_runtime import Cleared
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.connector import Connector, Notice
from claude_assistant.continuations import continuation_wake, restart_wake, restart_wake_prompt
from claude_assistant.memory_tidy import tidy_prompt, tidy_since
from claude_assistant.providers import authentication_message
from claude_assistant.store import Continuation

if TYPE_CHECKING:
    from claude_assistant.claub_core import ClaubCore

log = logging.getLogger(__name__)


class ScheduledTurns:
    """The turns Claub starts itself, and where their replies are posted."""

    def __init__(self, core: ClaubCore) -> None:
        # The runtime the turns run on and the connectors their replies go through.
        self._core = core

    async def handle_scheduled(self, agent_name: str, prompt: str, firing_id: int | None = None) -> str:
        """Run a schedule's firing in a new conversation; post the reply unless [NO_POST]. Returns its outcome.

        The outcome (``replied``, ``no_post``, ``failed``, ``unreachable``,
        or ``dropped`` when the user's Stop or /clear ended it) ends the firing
        row (*firing_id*), which also gets the conversation.
        """
        if agent_name not in self._core.runtime.known:
            return "unreachable"

        connector = self._core.outreach
        if not connector.reachable(agent_name):
            log.error("Channel not found for agent %s", agent_name)
            return "unreachable"

        # Each firing is a new conversation, in its schedule's topic; it gets a thread only if it posts.
        firing = self._core.runtime.store.firings.get(firing_id) if firing_id is not None else None
        schedule = self._core.runtime.store.schedules.get(firing.schedule_id) if firing and firing.schedule_id else None
        if schedule is not None and schedule.resumes and schedule.conversation_id is not None:
            # One that resumes its conversation (after the usage limit) runs there, in the same session.
            self._core.runtime.store.firings.set_conversation(firing_id, schedule.conversation_id)
            return await self.turn_in_conversation(
                schedule.conversation_id, prompt, what="Resume", title_source=schedule.prompt, firing_id=firing_id,
            )
        conv = self._core.runtime.new_conversation(agent_name, "schedule", topic_id=firing.topic_id if firing else None)
        if firing_id is not None:
            self._core.runtime.store.firings.set_conversation(firing_id, conv)
        replies: list[int] = []
        try:
            turn = await self._core.runtime.run_turn(
                agent_name, prompt, conv=conv, kind="schedule", on_reply=replies.append, firing_id=firing_id,
                priority="scheduled",
            )
        except Cleared:
            log.info("Scheduled task for %s was dropped (Stop or /clear)", agent_name)
            return "dropped"
        except AuthenticationError as exc:
            log.error("Backend %s authentication failed for scheduled agent %s", exc.backend, agent_name)
            await self._core.notify(agent_name, authentication_message(exc.backend))
            return "failed"
        except RuntimeError as e:
            log.exception("Scheduled task failed for %s", agent_name)
            await self._core.notify(agent_name, f"Scheduled task failed: {e}")
            return "failed"

        if "[NO_POST]" in turn.text:
            log.info("Agent %s opted out of posting", agent_name)
            return "no_post"
        # The user gets the reply, not the narration between its steps (it stays in the transcript); a turn
        # that ended on a tool call has only narration, which then stands in.
        result = turn.reply or turn.text

        await connector.post_new_conversation(
            agent_name, conv, result, kind="schedule", title_source=prompt + "\n\n" + result,
            message_id=replies[-1] if replies else None,
        )
        return "replied"

    async def wake_cut_off(self, cut_off: list[tuple[str, tuple[dict, ...]]], *, started_at: float) -> None:
        """Run a turn in each conversation whose background tasks the last stop ended, telling it which, so work an
        agent was waiting on (a Monitor, a background build) does not just go quiet."""
        await self._core.connectors_ready()
        wakes = []
        for conv, tasks in cut_off:
            log.info("Waking %s: the restart ended its %d background task(s)", conv, len(tasks))
            wakes.append(self.turn_in_conversation(conv, restart_wake_prompt(tasks, started_at=started_at),
                                                   what="Restart wake", title_source="Background tasks stopped",
                                                   wake=restart_wake(tasks)))
        for result in await asyncio.gather(*wakes, return_exceptions=True):
            if isinstance(result, Exception):
                log.error("A restart wake failed: %s: %s", type(result).__name__, result)

    async def handle_continuation(self, c: Continuation, prompt: str) -> str:
        """Run a continuation's turn in its own conversation and post the reply there (``turn_in_conversation``)."""
        return await self.turn_in_conversation(c.conversation_id, prompt, what=f"Continuation {c.id}",
                                               title_source=c.message, wake=continuation_wake(c))

    async def turn_in_conversation(
        self, conv_id: str, prompt: str, *, what: str, title_source: str, firing_id: int | None = None,
        wake: str | None = None, kind: str = "schedule",
    ) -> str:
        """Run a turn Claub started (a continuation, a resume after the limit) in *conv_id*, its own session, and post
        the reply there, unless [NO_POST].

        Returns the outcome: ``replied``, ``no_post``, ``dropped`` (a Stop or
        /clear), or, running nothing, ``gone`` (no such conversation),
        ``unreachable`` (its agent is not running here) or ``closed`` (it or
        its topic is closed). A conversation no connector shows gets a place
        through ``outreach``, as a schedule's does. *wake*, when given, is
        posted first as a passing ``wake`` notice (a divider in the apps), so
        the user sees why the agent is back without being asked. A failed turn is noted
        in the conversation and raised. *what* names it in the log and the
        failure note. *kind* is the turn's (``subagent`` for a subagent's handback; default ``schedule``).
        """
        store = self._core.runtime.store
        conv = store.conversations.get(conv_id)
        if conv is None:
            log.warning("%s: conversation %s is gone", what, conv_id)
            return "gone"
        agent = store.topics.agent_of(conv.topic_id)
        if agent is None or agent not in self._core.runtime.known:
            log.warning("%s: the agent of conversation %s is not running here", what, conv.id)
            return "unreachable"
        topic = store.topics.get(conv.topic_id)
        if conv.closed_by is not None or topic is None or topic.state != "open":
            log.info("%s: conversation %s or its topic is closed; not run", what, conv.id)
            return "closed"
        try:
            connector: Connector | None = self._core.owner(conv.id)
        except KeyError:
            connector = None
        if wake is not None and connector is not None:
            try:
                await connector.note(agent, conv.id, Notice("wake", wake, passing=True))
            except Exception:
                log.warning("%s: could not post its wake notice in %s", what, conv.id, exc_info=True)
        replies: list[int] = []
        try:
            turn = await self._core.runtime.run_turn(
                agent, prompt, conv=conv.id, kind=kind, on_reply=replies.append, priority="scheduled",
                **({"firing_id": firing_id} if firing_id is not None else {}),
            )
        except Cleared:
            log.info("%s in %s was dropped (Stop or /clear)", what, conv.id)
            return "dropped"
        except AuthenticationError as exc:
            log.error("Backend %s authentication failed for the %s turn in %s", exc.backend, what, conv.id)
            await self._note_failure(connector, agent, conv.id, authentication_message(exc.backend))
            raise
        except RuntimeError as e:
            await self._note_failure(connector, agent, conv.id, f"{what.split()[0]} failed: {e}")
            raise
        if "[NO_POST]" in turn.text:
            log.info("Agent %s opted out of posting (%s)", agent, what)
            return "no_post"
        result = turn.reply or turn.text
        message_id = replies[-1] if replies else None
        if connector is None:
            await self._core.outreach.post_new_conversation(
                agent, conv.id, result, kind="schedule", title_source=title_source + "\n\n" + result,
                message_id=message_id,
            )
        elif not await connector.post(agent, conv.id, result, message_id=message_id):
            log.error("%s reply for %s not posted: conversation %s has no place in %s",
                      what, agent, conv.id, connector.name)
        return "replied"

    @staticmethod
    async def _note_failure(connector: Connector | None, agent: str, conv: str, text: str) -> None:
        if connector is None or not await connector.note(agent, conv, Notice("failure", text)):
            log.warning("Could not note a failure in conversation %s: %s", conv, text)

    async def handle_heartbeat_escalation(self, agent_name: str, reason: str, upkeep: bool = False) -> None:
        """Wake the agent for *reason* in a fresh conversation; post its reply unless [NO_POST].

        An ``upkeep`` reason (its schedule chain ended) is never shown to the
        user, so it does not shape the thread title either. A turn that
        fails is logged and raised, so the heartbeat loop counts the beat
        as failed; one the user's Stop or /clear ended is not a failure.
        """
        if agent_name not in self._core.runtime.known:
            return
        connector = self._core.outreach
        if not connector.reachable(agent_name):
            log.error("Channel not found for agent %s", agent_name)
            return

        now = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
        prompt = f"[heartbeat — current time: {now}] {reason}"
        conv = self._core.runtime.new_conversation(agent_name, "heartbeat")
        replies: list[int] = []
        try:
            turn = await self._core.runtime.run_turn(
                agent_name, prompt, conv=conv, kind="heartbeat", on_reply=replies.append, priority="scheduled",
            )
        except Cleared:
            log.info("Heartbeat escalation for %s was dropped (Stop or /clear)", agent_name)
            return
        except AuthenticationError:
            log.error("Claude authentication failed for heartbeat on %s", agent_name)
            raise
        except RuntimeError:
            log.error("Heartbeat escalation failed for %s", agent_name)
            raise

        if "[NO_POST]" in turn.text:
            log.info("Agent %s opted out of posting (heartbeat)", agent_name)
            return
        result = turn.reply or turn.text
        await connector.post_new_conversation(
            agent_name, conv, result, kind="heartbeat",
            title_source=result if upkeep else prompt + "\n\n" + result,
            message_id=replies[-1] if replies else None,
        )

    async def handle_memory_tidy(self, agent_name: str) -> None:
        """Have the agent tidy its memory notes from what it was told lately.

        A heartbeat check starts this once a tidy-up is due (see
        ``memory_tidy``). It runs in a fresh conversation that never posts;
        the archive keeps it as the record of the tidy-up, and its start
        is when the next one becomes due from.
        """
        archive = self._core.runtime.archives.get(agent_name)
        now = datetime.now()
        first = archive.last_tidy_at() is None
        since = tidy_since(archive, now.timestamp())
        conversations = archive.conversations_since(since)
        if not conversations:
            return
        conv = self._core.runtime.new_conversation(agent_name, "memory")
        try:
            await self._core.runtime.run_turn(
                agent_name, tidy_prompt(conversations, since, first, now), conv=conv, kind="memory",
                priority="background",
            )
        except Cleared:
            log.info("Memory tidy-up for %s was dropped (Stop or /clear)", agent_name)
        except (AuthenticationError, RuntimeError) as exc:
            log.exception("Memory tidy-up failed for %s", agent_name)
            self._core.health.fail(f"memory_tidy:{agent_name}", exc)
        else:
            self._core.health.ok(f"memory_tidy:{agent_name}")
