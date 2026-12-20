"""Claub's core: the lifecycle, and the wiring between the connectors, the runtime and each concern.

``ClaubCore`` starts and stops everything (the scheduler, the runtime's
loops, the embedded MCP server, the heartbeat loops), picks connectors by what
they can do, and runs a connector's conversation turns
(``run_conversation_turn``). Whatever reaches the user goes through one of the
attached connectors (see ``connector``), and every flow names its route: a
conversation goes to its ``owner``, a conversation the core starts itself to
``outreach``, and notices to ``home``. An instance runs with Discord, with
the app, or with both.

Each concern is an object the core owns:

- ``voice`` (``voice_calls``): the one call slot that Discord voice-channel
  calls and app calls share;
- ``reach_engine`` (``reach_engine``): agents' ``reach_user`` messages and
  reminders, the phone's actions on them, and their escalation;
- ``scheduled_turns`` (``scheduled_turns``): schedule firings, heartbeat
  wakes, memory tidy-ups, continuations and restart wakes;
- ``daily_backup`` (``daily_backup``): the daily backup and the notes' commit;
- ``bridges`` (``bridge_links``): the host-side bridges' probes;
- ``browser`` (``browser``): browser leases freed at the browser bridge.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import uvicorn

from claude_assistant.local_llm import LocalModelProxy
from claude_assistant.agent_runtime import AGENT_DIED, AgentRuntime, Cleared
from claude_assistant.bridge_links import BridgeLinks
from claude_assistant.browser import BrowserLeases
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.config import AssistantConfig, HeartbeatConfig, validate_model
from claude_assistant.connector import Connector, Notice, TurnOutcome
from claude_assistant.continuations import ContinuationLane
from claude_assistant.cron_compat import zone as cron_zone
from claude_assistant.daily_backup import DailyBackup
from claude_assistant.providers import FALLBACK, authentication_message, backend_of, refusal, triage_model_for
from claude_assistant.usage_limit import LIMIT_RETRY_S, RESUME_PROMPT
from claude_assistant.embedded_mcp import combine_mcp_apps, create_voice_server, secret_endpoint
from claude_assistant.file_sender import extract_files
from claude_assistant.firing_history import FiringHistory
from claude_assistant.health import Health
from claude_assistant.heartbeat import HeartbeatLoop, missed_one_shots_text
from claude_assistant.idle_compaction import IdleConversation
from claude_assistant.integrity import summary as integrity_summary
from claude_assistant.mcp_server import create_mcp_server
from claude_assistant.cron_compat import next_fire_ts
from claude_assistant.memory_server import create_memory_server
from claude_assistant.reach import ReachStore
from claude_assistant.reach_engine import ReachEngine
from claude_assistant.reach_server import create_reach_server
from claude_assistant.subagents import Subagents
from claude_assistant.subagents_server import create_subagents_server
from claude_assistant.topics_server import create_topics_server
from claude_assistant.pages_server import create_pages_server
from claude_assistant.turn_events import OnEvent
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.scheduled_turns import ScheduledTurns
from claude_assistant.secret_requests import SecretRequests
from claude_assistant.scheduler import Scheduler
from claude_assistant.voice_calls import VoiceCalls

log = logging.getLogger(__name__)

# How often the heartbeat loops are brought in line with the open top-level topics (``_follow_topics``).
TOPICS_FOLLOW_S = 60

# How long a returned MCP server waits for a shutdown to explain it.
MCP_STOP_GRACE_S = 1.0
# Longest a notice waits for Discord's first connection.
ALERT_CONNECT_WAIT_S = 120


ALERT_MODES = ("all", "app", "off")


def alert_mode() -> str:
    """``CLAUB_ALERTS``: ``all`` (default: the app when enabled, and Discord), ``app`` or ``off``."""
    mode = (os.environ.get("CLAUB_ALERTS") or "all").strip().lower()
    if mode not in ALERT_MODES:
        log.warning("CLAUB_ALERTS=%r is not one of %s; using all", mode, ", ".join(ALERT_MODES))
        return "all"
    return mode


class ClaubCore:
    def __init__(
        self,
        *,
        config: AssistantConfig,
        runtime: AgentRuntime,
        schedule_store: ScheduleStore | None = None,
        firing_history: FiringHistory | None = None,
        mcp_port: int = 9400,
        reach: ReachStore | None = None,
        health: Health | None = None,
        integrity: dict[Path, str] | None = None,
        backup_dir: Path | None = None,
        warm_models: bool = False,
    ) -> None:
        self.config = config
        self.runtime = runtime
        # The harness MCP entries each process gets point here.
        runtime.builder.mcp_port = mcp_port
        runtime.on_unprompted = self.post_unprompted
        runtime.showing_own_turn = self.showing_turn
        # Schedules and what fired, in the store, by agent name.
        self.schedule_store = schedule_store or ScheduleStore(runtime.store)
        self.firing_history = firing_history or FiringHistory(runtime.store)
        self.mcp_port = mcp_port
        # Every background loop reports here; failures reach the user through ``alert``.
        self.alerts = alert_mode()
        self.health = health or Health(
            self.alert if self.alerts != "off" else None,
            instance=os.environ.get("CLAUB_INSTANCE") or "claub",
        )
        runtime.health = self.health
        # The host-side bridges' health probes, and the browser leases freed at the bridge.
        self.bridges = BridgeLinks(self.health)
        self.browser = BrowserLeases()
        runtime.on_released = self.browser.release
        # The startup check's result per SQLite file (``integrity.check_databases``), reported at start.
        self.integrity = integrity
        # Daily backups to *backup_dir* (CLAUB_BACKUP_DIR; None turns them off), each followed by the notes' commit.
        self.daily_backup = DailyBackup(layout=runtime.layout, config=config, health=self.health, backup_dir=backup_dir)
        self._backup_task: asyncio.Task | None = None
        # Wall and monotonic time of start(), for /status.
        self._started_at: float | None = None
        self._started_mono: float | None = None
        # Agents' messages and reminders to the user; without the app (no *reach* store) only its settings defaults.
        self.reach_engine = ReachEngine(self, reach)
        runtime.models.model_efforts = self.reach_engine.model_efforts
        # The one-shot calls' model (thread titles, the message router): CLAUB_SMALL_MODEL,
        # else the fallback provider's (Claude Code's ``haiku`` alias, its newest Haiku).
        self.small_model = validate_model(os.environ.get("CLAUB_SMALL_MODEL") or FALLBACK.triage_model)
        if problem := refusal(self.small_model, config.providers):
            raise ValueError(f"CLAUB_SMALL_MODEL: {problem}")

        self._connectors: list[Connector] = []
        self._started = False
        self._shutting_down = False
        self._stopping: asyncio.Task[None] | None = None
        self._scheduler: Scheduler | None = None
        self._continuations: ContinuationLane | None = None
        self._restart_wakes: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._idle_reaper_task: asyncio.Task | None = None
        self._idle_compaction_task: asyncio.Task | None = None
        self._idle_compactions: set[asyncio.Task] = set()
        self._mcp_server_task: asyncio.Task | None = None
        self._heartbeat_tasks: dict[str, asyncio.Task] = {}
        # Keeps ``_heartbeat_tasks`` in line with the open top-level topics.
        self._heartbeat_follower: asyncio.Task | None = None
        # Voice calls: the one call slot, Discord's and the app's.
        self.voice = VoiceCalls(self)
        # Schedule firings, heartbeat wakes, memory tidy-ups, continuations and restart wakes.
        self.scheduled_turns = ScheduledTurns(self)
        # Background subagents the agents start, and their handbacks (``subagents``).
        self.subagents = Subagents(self)
        self._reach_task: asyncio.Task | None = None
        self._link_task: asyncio.Task | None = None
        self._warm_models = warm_models
        self._models_task: asyncio.Task | None = None
        # Secrets agents' tools ask the user for (``secret_requests``), with the app: set at start.
        self.secrets: SecretRequests | None = None
        # The proxy to the instance's own model server (``local_llm``), served on the embedded server.
        self.local_llm = LocalModelProxy(lambda: self.config.local_models, self._harness_token, self._local_status)

    def small_model_for(self, agent: str | None = None, conv: str | None = None) -> str | None:
        """One-shot model for *agent* / *conv*: a conversation on a provider with its own one-shot model (``agy``'s
        fast Gemini model) uses that one when available."""
        if agent is None:
            return self.small_model
        return triage_model_for(self.small_model, backend_of(self.runtime.models.effective_model(agent, conv)),
                                self.config.providers)

    # --- Connector ---

    def attach(self, connector: Connector) -> None:
        """Add a connector the user is reached through (``home`` says which one is home)."""
        self._connectors.append(connector)

    @property
    def home(self) -> Connector:
        """Where notices go, and conversations the core starts while no connector is ready for outreach.

        The connector that ``serves_as_home`` (Discord) on an instance that has it, else the first attached (the app,
        the one connector there).
        """
        if not self._connectors:
            raise RuntimeError("No connector is attached: an instance needs Discord, the app, or both")
        return next((c for c in self._connectors if c.serves_as_home), self._connectors[0])

    def owner(self, conversation_id: str) -> Connector:
        """The attached connector that hosts *conversation_id* (it has a link there); KeyError when none does."""
        linked = self.runtime.store.conversations.links(conversation_id)
        for connector in self._connectors:
            if connector.name in linked:
                return connector
        raise KeyError(conversation_id)

    def owns(self, connector: Connector, conversation_id: str) -> bool:
        """Whether *connector* hosts *conversation_id*."""
        return self.runtime.store.conversations.external_id(conversation_id, connector.name) is not None

    @property
    def outreach(self) -> Connector:
        """Where a conversation the core starts itself goes: a connector ready for outreach, else ``home``."""
        return next((c for c in self._connectors if c.outreach_ready()), self.home)

    def voice_channel_connector(self) -> Connector | None:
        """The attached connector whose calls happen in a voice channel (``has_voice_channel``), if any."""
        return next((c for c in self._connectors if c.has_voice_channel), None)

    def ringing_connector(self) -> Connector | None:
        """The attached connector whose calls ring the user (``rings_user``), if any."""
        return next((c for c in self._connectors if c.rings_user), None)

    @property
    def default_agent(self) -> str:
        """Where Claub's own notices go: ``main`` if it exists, else the first agent."""
        agents = self.runtime.labels()
        return "main" if "main" in agents or not agents else agents[0]

    async def connectors_ready(self) -> None:
        """Wait until each connector that connects (Discord) has, at most ``ALERT_CONNECT_WAIT_S`` each."""
        for connector in self._connectors:
            try:
                await asyncio.wait_for(connector.wait_until_connected(), ALERT_CONNECT_WAIT_S)
            except TimeoutError:
                log.warning("%s is not connected after %ss; going on", connector.name, ALERT_CONNECT_WAIT_S)

    # --- Lifecycle ---

    async def start(self) -> None:
        """Start the scheduler, the runtime's loops, the servers and the heartbeats.

        Runs once: a second scheduler, supervisor or MCP server would fire
        schedules twice and fail to bind the port.
        """
        if self._started:
            raise RuntimeError("ClaubCore is already started")
        self.home  # raises when no connector is attached
        self._started = True
        self._started_at, self._started_mono = time.time(), time.monotonic()
        show_secret = next((c.show_secret for c in self._connectors if c.show_secret is not None), None)
        if show_secret is not None:
            self.secrets = SecretRequests(self.runtime.store, show_secret)
            if stale := self.secrets.cancel_stale():
                log.info("Cancelled %d secret request(s) left pending by the last stop", stale)
        if self.integrity is not None:
            problems = integrity_summary(self.integrity)
            if problems:
                self.health.fail("integrity", problems)
            else:
                self.health.ok("integrity")
        interrupted = self.runtime.store.turns.interrupt_open(time.time())
        if interrupted:
            log.warning("Ended %d turn(s) left open by the last stop as interrupted", interrupted)
        # Background tasks ended with the last stop: their conversations are woken below, once the connectors can post.
        # One with a continuation from before this start gets that instead: it expected the restart.
        # A subagent's own tasks are left for its parent's wake, which lists the subagent itself.
        cut_off = [(conv, tasks) for conv, tasks in self.runtime.store.conversations.with_background()
                   if not self._is_subagent(conv, clear=True)
                   and ((c := self.runtime.store.continuations.pending(conv)) is None
                        or c.created_at >= self._started_at)]
        if interrupted_subagents := self.subagents.interrupted_by_restart():
            log.warning("The last stop interrupted %d subagent(s): %s", len(interrupted_subagents),
                        ", ".join(interrupted_subagents))
        # Queued and running turns lived in memory; none survived the stop.
        self.runtime.store.conversations.reset_states()
        if self.config.schedules_enabled:
            self._scheduler = Scheduler(
                self.schedule_store,
                self.scheduled_turns.handle_scheduled,
                valid_agents=self.runtime.known,
                history=self.firing_history,
                health=self.health,
                report_missed=self._report_missed,
                report_agents=self._agents_without_heartbeat,
                quiet=self.config.quiet_hours,
            )
            self._scheduler.start()
            # Rows set before this start fire once the connectors can post; later ones at their deadline.
            self._continuations = ContinuationLane(
                self.runtime.store, self.scheduled_turns.handle_continuation, started_at=self._started_at, health=self.health,
                ready=self.connectors_ready,
            )
            self._continuations.start()
            self.runtime.on_limited = self.continue_after_limit
        else:
            log.info("Schedules and reminders are off (schedules.enabled: false)")
        if cut_off:
            self._restart_wakes = asyncio.create_task(
                self.scheduled_turns.wake_cut_off(cut_off, started_at=self._started_at))
        # Each loop reports a failed pass and goes on; one that still ends with an error is reported too.
        self._supervisor_task = asyncio.create_task(self.runtime.supervise(self._on_agent_death))
        self._supervisor_task.add_done_callback(partial(self._report_stopped, "supervisor"))
        self._idle_reaper_task = asyncio.create_task(self.runtime.reap_idle())
        self._idle_reaper_task.add_done_callback(partial(self._report_stopped, "idle_reaper"))
        self._idle_compaction_task = asyncio.create_task(self._compact_idle_conversations())
        self._idle_compaction_task.add_done_callback(partial(self._report_stopped, "idle_compactor"))
        self._mcp_server_task = asyncio.create_task(self._start_mcp_server())
        self._mcp_server_task.add_done_callback(partial(self._report_stopped, "mcp_server"))
        self._link_task = asyncio.create_task(self.bridges.probe_links())
        if self._warm_models:
            from claude_assistant import model_catalog  # noqa: PLC0415

            self._models_task = asyncio.create_task(model_catalog.refresh_forever(providers=self.config.providers))
        if self.daily_backup.backup_dir is not None:
            self._backup_task = asyncio.create_task(self.daily_backup.back_up_daily())
        if self.reach_engine.store is not None and self.config.schedules_enabled:
            self._reach_task = asyncio.create_task(self.reach_engine.escalate_reminders())

        self._index_notes()
        self._follow_heartbeats()
        self._heartbeat_follower = asyncio.create_task(self._follow_topics())
        self._heartbeat_follower.add_done_callback(partial(self._report_stopped, "heartbeats"))

    def _agents_without_heartbeat(self) -> list[str]:
        """The open top-level topics whose heartbeat is off: the scheduler tells them of missed one-shots."""
        return [n for n in self.runtime.labels() if not self.runtime.heartbeat_config(n).enabled]

    def _follow_heartbeats(self) -> None:
        """One heartbeat loop per open top-level topic with its heartbeat on: start the missing ones (a topic made,
        reopened or given a heartbeat while Claub runs) and stop the ones no longer wanted (closed, or turned off)."""
        wanted = {name: hb for name in self.runtime.labels() if (hb := self.runtime.heartbeat_config(name)).enabled}
        for name in [n for n in self._heartbeat_tasks if n not in wanted or self._heartbeat_tasks[n].done()]:
            task = self._heartbeat_tasks.pop(name)
            if not task.done():
                log.info("Stopping the heartbeat loop of %s", name)
                task.cancel()
        started = [name for name in wanted if name not in self._heartbeat_tasks]
        for name in started:
            self._heartbeat_tasks[name] = asyncio.create_task(self._heartbeat_loop(name, wanted[name]).run())
        if started:
            log.info("Started %d heartbeat loop(s): %s", len(started), ", ".join(started))

    def _heartbeat_loop(self, name: str, hb: HeartbeatConfig) -> HeartbeatLoop:
        return HeartbeatLoop(
            agent_name=name,
            median_minutes=hb.median_minutes,
            store=self.schedule_store,
            history=self.firing_history,
            escalate=self.scheduled_turns.handle_heartbeat_escalation,
            archive=self.runtime.archives.get(name),
            tidy=self.scheduled_turns.handle_memory_tidy,
            quiet=self.config.quiet_hours,
            health=self.health,
            schedules=self.config.schedules_enabled,
        )

    async def _follow_topics(self) -> None:
        """Every ``TOPICS_FOLLOW_S``, bring the heartbeat loops in line with the top-level topics (``_follow_heartbeats``);
        topics change from the app, the agents' topics server and the admin CLI alike. A failed pass is reported."""
        try:
            while True:
                await asyncio.sleep(TOPICS_FOLLOW_S)
                try:
                    self._follow_heartbeats()
                except Exception as exc:
                    log.exception("Following the topics' heartbeats failed")
                    self.health.fail("heartbeats", f"{type(exc).__name__}: {exc}")
                else:
                    self.health.ok("heartbeats")
        except asyncio.CancelledError:
            return

    def _index_notes(self) -> None:
        """Bring each agent's notes index up to date with its ``memory/`` files.

        The index is only that (``store.notes``): a new database builds it
        here from the files, and memory search keeps it current after. A
        failure leaves that agent's search to build it on first use.
        """
        try:
            self.runtime.archives.sync_notes(self.runtime.layout, self.runtime.labels())
        except Exception:
            log.exception("Could not index the notes")

    async def run(self) -> None:
        """Start, run every connector until ``home`` stops, then shut down and close them."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._stop)
        others: list[asyncio.Task[None]] = []
        try:
            await self.start()
            home = self.home
            for connector in (c for c in self._connectors if c is not home):
                task = asyncio.create_task(connector.run())
                task.add_done_callback(partial(self._log_connector_failure, connector.name))
                task.add_done_callback(partial(self._report_stopped, f"connector:{connector.name}"))
                others.append(task)
            await home.run()
        finally:
            # Shielded so the stop finishes even if run() itself is cancelled.
            # The other connectors keep running until then, so a live call's
            # debrief can still be posted through them.
            await asyncio.shield(self._stop())
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)

    def _stop(self) -> asyncio.Task[None]:
        """The one task that shuts down, then closes the connectors, ending their ``run``.

        In this order so a live call's debrief is posted while the connectors
        can still post it. Every caller (each signal, and ``run`` when the
        home connector stops) gets the same task, so a second signal cannot close
        the connectors while the first shutdown is still handing off a call.
        """
        if self._stopping is None:
            self._stopping = asyncio.create_task(self._shutdown_then_close())
            self._stopping.add_done_callback(self._log_stop_failure)
        return self._stopping

    async def _shutdown_then_close(self) -> None:
        await self.shutdown()
        # Every connector is closed even if one fails; the first failure is raised.
        results = await asyncio.gather(
            *(connector.close() for connector in self._connectors), return_exceptions=True,
        )
        # Last: the connectors may still record links and titles while they close.
        self.runtime.store.close()
        for result in results:
            if isinstance(result, BaseException):
                raise result

    @staticmethod
    def _log_connector_failure(name: str, task: asyncio.Task[None]) -> None:
        """Log a connector other than ``home`` whose ``run`` failed; Claub keeps running on the others."""
        if not task.cancelled() and task.exception() is not None:
            log.error("Connector %s stopped", name, exc_info=task.exception())

    def _report_stopped(self, subsystem: str, task: asyncio.Task) -> None:
        """A server or connector task that ended with an error is a failure of *subsystem*."""
        if task.cancelled():
            return
        exc = task.exception()  # retrieved even at shutdown, so it is never "never retrieved"
        if exc is not None and not self._shutting_down:
            self.health.fail(subsystem, f"stopped: {type(exc).__name__}: {exc}")

    @staticmethod
    def _log_stop_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("Shutdown failed", exc_info=task.exception())

    async def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("Shutting down...")
        await self.local_llm.close()
        await self.voice.shutdown()
        if self._supervisor_task:
            self._supervisor_task.cancel()
        if self._idle_reaper_task:
            self._idle_reaper_task.cancel()
        if self._idle_compaction_task:
            self._idle_compaction_task.cancel()
        for task in self._idle_compactions:
            task.cancel()
        if self._mcp_server_task:
            self._mcp_server_task.cancel()
        if self._reach_task:
            self._reach_task.cancel()
        if self._link_task:
            self._link_task.cancel()
        if self._models_task:
            self._models_task.cancel()
        from claude_assistant import model_catalog  # noqa: PLC0415

        model_catalog.cancel_background_refresh()
        if self._backup_task:
            self._backup_task.cancel()
        self.browser.cancel()
        if self._heartbeat_follower is not None:
            self._heartbeat_follower.cancel()
        for task in self._heartbeat_tasks.values():
            task.cancel()
        if self._scheduler is not None:
            self._scheduler.stop()
        if self._continuations is not None:
            self._continuations.stop()
        if self._restart_wakes is not None:
            self._restart_wakes.cancel()
        await self.subagents.close()
        await self.runtime.stop_all()
        self.runtime.archives.close()
        self.health.close()

    # --- Agent process lifecycle ---

    async def _on_agent_death(self, agent: str, conv: str) -> None:
        """Tell conversation *conv* its process died, so the user knows a message there restarts it.

        A conversation no connector shows (a schedule firing that never
        posted) is only logged.
        """
        if self._is_subagent(conv):
            log.warning("The process of %s's subagent %s died; its next turn starts it again", agent, conv)
            return
        try:
            connector = self.owner(conv)
        except KeyError:
            log.warning("The process of %s's conversation %s died; it has no connector to tell", agent, conv)
            return
        if not await connector.note(agent, conv, Notice("note", AGENT_DIED.format(name=agent))):
            log.warning("Could not report the death of %s's process in %s", agent, conv)

    def _is_subagent(self, conv: str, *, clear: bool = False) -> bool:
        """Whether *conv* is a subagent (``subagents``); with *clear*, its stored background entries go."""
        conversation = self.runtime.store.conversations.get(conv)
        if conversation is None or conversation.parent_id is None:
            return False
        if clear:
            self.runtime.store.conversations.set_background(conv, [])
        return True

    async def _compact_idle_conversations(self) -> None:
        """Compact large conversations shortly before their prompt cache expires. A pass that fails is logged and
        reported (``idle_compactor``); the next one runs as usual."""
        try:
            while True:
                await asyncio.sleep(60)
                try:
                    for conv, idle in self.runtime.due_idle_compactions(time.monotonic()):
                        task = asyncio.create_task(self._compact_and_note(conv, idle))
                        self._idle_compactions.add(task)
                        task.add_done_callback(self._idle_compactions.discard)
                except Exception as exc:
                    log.exception("The idle compaction pass failed")
                    self.health.fail("idle_compactor", f"{type(exc).__name__}: {exc}")
                else:
                    self.health.ok("idle_compactor")
        except asyncio.CancelledError:
            log.info("Idle compaction cancelled")
            return

    async def _compact_and_note(self, conv: str, idle: IdleConversation) -> None:
        """Compact *conv* and note it in passing where it is shown, so a drop in context has a cause.

        A conversation whose thread is gone, or that no connector owns, is
        not compacted: nobody would come back to it.
        """
        try:
            connector = self.owner(conv)
        except KeyError:
            return
        if not await connector.has_conversation(idle.agent, conv):
            return
        compacted = await self.runtime.compact_idle(conv, idle)
        if compacted is None:
            return
        if not await connector.note(idle.agent, conv, Notice("compaction", compacted.text, passing=True)):
            log.warning("Could not note the idle compaction in conversation %s", conv)

    # --- Conversation turns ---

    async def run_conversation_turn(
        self, agent: str, conv: str, content: str, *, kind: str,
        said: str | None = None, steerable: bool, label: str | None = None,
        on_event: OnEvent | None = None, clear_count: int | None = None,
        on_steer: Callable[[bool], None] | None = None,
        on_start: Callable[[], None] | None = None,
        record_user: bool = True,
        on_turn: Callable[[int | None], None] | None = None,
        source: str | None = None,
    ) -> TurnOutcome:
        """Run *content* in conversation *conv* and decide how the turn ended.

        The policy lives here so every connector ends turns the same way and
        only renders the outcome. A ``steerable`` turn first tries to steer
        into the conversation's running turn. A turn queued before a /clear of
        *conv* is dropped. *label* names the request in logs and in the
        stalled notice ("message from Bookworm"); chat messages have none.

        A connector that does work before calling (downloading attachments)
        passes the *clear_count* it read when the message arrived, so a
        /clear during that work still drops the message.

        ``on_steer`` is told at once whether the message joined the running
        turn, before a turn of its own waits for the agent: a connector that
        answers the sender right away (the app's 202) reports it from there.
        ``on_start`` is called when a turn of its own gets the agent.

        A connector that stored the user's message itself, shown and said
        in one row, passes ``record_user=False``. The outcome's
        ``message_id`` is the agent's reply as recorded, for the connector
        to add what it shows to (``Messages.show``). ``on_turn`` gets the
        turn's id when it is logged (not for a message that steered).

        ``on_event`` gets the turn's events as they happen (``turn_events``),
        so the connector shows its activity and narration as it runs; the
        outcome then holds only the reply, the text after the last tool call.
        """
        if clear_count is None:
            clear_count = self.runtime.clear_count(conv)
        steered = steerable and await self.runtime.steer(
            agent, conv, content, kind=kind, said=said, record=record_user,
        )
        if on_steer is not None:
            on_steer(steered)
        if steered:
            if label is not None:
                log.info("Steered %s into the running turn for %s", label, agent)
            return TurnOutcome(status="steered")
        # Only passed when set, so runtimes stubbed without it keep working.
        started = {"on_start": on_start} if on_start is not None else {}
        if on_turn is not None:
            started["on_turn"] = on_turn
        if source is not None:
            started["source"] = source  # where its message was written (``AgentRuntime.run_turn``)
        replies: list[int] = []
        try:
            result = await self.runtime.run_turn(
                agent, content, steerable=steerable, clear_count=clear_count,
                conv=conv, kind=kind, said=said,
                on_event=on_event, **started,
                record_user=record_user, on_reply=replies.append,
            )
        except Cleared:
            log.info("Dropped %s %s queued before /clear", agent, label or "message")
            return TurnOutcome(status="dropped")
        except AuthenticationError as exc:
            log.error("Backend %s authentication failed for %s", exc.backend, agent)
            return TurnOutcome(status="failed", text=authentication_message(exc.backend))
        except RuntimeError as e:
            if label is not None:
                log.exception("%s for %s failed after restart-and-retry", label, agent)
                return TurnOutcome(status="failed", text=f"Agent stalled on the {label}: {e}")
            log.exception("Agent %s failed after restart-and-retry", agent)
            return TurnOutcome(status="failed", text=f"Agent stalled: {e}")
        text, files = extract_files(result.reply, self.runtime.layout.agent_file_roots(agent))
        return TurnOutcome(
            status="replied", text=text, files=tuple(files), raw=result.reply, message_id=replies[-1] if replies else None,
        )

    async def _report_missed(self, agent: str, missed: list) -> None:
        """Tell an agent's user (its channel) which one-shots never fired; it has no heartbeat to be told at."""
        await self.notify(agent, missed_one_shots_text(missed, for_user=True))

    async def notify(self, agent: str, text: str, *, failure: bool = True) -> None:
        """Post *text* where the user reaches *agent*, outside any conversation (``home``); ``failure=False`` for
        news that is not a failure (``Connector.notify``)."""
        await self.home.notify(agent, text, failure=failure)

    async def alert(self, text: str) -> None:
        """Tell the user something about Claub itself (a health notice), from the default agent.

        It goes to every connector (``Connector.alert``): to the app as a
        notice when the instance has it (in the agent's latest app
        conversation; none is created; pushed outside quiet hours), and to
        the agent's Discord channel when the instance has Discord, unless
        ``CLAUB_ALERTS`` names one connector (``app``), which alone gets it.
        A failure in one connector is logged and the others still get it.
        """
        if self.alerts == "off":
            return
        agent = self.default_agent
        await asyncio.gather(*(self._alert_via(connector, agent, text) for connector in self._connectors
                               if self.alerts in ("all", connector.name)))

    async def _alert_via(self, connector: Connector, agent: str, text: str) -> None:
        # A notice from startup (the integrity check) comes before a connector that connects (Discord) has, when
        # its channels do not resolve yet.
        try:
            await asyncio.wait_for(connector.wait_until_connected(), ALERT_CONNECT_WAIT_S)
        except TimeoutError:
            log.warning("%s is not connected after %ss; sending the notice anyway",
                        connector.name, ALERT_CONNECT_WAIT_S)
        except Exception:
            log.exception("Waiting for %s to connect failed; sending the notice anyway", connector.name)
        try:
            await connector.alert(agent, text)
        except Exception:
            log.exception("Could not show the notice %r in %s", text, connector.name)

    # --- Status ---

    def status(self) -> dict:
        """What ``GET /status`` shows, from state already in memory: it never waits or does I/O.

        Each part is built on its own, so one that fails shows its error and
        the rest still answer.
        """
        def iso(ts: float | None) -> str | None:
            return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")

        def part(build):
            try:
                return build()
            except Exception as exc:
                log.exception("Could not build part of the status")
                return {"error": f"{type(exc).__name__}: {exc}"}

        def connectors() -> dict:
            out = {}
            for connector in self._connectors:
                connected = getattr(connector, "connected", None)
                out[connector.name] = bool(connected()) if connected is not None else None
            return out

        def processes() -> list:
            now, mono = time.time(), time.monotonic()
            return [
                {
                    "agent": live.agent,
                    "conversation": live.conversation,
                    "busy": live.busy,
                    # Its live background tasks: they keep it from the reaper, and deploy.sh waits for them as for a turn.
                    "background": live.background,
                    # The turn's start while busy, else when the last turn ended.
                    "since": iso(now - (mono - live.since)),
                }
                for live in self.runtime.live()
            ]

        def schedules() -> dict:
            jobs = self._scheduler.get_jobs() if self._scheduler is not None else []
            runs = [job.next_fire_at for job in jobs]
            return {
                "count": len(jobs),
                "next_run": datetime.fromtimestamp(min(runs)).astimezone().isoformat(timespec="seconds") if runs else None,
                "by_state": self.runtime.store.schedules.counts_by_state(),
                "continuations_pending": self.runtime.store.continuations.count_pending(),
            }

        def db() -> dict:
            store = self.runtime.store
            files = [store.path, store.path.with_name(store.path.name + "-wal")]
            return {
                "schema_version": store.db.schema_version,
                "size_bytes": sum(f.stat().st_size for f in files if f.exists()),
            }

        running = part(processes)
        return {
            "instance": self.health.instance,
            "version": os.environ.get("CLAUB_VERSION") or None,
            "started_at": iso(self._started_at),
            "uptime_s": None if self._started_mono is None else round(time.monotonic() - self._started_mono),
            "connectors": part(connectors),
            "processes": running,
            "turns_running": sum(p["busy"] for p in running) if isinstance(running, list) else None,
            "turns_queued": part(self.runtime.queued),
            "max_processes": self.runtime.max_processes,
            "schedules": part(schedules),
            "db": part(db),
            "backup": "disabled" if self.daily_backup.backup_dir is None else {
                "last": self.daily_backup.last_backup, "dir": str(self.daily_backup.backup_dir),
            },
            "alerts": self.alerts,
            "health": part(self.health.snapshot),
        }

    # --- Servers ---

    def _build_mcp_app(self):
        """The local MCP app: schedules, voice tools, memory, and ``reach`` when the app is enabled (schedules and
        reach only with ``schedules.enabled``)."""
        auth = self.runtime.builder.harness_auth
        schedules = self.config.schedules_enabled
        schedules_mcp = create_mcp_server(
            self.schedule_store,
            self._scheduler,
            notify=self.notify,
            history=self.firing_history,
            quiet=self.config.quiet_hours,
            auth=auth,
            continuations=self._continuations,
        ) if schedules else None
        # With a connector that has a voice channel, the voice tools exist when one is configured; without one, when
        # a connector can ring the user.
        channel = self.voice_channel_connector() is not None
        voice = bool(self.config.voice_channel_id) if channel else self.ringing_connector() is not None
        calls = self.voice
        voice_mcp = create_voice_server(
            self.runtime.known, calls.start_voice if voice else None, calls.voice_request if voice else None,
            calls.text_self_status if voice else None, phone=not channel, auth=auth)
        memory_mcp = create_memory_server(self.runtime.archives, self.runtime.layout, self.runtime.known, auth=auth)
        # Without the app there is no phone to reach, so agents never get the tools.
        reach_mcp = create_reach_server(self, auth=auth) if self.config.app_enabled and schedules else None
        topics_mcp = create_topics_server(self.runtime, self.runtime.known, auth=auth)
        # Only where the app connector hosts pages (app.url): elsewhere agents never get the tools.
        pages = self.runtime.builder.pages
        pages_mcp = create_pages_server(pages, self.runtime.known, auth=auth) if pages is not None else None
        subagents_mcp = create_subagents_server(self.subagents, self.runtime.known, auth=auth)
        return combine_mcp_apps(
            schedules_mcp.http_app(path="/mcp") if schedules_mcp else None,
            voice_app=voice_mcp.http_app(path="/mcp"),
            memory_app=memory_mcp.http_app(path="/mcp"),
            reach_app=reach_mcp.http_app(path="/mcp") if reach_mcp else None,
            status=self.status,
            topics_app=topics_mcp.http_app(path="/mcp"),
            pages_app=pages_mcp.http_app(path="/mcp") if pages_mcp else None,
            subagents_app=subagents_mcp.http_app(path="/mcp"),
            auth=auth,
            secret=secret_endpoint(auth, self._agent_of_conversation,
                                   lambda: self.secrets.ask if self.secrets is not None else None),
            llm=self.local_llm.endpoint,
        )

    def _harness_token(self, conversation_id: str) -> str | None:
        agent = self._agent_of_conversation(conversation_id)
        return self.runtime.builder.harness_auth.token(agent, conversation_id) if agent else None

    def _local_status(self, conversation_id: str, status: dict | None) -> None:
        """What a local model's request in *conversation_id* waits on (``local_llm``), for its live turn."""
        for connector in self._connectors:
            live = getattr(connector, "live_turn", None)
            turn = live(conversation_id) if live is not None else None
            if turn is not None:
                turn.status(status)

    def _agent_of_conversation(self, conversation_id: str) -> str | None:
        conversation = self.runtime.store.conversations.get(conversation_id)
        return self.runtime.store.topics.agent_of(conversation.topic_id) if conversation is not None else None

    async def _start_mcp_server(self) -> None:
        app = self._build_mcp_app()
        log.info(
            "Starting MCP server on 127.0.0.1:%d (%svoice, memory, topics, subagents%s%s)",
            self.mcp_port, "schedules, " if self.config.schedules_enabled else "",
            ", reach" if self.config.app_enabled and self.config.schedules_enabled else "",
            ", pages" if self.runtime.builder.pages is not None else "",
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=self.mcp_port, log_level="warning"
            )
        )
        # Cancelled at shutdown (or a failed connector login); quiet, not a traceback.
        with contextlib.suppress(asyncio.CancelledError):
            try:
                await server.serve()
            except SystemExit:
                # uvicorn exits when the port will not bind; that must not end
                # the bot, only fail the task (see _report_stopped).
                raise RuntimeError(f"could not serve on 127.0.0.1:{self.mcp_port}") from None
            # uvicorn also returns on SIGTERM, just before the bot's own handler
            # starts the shutdown (which cancels this wait); otherwise it stopped.
            await asyncio.sleep(MCP_STOP_GRACE_S)
            if not self._shutting_down:
                raise RuntimeError(f"the MCP server on 127.0.0.1:{self.mcp_port} stopped serving")

    # --- Schedules ---

    def pause_schedule(self, schedule_id: str) -> bool:
        """Pause an active schedule by hand (``paused_by`` ``user``); whether it was active."""
        return self.runtime.store.schedules.pause(schedule_id, "user")

    def resume_schedule(self, schedule_id: str) -> bool:
        """Make a paused schedule active again, armed at its next time (a one-shot at its own, so a past one
        fires late or is missed, as after a stop); whether it was paused. KeyError when there is none."""
        store = self.runtime.store
        s = store.schedules.get(schedule_id)
        if s is None:
            raise KeyError(schedule_id)
        if s.state != "paused":
            return False
        now = time.time()
        fire_at = s.fire_at if s.one_shot else next_fire_ts(s.cron, now)
        resumed = store.schedules.resume(schedule_id, fire_at=fire_at, next_fire_at=fire_at)
        if resumed and self._scheduler is not None:
            armed = store.schedules.get(schedule_id)
            if armed is not None and not armed.one_shot:
                self._scheduler.arm(armed, now)  # with its jitter
            self._scheduler.wake()
        return resumed

    def continue_after_limit(self, conv: str, resets_at: float | None, now: float | None = None) -> float | None:
        """The usage limit stopped a turn in *conv*: a one-shot that resumes it after *resets_at* (``usage_limit``).

        Due a minute after the reset (``LIMIT_RETRY_S`` on when none is known), plus the scheduler's lognormal
        jitter; it replaces one set before for *conv*. Returns when it fires, or None with schedules off.
        """
        if self._scheduler is None:
            return None
        store = self.runtime.store
        conversation = store.conversations.get(conv)
        agent = store.topics.agent_of(conversation.topic_id) if conversation is not None else None
        if agent is None:
            return None
        now = time.time() if now is None else now
        fire_at = max(now + 60, (resets_at if resets_at is not None else now + LIMIT_RETRY_S) + 60)
        for old in store.schedules.resuming(conv):
            store.schedules.delete(old.id)
        at = datetime.fromtimestamp(fire_at, cron_zone())
        cron = f"{at.minute} {at.hour} {at.day} {at.month} *"
        s = store.schedules.create(
            conversation.topic_id, kind="once", cron=cron, fire_at=fire_at, prompt=RESUME_PROMPT,
            created_by=conv, conversation_id=conv, resumes=True, created_at=now,
        )
        self._scheduler.add_job(agent, s.id, cron, RESUME_PROMPT, one_shot=True)
        armed = store.schedules.get(s.id)
        due = armed.next_fire_at if armed is not None and armed.next_fire_at is not None else fire_at
        log.info("Schedule %s: the usage limit stopped a turn in %s; it resumes at %s",
                 s.id, conv, time.strftime("%Y-%m-%d %H:%M", time.localtime(due)))
        return due

    # --- Turns a process runs on its own ---

    @contextlib.asynccontextmanager
    async def showing_turn(self, agent: str, conv_id: str, turn_id: int | None):
        """Yield the event consumer that shows the turn *conv_id*'s process began on its own where the conversation
        is (its connector's ``showing_turn``); None when no connector shows it."""
        try:
            connector: Connector | None = self.owner(conv_id)
        except KeyError:
            connector = None
        if connector is None:
            yield None
            return
        async with connector.showing_turn(agent, conv_id, turn_id) as on_event:
            yield on_event

    async def post_unprompted(self, agent: str, conv_id: str, text: str, message_id: int | None) -> None:
        """Post the reply of a turn conversation *conv_id*'s process ran on its own (a message from another Claude
        Code session) there, unless [NO_POST]; a conversation no connector shows gets a place through ``outreach``."""
        if self.subagents.turn_ran_on_its_own(agent, conv_id, text):
            return  # handed back to its parent
        if "[NO_POST]" in text:
            log.info("Agent %s opted out of posting (a turn it ran on its own)", agent)
            return
        try:
            connector: Connector | None = self.owner(conv_id)
        except KeyError:
            connector = None
        if connector is None:
            await self.outreach.post_new_conversation(
                agent, conv_id, text, kind="schedule", title_source=text, message_id=message_id,
            )
        elif not await connector.post(agent, conv_id, text, message_id=message_id):
            log.error("Reply of a turn %s ran on its own not posted: conversation %s has no place in %s",
                      agent, conv_id, connector.name)
