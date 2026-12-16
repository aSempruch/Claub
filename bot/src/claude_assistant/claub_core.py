"""Claub's core: the flows it starts itself or receives from outside a connector.

Schedules, heartbeats, memory tidy-ups and voice calls run here, on the
agents' ``AgentRuntime``. Whatever they show the user goes through one of the
attached connectors (see ``connector``), and every flow names its route: a
conversation goes to its ``owner``, a conversation the core starts itself to
``outreach``, and notices to ``home``. An instance runs with Discord, with
the app, or with both; a voice-channel join needs Discord, and without it
``join_voice_channel`` rings the phone instead.

On an instance with the app, the core also runs the reach engine: agents'
``reach_user`` messages and reminders, the actions taken on them from the
phone, and the loop that escalates reminders nobody acted on (rules in
``reach``). A reminder's call step rings the phone (``start_app_call``);
app calls and Discord voice share the one call slot of ``join_voice``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import aiohttp
import uvicorn

from claude_assistant.agent_runtime import AGENT_DIED, AgentRuntime, Cleared
from claude_assistant.backends import backend_of
from claude_assistant.backup import BackupBusy, dated_directories, run_backup
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.config import AssistantConfig, HeartbeatConfig, resolve_voice_name, validate_model
from claude_assistant.connector import Connector, Notice, Request, TurnOutcome, VoiceCall
from claude_assistant.continuations import ContinuationLane, continuation_wake, restart_wake, restart_wake_prompt
from claude_assistant.cron_compat import zone as cron_zone
from claude_assistant.usage_limit import LIMIT_RETRY_S, RESUME_PROMPT
from claude_assistant.embedded_mcp import combine_mcp_apps, create_voice_server, secret_endpoint
from claude_assistant.file_sender import extract_files
from claude_assistant.firing_history import FiringHistory
from claude_assistant.health import Health
from claude_assistant.heartbeat import DEFAULT_TRIAGE_MODEL, HeartbeatLoop, missed_one_shots_text, triage_model_for
from claude_assistant.idle_compaction import IdleConversation
from claude_assistant.integrity import summary as integrity_summary
from claude_assistant.mcp_server import create_mcp_server
from claude_assistant.cron_compat import next_fire_ts
from claude_assistant.memory_server import create_memory_server
from claude_assistant.memory_tidy import tidy_prompt, tidy_since
from claude_assistant.reach import (
    CALL_ATTEMPTS, OPEN_STATES, Outcome, ReachStore, Reminder, Settings, Step, due, lowered, schedule_next,
)
from claude_assistant.reach_server import create_reach_server
from claude_assistant.topics_server import create_topics_server
from claude_assistant.pages_server import create_pages_server
from claude_assistant.turn_events import OnEvent
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.secret_requests import SecretRequests
from claude_assistant.instance_repo import commit_notes
from claude_assistant.attachments import prune_tmp
from claude_assistant.scheduler import Scheduler
from claude_assistant.store import Continuation
from claude_assistant.voice import CallNotAnswered, Declined, NoAnswer, VoiceSession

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
# The opening prompt of an agent's call about a reminder (the reach engine's call step).
REMINDER_CALL_PROMPT = "[You are calling the user about this reminder: {text}] Open by telling them why you called."
# Longest the escalation loop waits, under its lock, for a reminder's call to ring or be refused.
CALL_RING_WAIT_S = 15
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

# How often the escalation loop looks for due reminders.
REACH_INTERVAL_S = 30
# How often the heartbeat loops are brought in line with the open top-level topics (``_follow_topics``).
TOPICS_FOLLOW_S = 60
# Longest one reach push may take. Pushes run under _reach_lock, so a hung one
# would otherwise stall every phone action and the escalation loop with it.
REACH_PUSH_TIMEOUT_S = 10
REMINDER_ACTIONS = ("done", "skip", "snooze", "decline", "seen", "replied")
# A one-off message (``reminder: false``) still open this long after it was sent is closed.
ONE_OFF_KEEP_S = 86400

# How often the bridges' status routes are probed, how long one probe may
# take, and how many failures in a row count as down (the tunnel to the Mac
# recovers in seconds).
LINK_PROBE_INTERVAL_S = 300
LINK_PROBE_TIMEOUT_S = 5
LINK_PROBE_FAILURES = 2
# Each bridge's (subsystem, URL env, secret env, secret header); its GET /status
# answers with the caller's instance only.
LINKS = (
    ("browser_bridge", "CLAUB_BROWSER_BRIDGE_URL", "BROWSER_BRIDGE_SECRET", "X-Bridge-Secret"),
    ("exec_bridge", "EXEC_BRIDGE_URL", "EXEC_BRIDGE_SECRET", "X-Exec-Secret"),
)
# How long a returned MCP server waits for a shutdown to explain it.
MCP_STOP_GRACE_S = 1.0
# Longest a notice waits for Discord's first connection.
ALERT_CONNECT_WAIT_S = 120
# The daily backup runs at this hour, instance time, plus a random delay of up to BACKUP_JITTER_S.
BACKUP_HOUR = 4
BACKUP_JITTER_S = 1800

# Actions that close a reminder, and the state each leaves (also its outcome event).
_CLOSING_ACTIONS = {"done": "done", "skip": "skipped", "replied": "replied"}


ALERT_MODES = ("all", "app", "off")


def alert_mode() -> str:
    """``CLAUB_ALERTS``: ``all`` (default: the app when enabled, and Discord), ``app`` or ``off``."""
    mode = (os.environ.get("CLAUB_ALERTS") or "all").strip().lower()
    if mode not in ALERT_MODES:
        log.warning("CLAUB_ALERTS=%r is not one of %s; using all", mode, ", ".join(ALERT_MODES))
        return "all"
    return mode


def next_backup_delay(now: datetime, rng: random.Random = random, *, done_today: bool = False) -> float:
    """Seconds from *now* to the next ``BACKUP_HOUR`` o'clock plus a random delay of up to ``BACKUP_JITTER_S``.

    With a backup for today already there (*done_today*), that is tomorrow's,
    so a fresh jitter later than now cannot bring a second run the same morning.
    """
    at = now.replace(hour=BACKUP_HOUR, minute=0, second=0, microsecond=0)
    at += timedelta(seconds=rng.uniform(0, BACKUP_JITTER_S))
    if done_today or at <= now:
        at += timedelta(days=1)
    return (at - now).total_seconds()


class VoiceUnavailable(RuntimeError):
    """Calls and quick questions cannot run: the deployment names no voice server."""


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
        runtime.mcp_port = mcp_port
        runtime.on_released = self._release_browser
        runtime.on_unprompted = self.post_unprompted
        runtime.showing_own_turn = self.showing_turn
        runtime.model_efforts = self.model_efforts
        self._browser_releases: set[asyncio.Task] = set()
        # Calls being ended outside a turn (nobody was in the channel at the join).
        self._voice_ends: set[asyncio.Task] = set()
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
        # The startup check's result per SQLite file (``integrity.check_databases``), reported at start.
        self.integrity = integrity
        # Where daily backups go (CLAUB_BACKUP_DIR); None turns them off.
        self.backup_dir = backup_dir
        # Date of the newest complete backup, as its directory is named.
        self._last_backup: str | None = None
        self._backup_task: asyncio.Task | None = None
        # One backup at a time.
        self._backup_lock = asyncio.Lock()
        # Wall and monotonic time of start(), for /status.
        self._started_at: float | None = None
        self._started_mono: float | None = None
        # None on Discord-only instances: no reach engine.
        self.reach = reach
        # The one-shot calls' model (thread titles, the message router, heartbeat triage): CLAUB_HEARTBEAT_MODEL,
        # else Haiku.
        self.small_model = validate_model(os.environ.get("CLAUB_HEARTBEAT_MODEL") or DEFAULT_TRIAGE_MODEL)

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
        self._voice_session: VoiceSession | None = None
        # Calls that ended and are handing off (their voice copy writes the summary); the slot is free.
        self._voice_handoffs: dict[asyncio.Task, VoiceSession] = {}
        self._voice_lock = asyncio.Lock()
        self._voice_requests: set[asyncio.Task] = set()
        # Reminder calls the reach engine started; each runs until its call is up, over or refused.
        self._app_calls: set[asyncio.Task] = set()
        # Every read-then-write of reminders (reach_user, phone actions, the
        # escalation loop) runs under this, so an action and a due escalation
        # cannot interleave: whichever takes it first is seen by the other.
        self._reach_lock = asyncio.Lock()
        self._reach_task: asyncio.Task | None = None
        # Reminder deliveries that failed since the escalation loop last reported.
        self._reach_errors: list[str] = []
        self._link_task: asyncio.Task | None = None
        self._warm_models = warm_models
        self._models_task: asyncio.Task | None = None
        # Secrets agents' tools ask the user for (``secret_requests``), with the app: set at start.
        self.secrets: SecretRequests | None = None

    def small_model_for(self, agent: str | None = None, conv: str | None = None) -> str | None:
        """One-shot model for *agent* / *conv*: matches ``agy`` conversations to a fast Gemini model when available."""
        if agent is None:
            return self.small_model
        return triage_model_for(self.small_model, backend_of(self.runtime.effective_model(agent, conv)))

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

    @property
    def voice_session(self) -> VoiceSession | None:
        return self._voice_session

    @property
    def default_agent(self) -> str:
        """Where Claub's own notices go: ``main`` if it exists, else the first agent."""
        agents = self.runtime.labels()
        return "main" if "main" in agents or not agents else agents[0]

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
        cut_off = [(conv, tasks) for conv, tasks in self.runtime.store.conversations.with_background()
                   if (c := self.runtime.store.continuations.pending(conv)) is None or c.created_at >= self._started_at]
        # Queued and running turns lived in memory; none survived the stop.
        self.runtime.store.conversations.reset_states()
        if self.config.schedules_enabled:
            self._scheduler = Scheduler(
                self.schedule_store,
                self.handle_scheduled,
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
                self.runtime.store, self.handle_continuation, started_at=self._started_at, health=self.health,
                ready=self._connectors_ready,
            )
            self._continuations.start()
            self.runtime.on_limited = self.continue_after_limit
        else:
            log.info("Schedules and reminders are off (schedules.enabled: false)")
        if cut_off:
            self._restart_wakes = asyncio.create_task(self._wake_cut_off(cut_off))
        # Each loop reports a failed pass and goes on; one that still ends with an error is reported too.
        self._supervisor_task = asyncio.create_task(self.runtime.supervise(self._on_agent_death))
        self._supervisor_task.add_done_callback(partial(self._report_stopped, "supervisor"))
        self._idle_reaper_task = asyncio.create_task(self.runtime.reap_idle())
        self._idle_reaper_task.add_done_callback(partial(self._report_stopped, "idle_reaper"))
        self._idle_compaction_task = asyncio.create_task(self._compact_idle_conversations())
        self._idle_compaction_task.add_done_callback(partial(self._report_stopped, "idle_compactor"))
        self._mcp_server_task = asyncio.create_task(self._start_mcp_server())
        self._mcp_server_task.add_done_callback(partial(self._report_stopped, "mcp_server"))
        self._link_task = asyncio.create_task(self._probe_links())
        if self._warm_models:
            from claude_assistant import model_catalog  # noqa: PLC0415

            self._models_task = asyncio.create_task(model_catalog.refresh_forever())
        if self.backup_dir is not None:
            self._backup_task = asyncio.create_task(self._back_up_daily())
        if self.reach is not None and self.config.schedules_enabled:
            self._reach_task = asyncio.create_task(self._escalate_reminders())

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
        workspace = self.runtime.layout.agent_dir(name)
        workspace.mkdir(parents=True, exist_ok=True)
        return HeartbeatLoop(
            agent_name=name,
            median_minutes=hb.median_minutes,
            store=self.schedule_store,
            history=self.firing_history,
            workspace=workspace,
            escalate=self.handle_heartbeat_escalation,
            model=self.small_model,
            archive=self.runtime.archives.get(name),
            tidy=self.handle_memory_tidy,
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

    @staticmethod
    def _log_voice_request_failure(agent_name: str, task: asyncio.Task) -> None:
        """Retrieve a voice request's error, e.g. the call thread was deleted
        mid-call, so it is logged instead of lost as an unretrieved exception."""
        if not task.cancelled() and task.exception() is not None:
            log.error("Voice request for %s failed", agent_name, exc_info=task.exception())

    async def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("Shutting down...")
        if self._voice_session:
            await self.finish_voice(self._voice_session)
        await asyncio.gather(*self._voice_handoffs, return_exceptions=True)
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
        for task in self._browser_releases:
            task.cancel()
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
        await self.runtime.stop_all()
        self.runtime.archives.close()
        self.health.close()

    # --- Agent process lifecycle ---

    async def _on_agent_death(self, agent: str, conv: str) -> None:
        """Tell conversation *conv* its process died, so the user knows a message there restarts it.

        A conversation no connector shows (a schedule firing that never
        posted) is only logged.
        """
        try:
            connector = self.owner(conv)
        except KeyError:
            log.warning("The process of %s's conversation %s died; it has no connector to tell", agent, conv)
            return
        if not await connector.note(agent, conv, Notice("note", AGENT_DIED.format(name=agent))):
            log.warning("Could not report the death of %s's process in %s", agent, conv)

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
            return TurnOutcome(status="failed", text=self.runtime.authentication_message(exc.backend))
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

    async def notify(self, agent: str, text: str) -> None:
        """Post *text* where the user reaches *agent*, outside any conversation (``home``)."""
        await self.home.notify(agent, text)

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
        try:
            await connector.alert(agent, text)
        except Exception:
            log.exception("Could not show a notice in %s", connector.name)

    # --- Links to the bridges ---

    async def _probe_links(self) -> None:
        """Every ``LINK_PROBE_INTERVAL_S``, GET each configured bridge's ``/status`` with its secret.

        ``LINK_PROBE_FAILURES`` failures in a row are a failure of
        ``browser_bridge`` or ``exec_bridge``; a bridge whose URL is not set
        is not probed.
        """
        misses: dict[str, int] = {}
        try:
            while True:
                await asyncio.sleep(LINK_PROBE_INTERVAL_S)
                for subsystem, url_env, secret_env, header in LINKS:
                    url = (os.environ.get(url_env) or "").strip().rstrip("/")
                    if not url:
                        continue
                    error = await self._probe(f"{url}/status", {header: os.environ.get(secret_env, "")})
                    if error is None:
                        misses[subsystem] = 0
                        self.health.ok(subsystem)
                        continue
                    misses[subsystem] = misses.get(subsystem, 0) + 1
                    log.warning("%s probe failed (%d in a row): %s", subsystem, misses[subsystem], error)
                    if misses[subsystem] >= LINK_PROBE_FAILURES:
                        self.health.fail(subsystem, error)
        except asyncio.CancelledError:
            return

    def _release_browser(self, profile: str, conv: str) -> None:
        """Free *conv*'s lease on the browser *profile* (its topic's) at the bridge, in the background.

        Called when a turn ends and when a conversation's process stops. An
        instance without a browser bridge does nothing; a failed release is
        only logged, since the lease lapses on its own.
        """
        url = (os.environ.get("CLAUB_BROWSER_BRIDGE_URL") or "").strip().rstrip("/")
        secret = os.environ.get("BROWSER_BRIDGE_SECRET") or ""
        if not url or not secret:
            return
        task = asyncio.create_task(self._post_release(url, secret, profile, conv))
        self._browser_releases.add(task)
        task.add_done_callback(self._browser_releases.discard)

    @staticmethod
    async def _post_release(url: str, secret: str, profile: str, conv: str) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=LINK_PROBE_TIMEOUT_S)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{url}/release/{profile}",
                    headers={"X-Bridge-Secret": secret, "X-Claub-Conversation": conv},
                ) as resp:
                    if resp.status != 200:
                        log.warning("Releasing the browser %s for %s answered %s", profile, conv, resp.status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("Could not release the browser %s for %s: %s: %s", profile, conv, type(exc).__name__, exc)

    @staticmethod
    async def _probe(url: str, headers: dict[str, str]) -> str | None:
        """None when *url* answers 200 within ``LINK_PROBE_TIMEOUT_S``, else what went wrong."""
        try:
            timeout = aiohttp.ClientTimeout(total=LINK_PROBE_TIMEOUT_S)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status == 200:
                        return None
                    return f"GET /status answered {resp.status}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return f"GET /status failed: {type(exc).__name__}: {exc}".rstrip(": ")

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
            "backup": "disabled" if self.backup_dir is None else {
                "last": self._last_backup, "dir": str(self.backup_dir),
            },
            "alerts": self.alerts,
            "health": part(self.health.snapshot),
        }

    # --- Backups ---

    @property
    def data_dir(self) -> Path:
        return self.runtime.layout.data_dir

    async def _back_up_daily(self) -> None:
        """Back up once at start unless there is a backup from today or yesterday, then daily.

        The daily run is at ``BACKUP_HOUR`` instance time plus up to
        ``BACKUP_JITTER_S``. Each run is reported to ``backup``.
        """
        try:
            now = datetime.now().astimezone()
            backups = await asyncio.to_thread(dated_directories, self.backup_dir)
            self._last_backup = backups[0][1].name if backups else None
            recent = {(now - timedelta(days=n)).date() for n in (0, 1)}
            if not any(day in recent for day, _ in backups):
                await self.back_up()
                await self.commit_instance()
            while True:
                now = datetime.now().astimezone()
                backups = await asyncio.to_thread(dated_directories, self.backup_dir)
                done_today = any(day == now.date() for day, _ in backups)
                await asyncio.sleep(next_backup_delay(now, done_today=done_today))
                await self.back_up()
                await self.commit_instance()
        except asyncio.CancelledError:
            return

    async def back_up(self) -> None:
        """Run one backup in a thread; never raises, the outcome goes to ``backup``."""
        backup_dir = self.backup_dir
        if backup_dir is None:
            return
        try:
            async with self._backup_lock:
                result = await asyncio.to_thread(
                    run_backup, self.data_dir, backup_dir, now=datetime.now().astimezone(),
                )
        except BackupBusy as exc:
            # A backup by hand is running; not a failure, the next slot tries again.
            log.info("Backup skipped: %s", exc)
            return
        except Exception as exc:
            log.exception("Backup to %s failed", backup_dir)
            self.health.fail("backup", f"{type(exc).__name__}: {exc}")
            return
        if "." not in result.path.name:  # a dated backup, not one kept aside as .suspect
            self._last_backup = result.path.name
        if result.warning:
            self.health.fail("backup", result.warning)
        elif result.unchecked:
            self.health.fail("backup", "copied without a check (quick_check failed): " + ", ".join(result.unchecked))
        else:
            log.info("Backed up %s to %s", self.data_dir, result.path)
            self.health.ok("backup")

    async def commit_instance(self) -> None:
        """Commit the notes to the instance repository and prune ``workspace/tmp/``; never raises.

        The commit runs only on an instance that opted in (``nightly_commit: true``
        in claub.yaml); its outcome goes to ``repo_commit``. Elsewhere nothing
        is committed, refused or reported.
        """
        layout = self.runtime.layout
        try:
            await asyncio.to_thread(prune_tmp, layout.tmp_path)
        except Exception:
            log.exception("Could not prune %s", layout.tmp_path)
        if self.config.nightly_commit is not True or not (layout.home / ".git").is_dir():
            return
        try:
            await asyncio.to_thread(commit_notes, layout.home, layout, datetime.now().astimezone())
        except Exception as exc:
            log.exception("The nightly commit of %s failed", layout.home)
            self.health.fail("repo_commit", f"{type(exc).__name__}: {exc}")
            return
        self.health.ok("repo_commit")

    # --- Servers ---

    def _build_mcp_app(self):
        """The local MCP app: schedules, voice tools, memory, and ``reach`` when the app is enabled (schedules and
        reach only with ``schedules.enabled``)."""
        auth = self.runtime.harness_auth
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
        channel = self._voice_channel_connector() is not None
        voice = bool(self.config.voice_channel_id) if channel else self._ringing_connector() is not None
        voice_mcp = create_voice_server(
            self.runtime.known, self.start_voice if voice else None, self.voice_request if voice else None,
            self.text_self_status if voice else None, phone=not channel, auth=auth)
        memory_mcp = create_memory_server(self.runtime.archives, self.runtime.layout, self.runtime.known, auth=auth)
        # Without the app there is no phone to reach, so agents never get the tools.
        reach_mcp = create_reach_server(self, auth=auth) if self.config.app_enabled and schedules else None
        topics_mcp = create_topics_server(self.runtime, self.runtime.known, auth=auth)
        # Only where the app connector hosts pages (app.url): elsewhere agents never get the tools.
        pages = self.runtime.pages
        pages_mcp = create_pages_server(pages, self.runtime.known, auth=auth) if pages is not None else None
        return combine_mcp_apps(
            schedules_mcp.http_app(path="/mcp") if schedules_mcp else None,
            voice_app=voice_mcp.http_app(path="/mcp"),
            memory_app=memory_mcp.http_app(path="/mcp"),
            reach_app=reach_mcp.http_app(path="/mcp") if reach_mcp else None,
            status=self.status,
            topics_app=topics_mcp.http_app(path="/mcp"),
            pages_app=pages_mcp.http_app(path="/mcp") if pages_mcp else None,
            auth=auth,
            secret=secret_endpoint(auth, self._agent_of_conversation,
                                   lambda: self.secrets.ask if self.secrets is not None else None),
        )

    def _agent_of_conversation(self, conversation_id: str) -> str | None:
        conversation = self.runtime.store.conversations.get(conversation_id)
        return self.runtime.store.topics.agent_of(conversation.topic_id) if conversation is not None else None

    async def _start_mcp_server(self) -> None:
        app = self._build_mcp_app()
        log.info(
            "Starting MCP server on 127.0.0.1:%d (%svoice, memory, topics%s%s)",
            self.mcp_port, "schedules, " if self.config.schedules_enabled else "",
            ", reach" if self.config.app_enabled and self.config.schedules_enabled else "",
            ", pages" if self.runtime.pages is not None else "",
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

    # --- Voice calls ---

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
            self.config, self.runtime.settings_for(agent_name, conversation_id),
            os.environ.get("CLAUB_VOICE_NAME") or None)

    def _voice_channel_connector(self) -> Connector | None:
        """The attached connector whose calls happen in a voice channel (``has_voice_channel``), if any."""
        return next((c for c in self._connectors if c.has_voice_channel), None)

    def _ringing_connector(self) -> Connector | None:
        """The attached connector whose calls ring the user (``rings_user``), if any."""
        return next((c for c in self._connectors if c.rings_user), None)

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
        if self._voice_channel_connector() is not None:
            return await self.join_voice(agent_name, initial_prompt)
        ringer = self._ringing_connector()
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
            via = via or self._voice_channel_connector()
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
                call = prepared.conversation_id or self.runtime.new_conversation(agent_name, "voice")
                process = self.runtime.build_voice_process(agent_name, call)
                speech_url, voice = self.speech_server(agent_name, call)
                session = VoiceSession(
                    agent_name=agent_name,
                    endpoint=endpoint,
                    process=process,
                    speech_url=speech_url,
                    voice=voice,
                    report=partial(self.deliver_voice_handoff, conversation_id=prepared.conversation_id),
                    record=lambda role, text: self.runtime.record(agent_name, call, "voice", role, text),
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
            connector = self.owner(conversation_id) if conversation_id is not None else self.home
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
        if self.runtime.is_running(conv):
            live = None
            try:
                live = getattr(self.owner(conv), "live_turn", lambda _c: None)(conv)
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
        elif self.runtime.is_queued(conv):
            parts.append("Your text-channel self has a turn queued; it has not started yet.")
        else:
            parts.append("Your text-channel self is idle: no turn is running.")
        lines = [
            _status_line(m, agent_name) for m in self.runtime.store.messages.shown_in(conv)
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
        conv = conversation_id or self.runtime.new_conversation(agent_name, "voice")
        record = self._save_voice_debrief(agent_name, content)
        saved_note = (
            f" A copy of this debrief is saved in your workspace at {record.relative_to(self.runtime.layout.agent_dir(agent_name))}."
            if record else ""
        )

        replies: list[int] = []

        async def post(text: str) -> None:
            # The reply's recorded message (none when the turn failed or wrote nothing).
            message_id = replies[-1] if replies else None
            if conversation_id is not None:
                try:
                    owner = self.owner(conversation_id)
                except KeyError:
                    owner = None
                if owner is None or not await owner.post(agent_name, conversation_id, text, message_id=message_id):
                    log.error("Voice debrief for %s not posted: thread %s is gone", agent_name, conversation_id)
            else:
                await self.outreach.post_new_conversation(
                    agent_name, conv, text, kind="voice", title_source=content + "\n\n" + text,
                    message_id=message_id,
                )

        try:
            reply = (await self.runtime.run_turn(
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
        directory = self.runtime.layout.agent_dir(agent_name) / "voice-debriefs"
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

    # --- Reaching the user ---

    def _reach_store(self) -> ReachStore:
        if self.reach is None:
            raise RuntimeError("This instance has no reach engine (the app is not enabled)")
        return self.reach

    def _ceiling(self, settings, conversation_id: str, agent: str, now: float) -> Step:
        """The loudest step a message in *conversation_id* may be shown at now: its topic's ceiling, lowered
        in quiet hours."""
        topic = self.runtime.conversation_topic(agent, conversation_id)
        return lowered(self._reach_store().ceiling(topic.id, settings.default_ceiling), settings,
                       datetime.fromtimestamp(now, timezone.utc))

    async def reach_user(
        self, agent: str, message: str, *, step: Step, reminder: bool, top_step: Step | None,
        conversation: str | None = None,
    ) -> Reminder | None:
        """Send *message* from *agent* to the user at *step*; a ``reminder`` stays open and climbs.

        The message goes into the calling *conversation* when that one
        belongs to the outreach connector (the agent is talking with the user
        in the app), and otherwise opens a ``reminder`` conversation there.
        The first delivery is capped by the conversation's topic's ceiling now, and the
        reminder starts at that step, so it climbs from where the user
        actually saw it; ``top_step`` stays as asked, for when the ceiling
        rises. ``top_step`` defaults to *step* for a one-off message and to
        at least nag for a reminder.

        While no connector is ready for outreach (no device registered, or
        no push configured), the message is an ordinary post in ``home``
        (Discord), a connector without ``keeps_reminders``: nothing is
        stored and nothing escalates, so None is returned.

        An empty or whitespace-only *message* is a ValueError, and nothing
        is posted or stored.
        """
        if not message.strip():
            raise ValueError("message is empty")
        store = self._reach_store()
        if top_step is None:
            top_step = max(step, Step.NAG) if reminder else step
        if top_step < step:
            raise ValueError(f"top_step {top_step.label} is below step {step.label}")
        connector = self.outreach
        # Reserved now so the message carries its reminder's ID from the start.
        reminder_id = store.new_id()
        conversation_id = await self._post_reach_message(connector, agent, message, reminder_id, conversation)
        if not connector.keeps_reminders:  # an ordinary post: nothing is stored and nothing escalates
            log.info("reach_user for %s posted in %s; the app is not ready for outreach", agent, connector.name)
            return None
        if conversation_id is None:
            raise RuntimeError(f"Could not open a conversation for {agent} in {connector.name}")
        async with self._reach_lock:
            now = time.time()
            settings = store.settings()
            first = min(step, self._ceiling(settings, conversation_id, agent, now))
            r = store.create(agent, conversation_id, message, first, top_step, reminder, reminder_id=reminder_id)
            await self._deliver(connector, r, first, "delivered", now)
            schedule_next(r, settings, now)  # a call just used one of its attempts
            store.update(r)
        log.info(
            "Reached the user for %s: %s %s at %s (top %s)",
            agent, "reminder" if reminder else "message", r.id, first.label, top_step.label,
        )
        return r

    async def _post_reach_message(
        self, connector, agent: str, message: str, reminder_id: str, current: str | None,
    ) -> str | None:
        """Post *message* in conversation *current* when *connector* shows it, else in a new one."""
        if current is not None and self.owns(connector, current):
            if await connector.post(agent, current, message, reminder_id=reminder_id):
                return current
        # A new conversation in the calling conversation's topic (a child topic's reminder stays there).
        topic = self.runtime.conversation_topic(agent, current) if current is not None else None
        return await connector.post_new_conversation(
            agent, self.runtime.new_conversation(agent, "reminder", topic_id=topic.id if topic else None), message,
            kind="reminder", title_source=message, reminder_id=reminder_id,
        )

    async def _deliver(self, connector, r: Reminder, at: Step, event: str, now: float) -> None:
        """Show *r* at step *at* and record it; a call step rings. Runs under ``_reach_lock``.

        A failed push is logged, not raised: the reminder is stored and keeps
        its schedule, and the app lists it on its next sync.
        """
        r.outcomes.append(Outcome(at=now, event=event, step=at))
        r.last_delivered_step = at
        if at == Step.CALL:
            r.call_attempts += 1
        if connector is None:
            return
        try:
            if at == Step.CALL:
                await self._start_reminder_call(connector, r)
            else:
                await self._push(connector, r)
        except Exception as exc:
            log.exception("Could not deliver reminder %s for %s at %s", r.id, r.agent, at.label)
            self._reach_errors.append(f"delivering {r.id}: {type(exc).__name__}: {exc}")

    @staticmethod
    async def _push(connector, r: Reminder) -> None:
        """``deliver_reach``, given up after ``REACH_PUSH_TIMEOUT_S`` so it cannot hold ``_reach_lock``.

        A timeout is logged, not raised, like a failed push: the app lists
        the reminder on its next sync.
        """
        try:
            await asyncio.wait_for(connector.deliver_reach(r.agent, r), REACH_PUSH_TIMEOUT_S)
        except TimeoutError:
            log.warning(
                "Reach push for reminder %s (%s, state %s) timed out after %ss",
                r.id, r.agent, r.state, REACH_PUSH_TIMEOUT_S,
            )

    async def _start_reminder_call(self, connector, r: Reminder) -> None:
        """Ring the user for *r* (``start_app_call``); a call that cannot ring now is shown as a nag.

        Runs under ``_reach_lock``, so it waits only until the phone rings or
        the call is refused (the slot is taken, say by a Discord voice call),
        at most ``CALL_RING_WAIT_S``; the call itself runs in the background.
        Either way it counted as a call attempt.
        """
        ringing = asyncio.get_running_loop().create_future()

        def rang() -> None:
            if not ringing.done():
                ringing.set_result(None)

        task = asyncio.create_task(self.start_app_call(r.agent, r, on_ringing=rang))
        self._app_calls.add(task)
        task.add_done_callback(self._app_calls.discard)
        task.add_done_callback(partial(self._log_app_call_failure, r))
        await asyncio.wait({ringing, task}, timeout=CALL_RING_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
        if ringing.done():
            # Published at the call step for the app's list; the call push is the alert.
            await self._push(connector, r)
            return
        if not task.done():
            log.warning("The call for reminder %s did not ring within %ss", r.id, CALL_RING_WAIT_S)
            return
        reason = task.result() if task.exception() is None else type(task.exception()).__name__
        log.info("The call for reminder %s (%s) could not ring: %s; shown as a nag", r.id, r.agent, reason)
        r.last_delivered_step = Step.NAG
        await self._push(connector, r)

    @staticmethod
    def _log_app_call_failure(r: Reminder, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("The call for reminder %s (%s) failed", r.id, r.agent, exc_info=task.exception())

    async def start_app_call(
        self, agent: str, reminder: Reminder, *, on_ringing: Callable[[], None] | None = None,
    ) -> str:
        """Call the user's phone about *reminder*, as the agent; returns once the call is up, over or refused.

        The call goes through the reminder's connector (the app), which
        pushes ``type=call`` so the phone rings; *on_ringing* runs then. The
        voice copy writes its opening while the phone rings, as
        ``VoiceSession`` does before ``connect``, so the user hears it as
        they answer. The one call slot is checked first and refuses at once
        when taken. Not answered within ``ring_s``, the call is recorded
        ``unanswered`` (``due`` retries it once). Declined, it is a snooze
        (``reminder_action(decline)``) applied at once: the join races the
        call's ``declined`` future, and a decline that comes while the
        opening is still being written cancels the opening, which frees the
        slot for the next call. Answered, it is recorded ``seen`` and rings
        no more: the user has heard it, and the reminder stays open for
        them to close.
        """
        connector = self.owner(reminder.conversation_id)
        prepared: asyncio.Future[VoiceCall] = asyncio.get_running_loop().create_future()
        joined = False

        async def ring(call: VoiceCall) -> None:
            if not prepared.done():
                prepared.set_result(call)
            if call.ring is not None:
                await call.ring()
            if on_ringing is not None:
                on_ringing()

        def on_joined() -> None:
            nonlocal joined
            joined = True

        async def call() -> str:
            # Checked in the task, with no await before join_voice takes the slot.
            if self.voice_busy:
                return self.voice_in_use()
            return await self.join_voice(
                agent, REMINDER_CALL_PROMPT.format(text=reminder.text), via=connector,
                on_prepared=ring, on_joined=on_joined, conversation_id=reminder.conversation_id,
                reminder_id=reminder.id,
            )

        join = asyncio.create_task(call())
        try:
            await asyncio.wait({join, prepared}, return_when=asyncio.FIRST_COMPLETED)
            declined = prepared.result().declined if prepared.done() else None
            if declined is not None:
                await asyncio.wait({join, declined}, return_when=asyncio.FIRST_COMPLETED)
                if not join.done():
                    join.cancel()
                    await asyncio.gather(join, return_exceptions=True)
                    await self.reminder_action(reminder.id, "decline")
                    return "The call was declined."
            result = await join
        except NoAnswer:
            await self._record_call_outcome(reminder.id, "unanswered")
            return "The call was not answered."
        except Declined:
            await self.reminder_action(reminder.id, "decline")
            return "The call was declined."
        finally:
            if not join.done():  # this task itself was cancelled
                join.cancel()
        if joined:
            await self._record_call_outcome(reminder.id, "seen", answered=True)
        return result

    async def _record_call_outcome(self, reminder_id: str, event: str, *, answered: bool = False) -> None:
        """Record how a reminder's call went; an answered one uses up its calls."""
        store = self._reach_store()
        async with self._reach_lock:
            r = store.get(reminder_id)
            if r is None or r.state not in OPEN_STATES:
                return
            r.outcomes.append(Outcome(at=time.time(), event=event, step=Step.CALL))
            if answered and r.state == "open":
                r.call_attempts = max(r.call_attempts, CALL_ATTEMPTS)
                r.next_escalation_at = None
            store.update(r)
        log.info("Reminder %s call for %s: %s", reminder_id, r.agent, event)

    async def _withdraw(self, r: Reminder) -> None:
        """Tell the reminder's connector it was acted on, so every device drops it."""
        try:
            await self._push(self.owner(r.conversation_id), r)
        except Exception as exc:
            log.exception("Could not withdraw reminder %s for %s", r.id, r.agent)
            self._reach_errors.append(f"withdrawing {r.id}: {type(exc).__name__}: {exc}")

    async def reminder_action(self, reminder_id: str, action: str, seconds: float | None = None) -> Reminder:
        """Apply an action from the phone (or ``replied`` from the app connector) to a reminder.

        ``done``, ``skip`` and ``replied`` close it; ``snooze`` hides it for
        *seconds* (default ``snooze_s``); ``decline`` (a declined call) is a
        snooze for ``snooze_s``, recorded as declined; ``seen`` only records.
        A one-off message never comes back, so snoozing or declining it
        closes it as ``done`` (recorded as snoozed or declined) rather than
        leaving it snoozed forever, and seeing it closes it as ``done`` too:
        it was read, and nothing more is asked. That one is not withdrawn,
        since the device that saw it is showing it.
        Each records its outcome. A reminder already closed, say from another
        device, is returned unchanged. ``KeyError`` for an unknown reminder,
        ``ValueError`` for an unknown action or a snooze that is not positive.
        """
        store = self._reach_store()
        if action not in REMINDER_ACTIONS:
            raise ValueError(f"unknown reminder action {action!r}")
        async with self._reach_lock:
            r = store.get(reminder_id)
            if r is None:
                raise KeyError(reminder_id)
            if r.state not in OPEN_STATES:
                return r
            now = time.time()
            shown_at = r.last_delivered_step if r.last_delivered_step is not None else r.step
            if action == "seen":
                r.outcomes.append(Outcome(at=now, event="seen", step=shown_at))
                if not r.reminder:
                    r.state, r.next_escalation_at = "done", None
                return store.update(r)
            if action in _CLOSING_ACTIONS:
                r.state = event = _CLOSING_ACTIONS[action]
                r.snoozed_until = None
            else:
                snooze_s = store.settings().escalation.snooze_s
                length = seconds if action == "snooze" and seconds is not None else snooze_s
                if length <= 0:
                    raise ValueError(f"snooze seconds must be positive, got {length!r}")
                if r.reminder:
                    r.state, r.snoozed_until = "snoozed", now + length
                else:
                    r.state, r.snoozed_until = "done", None
                event = "snoozed" if action == "snooze" else "declined"
            r.next_escalation_at = None
            r.outcomes.append(Outcome(at=now, event=event, step=shown_at))
            store.update(r)
            await self._withdraw(r)
        log.info("Reminder %s for %s: %s", r.id, r.agent, action)
        return r

    async def _escalate_reminders(self) -> None:
        """Every ``REACH_INTERVAL_S``, deliver the reminders that are due (see ``_escalate_due``)."""
        try:
            while True:
                await asyncio.sleep(REACH_INTERVAL_S)
                try:
                    await self._escalate_due()
                except Exception as exc:
                    log.exception("Reminder escalation failed")
                    self._reach_errors.append(f"{type(exc).__name__}: {exc}")
                errors, self._reach_errors = self._reach_errors, []
                if errors:
                    more = f" (and {len(errors) - 1} more)" if len(errors) > 1 else ""
                    self.health.fail("reminders", errors[0] + more)
                else:
                    self.health.ok("reminders")
        except asyncio.CancelledError:
            log.info("Reminder escalation cancelled")
            return

    async def _escalate_due(self) -> None:
        """One pass: deliver every open reminder that ``due`` says is due, and schedule its next step.

        Under ``_reach_lock``, reading each reminder fresh, so an action that
        took the lock first has closed or snoozed it and nothing is due. A
        step above the current one is an escalation. A re-delivery below it
        (a snooze ending in quiet hours, or after a call's attempts are used)
        keeps ``step``, recording what was shown in ``last_delivered_step``:
        lowering it would let the nag → call rung ring again.
        """
        store = self._reach_store()
        async with self._reach_lock:
            now = time.time()
            settings = store.settings()
            for r in store.open():
                # One bad reminder is logged and skipped; the rest of the tick still runs.
                try:
                    await self._escalate_one(store, settings, r, now)
                except Exception as exc:
                    log.exception("Could not escalate reminder %s for %s", r.id, r.agent)
                    self._reach_errors.append(f"escalating {r.id}: {type(exc).__name__}: {exc}")

    async def _escalate_one(self, store: ReachStore, settings, r: Reminder, now: float) -> None:
        if not r.reminder and now - r.created_at >= ONE_OFF_KEEP_S:
            await self._close_one_off(store, r, now)
            return
        at = due(r, settings, now)
        if at is None:
            return
        try:
            connector = self.owner(r.conversation_id)
        except KeyError:
            log.warning("Reminder %s is in %s, which no connector owns", r.id, r.conversation_id)
            connector = None
        if r.state == "snoozed":
            r.state, r.snoozed_until = "open", None
            event = "delivered"
        elif at > r.step:
            r.step = at
            event = "escalated"
        else:
            event = "delivered"
        await self._deliver(connector, r, at, event, now)
        schedule_next(r, settings, now)
        store.update(r)

    async def _close_one_off(self, store: ReachStore, r: Reminder, now: float) -> None:
        """Close a one-off message nobody acted on within a day, so it leaves every device's list."""
        shown_at = r.last_delivered_step if r.last_delivered_step is not None else r.step
        r.state, r.snoozed_until, r.next_escalation_at = "done", None, None
        r.outcomes.append(Outcome(at=now, event="ignored", step=shown_at))
        store.update(r)
        await self._withdraw(r)
        log.info("One-off message %s for %s closed after a day", r.id, r.agent)

    def pinned_models(self) -> tuple[str, ...]:
        """The models pickers show first (``Settings.pinned_models``; the default without a reach engine)."""
        if self.reach is None:
            from claude_assistant.model_catalog import DEFAULT_PINNED_MODELS
            return DEFAULT_PINNED_MODELS
        return self.reach.settings().pinned_models

    def model_efforts(self) -> dict[str, str]:
        """Per-model default effort levels (``Settings.model_efforts``; empty without a reach engine)."""
        if self.reach is None:
            return {}
        return dict(self.reach.settings().model_efforts)

    async def update_settings(self, patch: dict) -> Settings:
        """Apply a ``PATCH /settings`` body and save it; ``ValueError`` for a bad value, saving nothing.

        Under ``_reach_lock``, so a tick never reads half-applied settings and
        two patches never lose each other's keys.
        """
        store = self._reach_store()
        async with self._reach_lock:
            settings = store.settings().merged(patch)
            store.save_settings(settings)
        return settings

    # --- Schedules, from a client ---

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

    def reminder_outcomes(self, agent: str, days: int = 7) -> list[dict]:
        """The agent's reminders of the last *days* and every open one, with outcomes, for ``list_reminders``."""
        return [r.to_json() for r in self._reach_store().for_agent(agent, days)]

    # --- Turns Claub starts itself ---

    async def handle_scheduled(self, agent_name: str, prompt: str, firing_id: int | None = None) -> str:
        """Run a schedule's firing in a new conversation; post the reply unless [NO_POST]. Returns its outcome.

        The outcome (``replied``, ``no_post``, ``failed``, ``unreachable``,
        or ``dropped`` when the user's Stop or /clear ended it) ends the firing
        row (*firing_id*), which also gets the conversation.
        """
        if agent_name not in self.runtime.known:
            return "unreachable"

        connector = self.outreach
        if not connector.reachable(agent_name):
            log.error("Channel not found for agent %s", agent_name)
            return "unreachable"

        # Each firing is a new conversation, in its schedule's topic; it gets a thread only if it posts.
        firing = self.runtime.store.firings.get(firing_id) if firing_id is not None else None
        schedule = self.runtime.store.schedules.get(firing.schedule_id) if firing and firing.schedule_id else None
        if schedule is not None and schedule.resumes and schedule.conversation_id is not None:
            # One that resumes its conversation (after the usage limit) runs there, in the same session.
            self.runtime.store.firings.set_conversation(firing_id, schedule.conversation_id)
            return await self.turn_in_conversation(
                schedule.conversation_id, prompt, what="Resume", title_source=schedule.prompt, firing_id=firing_id,
            )
        conv = self.runtime.new_conversation(agent_name, "schedule", topic_id=firing.topic_id if firing else None)
        if firing_id is not None:
            self.runtime.store.firings.set_conversation(firing_id, conv)
        replies: list[int] = []
        try:
            turn = await self.runtime.run_turn(
                agent_name, prompt, conv=conv, kind="schedule", on_reply=replies.append, firing_id=firing_id,
                priority="scheduled",
            )
        except Cleared:
            log.info("Scheduled task for %s was dropped (Stop or /clear)", agent_name)
            return "dropped"
        except AuthenticationError as exc:
            log.error("Backend %s authentication failed for scheduled agent %s", exc.backend, agent_name)
            await self.notify(agent_name, self.runtime.authentication_message(exc.backend))
            return "failed"
        except RuntimeError as e:
            log.exception("Scheduled task failed for %s", agent_name)
            await self.notify(agent_name, f"Scheduled task failed: {e}")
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

    async def _wake_cut_off(self, cut_off: list[tuple[str, tuple[dict, ...]]]) -> None:
        """Run a turn in each conversation whose background tasks the last stop ended, telling it which, so work an
        agent was waiting on (a Monitor, a background build) does not just go quiet."""
        await self._connectors_ready()
        wakes = []
        for conv, tasks in cut_off:
            log.info("Waking %s: the restart ended its %d background task(s)", conv, len(tasks))
            wakes.append(self.turn_in_conversation(conv, restart_wake_prompt(tasks, started_at=self._started_at),
                                                   what="Restart wake", title_source="Background tasks stopped",
                                                   wake=restart_wake(tasks)))
        for result in await asyncio.gather(*wakes, return_exceptions=True):
            if isinstance(result, Exception):
                log.error("A restart wake failed: %s: %s", type(result).__name__, result)

    async def _connectors_ready(self) -> None:
        """Wait until each connector that connects (Discord) has, at most ``ALERT_CONNECT_WAIT_S`` each."""
        for connector in self._connectors:
            try:
                await asyncio.wait_for(connector.wait_until_connected(), ALERT_CONNECT_WAIT_S)
            except TimeoutError:
                log.warning("%s is not connected after %ss; going on", connector.name, ALERT_CONNECT_WAIT_S)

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

    async def handle_continuation(self, c: Continuation, prompt: str) -> str:
        """Run a continuation's turn in its own conversation and post the reply there (``turn_in_conversation``)."""
        return await self.turn_in_conversation(c.conversation_id, prompt, what=f"Continuation {c.id}",
                                               title_source=c.message, wake=continuation_wake(c))

    async def turn_in_conversation(
        self, conv_id: str, prompt: str, *, what: str, title_source: str, firing_id: int | None = None,
        wake: str | None = None,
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
        failure note.
        """
        store = self.runtime.store
        conv = store.conversations.get(conv_id)
        if conv is None:
            log.warning("%s: conversation %s is gone", what, conv_id)
            return "gone"
        agent = store.topics.agent_of(conv.topic_id)
        if agent is None or agent not in self.runtime.known:
            log.warning("%s: the agent of conversation %s is not running here", what, conv.id)
            return "unreachable"
        topic = store.topics.get(conv.topic_id)
        if conv.closed_by is not None or topic is None or topic.state != "open":
            log.info("%s: conversation %s or its topic is closed; not run", what, conv.id)
            return "closed"
        try:
            connector: Connector | None = self.owner(conv.id)
        except KeyError:
            connector = None
        if wake is not None and connector is not None:
            try:
                await connector.note(agent, conv.id, Notice("wake", wake, passing=True))
            except Exception:
                log.warning("%s: could not post its wake notice in %s", what, conv.id, exc_info=True)
        replies: list[int] = []
        try:
            turn = await self.runtime.run_turn(
                agent, prompt, conv=conv.id, kind="schedule", on_reply=replies.append, priority="scheduled",
                **({"firing_id": firing_id} if firing_id is not None else {}),
            )
        except Cleared:
            log.info("%s in %s was dropped (Stop or /clear)", what, conv.id)
            return "dropped"
        except AuthenticationError as exc:
            log.error("Backend %s authentication failed for the %s turn in %s", exc.backend, what, conv.id)
            await self._note_failure(connector, agent, conv.id, self.runtime.authentication_message(exc.backend))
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
            await self.outreach.post_new_conversation(
                agent, conv.id, result, kind="schedule", title_source=title_source + "\n\n" + result,
                message_id=message_id,
            )
        elif not await connector.post(agent, conv.id, result, message_id=message_id):
            log.error("%s reply for %s not posted: conversation %s has no place in %s",
                      what, agent, conv.id, connector.name)
        return "replied"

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
        if agent_name not in self.runtime.known:
            return
        connector = self.outreach
        if not connector.reachable(agent_name):
            log.error("Channel not found for agent %s", agent_name)
            return

        now = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
        prompt = f"[heartbeat — current time: {now}] {reason}"
        conv = self.runtime.new_conversation(agent_name, "heartbeat")
        replies: list[int] = []
        try:
            turn = await self.runtime.run_turn(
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
        archive = self.runtime.archives.get(agent_name)
        now = datetime.now()
        first = archive.last_tidy_at() is None
        since = tidy_since(archive, now.timestamp())
        conversations = archive.conversations_since(since)
        if not conversations:
            return
        conv = self.runtime.new_conversation(agent_name, "memory")
        try:
            await self.runtime.run_turn(
                agent_name, tidy_prompt(conversations, since, first, now), conv=conv, kind="memory",
                priority="background",
            )
        except Cleared:
            log.info("Memory tidy-up for %s was dropped (Stop or /clear)", agent_name)
        except (AuthenticationError, RuntimeError) as exc:
            log.exception("Memory tidy-up failed for %s", agent_name)
            self.health.fail(f"memory_tidy:{agent_name}", exc)
        else:
            self.health.ok(f"memory_tidy:{agent_name}")
