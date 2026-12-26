"""FastMCP server exposing schedule management tools to agents.

Each tool extracts the requesting agent's name from the ``X-Agent-Name`` HTTP
header (set by the bot when it spawns agent processes).  All mutations are
guarded by ``store.lock`` so a check and the write after it are not
interleaved with another request's.

Usage::

    from claude_assistant.mcp_server import create_mcp_server

    server = create_mcp_server(store, scheduler)
    asgi_app = server.http_app()   # mount into uvicorn / starlette
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import fastmcp
from starlette.requests import Request

from claude_assistant.continuations import MAX_MESSAGE_CHARS, MAX_MINUTES, MIN_MINUTES, RESTART_WAIT_MINUTES, ContinuationLane
from claude_assistant.cron_compat import fires as cron_fires, next_fire, validate_cron
from claude_assistant.embedded_mcp import HarnessAuth
from claude_assistant.firing_history import FiringHistory
from claude_assistant.quiet_hours import QuietHours
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.scheduler import Scheduler, skip_chance_for
from claude_assistant.store import Store

log = logging.getLogger(__name__)

# Optional callback: (agent_name, message) -> Awaitable[None]
NotifyCallback = Callable[..., Awaitable[None]] | None  # (agent, text, *, failure=True)

# ---------------------------------------------------------------------------
# Schedule density constants
# ---------------------------------------------------------------------------

MAX_FIRINGS_PER_AGENT_PER_DAY = 6
MAX_FIRINGS_PER_AGENT_PER_WEEK = 30
MAX_FIRINGS_PER_DAY = 20
MAX_FIRINGS_PER_WEEK = 100
DENSITY_HORIZON_DAYS = 120


def _now() -> datetime:
    """Return current time. Extracted for test patching."""
    return datetime.now()


def check_quiet_hours(cron: str, one_shot: bool = False, quiet: QuietHours = QuietHours()) -> str | None:
    """Reject cron expressions that fire during the instance's quiet hours.

    The window includes its start hour and ends just before its end hour, so
    by default 1:59 AM and 6:00 AM are allowed and 2:00-5:59 AM is blocked.

    One-shots are date-pinned, so the recurring path's fixed-week projection
    (below) can land entirely outside the one date that actually matters —
    e.g. ``30 2 20 8 *`` projected from the fixed week of 2026-01-05 never
    reaches August and passes vacuously. One-shots are checked against their
    actual next fire from *now* instead.
    """
    if one_shot:
        fire = next_fire(cron, _now())
        if quiet.contains(fire):
            return _quiet_hours_error(fire, quiet)
        return None

    # Project firings over a full week (on the container's clock) to catch all hour patterns
    start = datetime(2026, 1, 5, 0, 0)
    end = start + timedelta(days=7)
    fire = next_fire(cron, start - timedelta(seconds=1))
    while fire < end:
        if quiet.contains(fire):
            return _quiet_hours_error(fire, quiet)
        fire = next_fire(cron, fire)
    return None


def _quiet_hours_error(fire: datetime, quiet: QuietHours) -> str:
    return (
        f"Error: schedule would fire at {fire.strftime('%H:%M')} — "
        f"schedules cannot fire during quiet hours ({quiet.describe()})"
    )


def _find_window_violation(
    existing_fires: list[datetime],
    new_fires: list[datetime],
    max_per_day: int,
    max_per_week: int,
) -> tuple[str, int, datetime, int] | None:
    """Sliding-window scan. Returns (window_kind, count, window_start, limit)
    for the first violated window containing at least one new fire, else None.
    window_kind is "24h" or "7 days".
    """
    tagged = [(t, False) for t in existing_fires] + [(t, True) for t in new_fires]
    tagged.sort(key=lambda x: x[0])
    fire_times = [t for t, _ in tagged]
    is_new = [flag for _, flag in tagged]
    n = len(fire_times)

    day_delta = timedelta(hours=24)
    week_delta = timedelta(days=7)
    day_end = week_end = 0
    new_in_day = new_in_week = 0

    for i in range(n):
        t = fire_times[i]
        while day_end < n and fire_times[day_end] < t + day_delta:
            if is_new[day_end]:
                new_in_day += 1
            day_end += 1
        if day_end - i > max_per_day and new_in_day > 0:
            return ("24h", day_end - i, t, max_per_day)
        while week_end < n and fire_times[week_end] < t + week_delta:
            if is_new[week_end]:
                new_in_week += 1
            week_end += 1
        if week_end - i > max_per_week and new_in_week > 0:
            return ("7 days", week_end - i, t, max_per_week)
        if is_new[i]:
            new_in_day -= 1
            new_in_week -= 1
    return None


def check_schedule_density(
    store: ScheduleStore,
    history: FiringHistory,
    agent: str,
    new_cron: str,
    one_shot: bool,
    horizon_days: int = DENSITY_HORIZON_DAYS,
) -> str | None:
    """Two-layer density check: per-agent budget first, then global backstop.

    Combines projected future fire times (existing schedules + the proposed
    one) with the last 7 days of non-skipped, non-heartbeat firing history.
    Only windows containing the *new* schedule's fires can reject it.
    """
    now = _now()
    horizon = now + timedelta(days=horizon_days)

    def _project(cron_expr: str, is_one_shot: bool) -> list[datetime]:
        times: list[datetime] = []
        it = cron_fires(cron_expr, now)
        if is_one_shot:
            nxt = next(it)
            if nxt < horizon:
                times.append(nxt)
        else:
            for nxt in it:
                if nxt >= horizon:
                    break
                times.append(nxt)
        return times

    agent_fires: list[datetime] = []
    global_fires: list[datetime] = []
    for agent_name, agent_entries in store.all().items():
        for e in agent_entries:
            fires = _project(e["cron"], e["one_shot"])
            global_fires.extend(fires)
            if agent_name == agent:
                agent_fires.extend(fires)
    for firing in history.recent(days=7):
        if firing.get("skipped") or firing.get("kind", "schedule") != "schedule":
            continue
        fired_at = datetime.fromisoformat(firing["fired_at"])
        global_fires.append(fired_at)
        if firing["agent"] == agent:
            agent_fires.append(fired_at)

    new_fires = _project(new_cron, one_shot)

    hit = _find_window_violation(
        agent_fires, new_fires, MAX_FIRINGS_PER_AGENT_PER_DAY, MAX_FIRINGS_PER_AGENT_PER_WEEK
    )
    if hit:
        kind, count, start, limit = hit
        return (
            f"Error: adding this schedule would cause {count} of your firings "
            f"within {kind} of {start.strftime('%Y-%m-%d %H:%M')} "
            f"(your per-agent max is {limit}). This counts only your schedules "
            f"and recent firings — spread your schedules further apart or "
            f"delete existing ones first."
        )

    hit = _find_window_violation(
        global_fires, new_fires, MAX_FIRINGS_PER_DAY, MAX_FIRINGS_PER_WEEK
    )
    if hit:
        kind, count, start, limit = hit
        return (
            f"Error: adding this schedule would cause {count} firings "
            f"within {kind} of {start.strftime('%Y-%m-%d %H:%M')} across ALL "
            f"agents (global backstop max {limit}). This is a system-wide "
            f"safety limit — ask Alan to review scheduling load rather than "
            f"working around it."
        )
    return None


# ---------------------------------------------------------------------------
# Business-logic helpers (pure async functions, easy to unit-test directly)
# ---------------------------------------------------------------------------


async def _list_schedules(agent: str, store: ScheduleStore) -> str:
    """Return a JSON-encoded list of schedules for *agent*."""
    entries = store.list(agent)
    return json.dumps(entries)


async def _create_schedule(
    agent: str,
    cron: str,
    prompt: str,
    one_shot: bool,
    store: ScheduleStore,
    scheduler: Scheduler,
    notify: NotifyCallback = None,
    history: FiringHistory | None = None,
    quiet: QuietHours = QuietHours(),
    conversation: str | None = None,
    topic: str | None = None,
) -> str:
    """Validate *cron*, persist the entry and arm it in the due-loop.

    *conversation* is the one that created it, recorded with the schedule.
    The schedule belongs to *topic* (one of the agent's), else to that
    conversation's topic; its firings start conversations there.
    Returns a human-readable confirmation string containing the new entry ID,
    or an error message if *cron* is invalid.
    """
    # Validate cron expression before touching persistent state
    try:
        validate_cron(cron)
    except Exception as exc:
        return f"Error: invalid cron expression {cron!r} — {exc}"

    quiet_error = check_quiet_hours(cron, one_shot=one_shot, quiet=quiet)
    if quiet_error:
        return quiet_error

    try:
        topic_id = store.topic_for(agent, conversation, topic)
    except ValueError as exc:
        return f"Error: {exc}"

    # Density check
    if history is not None:
        density_error = check_schedule_density(store, history, agent, cron, one_shot)
        if density_error:
            return density_error

    async with store.lock:
        entry = store.create(
            agent, cron=cron, prompt=prompt, one_shot=one_shot, skip_chance=0.0 if one_shot else skip_chance_for(cron),
            conversation=conversation, topic_id=topic_id,
        )
        scheduler.add_job(agent, entry["id"], cron, prompt, one_shot=one_shot)

    log.info("Created schedule %s for %s: %r", entry["id"], agent, prompt)
    shot_label = "one-shot " if one_shot else ""
    msg = f"Schedule created: {shot_label}`{cron}` — {prompt}"
    if notify and not one_shot:
        await notify(agent, msg, failure=False)
    return f"Created schedule {entry['id']}: {prompt!r} at {cron}"


async def _delete_schedule(
    agent: str,
    entry_id: str,
    store: ScheduleStore,
    scheduler: Scheduler,
) -> str:
    """Remove the entry from the store (the due-loop no longer sees it).

    Posts nothing to the channel: the tool call itself shows the deletion.
    Returns a confirmation string, or an error message if the entry is not
    found for *agent*.
    """
    async with store.lock:
        deleted = store.delete(agent, entry_id)
        if not deleted:
            return f"Error: schedule {entry_id!r} not found for agent {agent!r}"
        scheduler.remove_job(agent, entry_id)

    log.info("Deleted schedule %s for %s", entry_id, agent)
    return f"Deleted schedule {entry_id}"


def _own_conversation(store: Store, agent: str, conversation: str) -> bool:
    c = store.conversations.get(conversation)
    return c is not None and store.topics.agent_of(c.topic_id) == agent


def _clock_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%I:%M %p")


async def _set_continuation(
    agent: str, conversation: str, message: str, store: Store, lane: ContinuationLane | None,
    *, minutes: int, after_restart: bool,
) -> str:
    """Set the calling conversation's continuation, replacing a pending one."""
    message = message.strip()
    if not message:
        return "Error: the message is empty"
    if len(message) > MAX_MESSAGE_CHARS:
        return f"Error: the message is {len(message)} characters; at most {MAX_MESSAGE_CHARS}"
    if not isinstance(minutes, int) or not MIN_MINUTES <= minutes <= MAX_MINUTES:
        return f"Error: in_minutes must be between {MIN_MINUTES} and {MAX_MINUTES}; for later than that, use a schedule"
    if not _own_conversation(store, agent, conversation):
        return "Error: this works only in one of your Claub conversations"
    now = _now().timestamp()
    c, replaced = store.continuations.set(
        conversation, message, due_at=now + minutes * 60, after_restart=after_restart, now=now)
    if lane is not None:
        lane.wake()
    log.info("Continuation %d set in %s for %s, %sdue %s", c.id, conversation, agent,
             "after a restart, else " if after_restart else "", _clock_time(c.due_at))
    if after_restart:
        out = (
            "Continuation set: Claub runs one more turn in this conversation with your message once it has"
            f" restarted (at {_clock_time(c.due_at)} if it never does). Start the restarting action detached now."
            " End your turn promptly: a deploy waits until this conversation is idle."
        )
    else:
        out = (f"Continuation set: you carry on in this conversation with your message at {_clock_time(c.due_at)}"
               f" (in {minutes} min). End your turn; do not wait for it.")
    if replaced is not None:
        out += f" Replaced the one you set at {_clock_time(replaced.created_at)}: {replaced.message[:80]!r}."
    return out


async def _cancel_continuation(agent: str, conversation: str, store: Store) -> str:
    if not _own_conversation(store, agent, conversation):
        return "Error: this works only in one of your Claub conversations"
    cancelled = store.continuations.cancel(conversation)
    if cancelled is None:
        return "No pending continuation in this conversation."
    return f"Cancelled the continuation you set at {_clock_time(cancelled.created_at)}."


# ---------------------------------------------------------------------------
# FastMCP server factory
# ---------------------------------------------------------------------------

_CONTINUE_HERE_DESCRIPTION = """\
Pause this work and carry on with it in this conversation in
*in_minutes*: you get one more turn here, with everything you know now
and *message*. Exact, not subject to quiet hours or the schedule limits.

For checking back on what you are doing now ("has the seller replied
yet?"). For a separate piece of work at a later time, use
``create_schedule``, which starts a new conversation. Which one: would
the user look for the result in this conversation?

Once. One per conversation: a new call replaces the pending one. Your
turn must end for it to run; do not wait for it.

Args:
    message: Instructions to yourself for that turn (at most 4000
        characters).
    in_minutes: How long from now, 1-1440."""

_CONTINUE_AFTER_RESTART_DESCRIPTION = """\
Run one more turn in this conversation with *message* once Claub has
restarted. Use it before an action that restarts Claub (a deploy): call
this, start the action detached (it must outlive your turn), then end
your turn promptly. The deploy waits until this conversation is idle, and
the restart ends any running turn.

Your next turn arrives here with your message after one line saying
whether Claub restarted, so write the message as instructions to yourself
(what to verify, what to report). If no restart comes, it arrives after 4
hours, so a deploy that failed is not forgotten.

Once. One per conversation, shared with ``continue_here``: a new call of
either replaces the pending one, and ``cancel_continuation`` drops it.

Args:
    message: Instructions for that turn (at most 4000 characters)."""

_CREATE_SCHEDULE_DESCRIPTION = """\
Create a new schedule for the requesting agent. Each firing starts a new
conversation; to carry on with what you are doing now, in this one, use
``continue_here``.

**Prefer one-shot schedules.** Instead of setting a fixed recurring
schedule, create a one-shot for the next time you want to act, then
schedule the *next* one-shot at the end of that task (varying the
time naturally). This makes your behavior feel like a real assistant
who checks in when it makes sense, not a cron job firing at the
same time every day. Recurring schedules (one_shot=False) should
only be used when strict periodicity is genuinely required.

**Note:** Recurring schedules (one_shot=False) may occasionally
skip a firing. This is by design — do not treat a missed firing
as an error or attempt to compensate for it.

Schedules cannot fire during quiet hours ({quiet}).

A firing with nothing the user should know or act on posts nothing
(the reply ``[NO_POST]``). If the user wants to hear either way, say
so in the prompt.

Args:
    cron: Standard 5-field cron expression (e.g. ``30 9 * * 1``).
    prompt: The message that will be sent to the agent when the
        schedule fires.  Do not include ``[scheduled]`` — the bot
        adds that prefix automatically.
    one_shot: When *True* (the default) the schedule fires exactly
        once and is then automatically removed. Set to *False* only
        when strict recurring periodicity is required.
    topic: Optional: the id or title of one of your topics (see
        ``list_topics``) whose conversation the firing starts in. By
        default, this conversation's topic."""


def create_mcp_server(
    store: ScheduleStore,
    scheduler: Scheduler,
    notify: NotifyCallback = None,
    history: FiringHistory | None = None,
    quiet: QuietHours = QuietHours(),
    *,
    auth: HarnessAuth,
    continuations: ContinuationLane | None = None,
) -> fastmcp.FastMCP:
    """Create and return a FastMCP server with schedule management tools.

    The returned server exposes three tools:

    * ``list_schedules`` — list schedules for the requesting agent
    * ``create_schedule`` — create a new recurring or one-shot schedule
    * ``delete_schedule`` — remove a schedule by ID
    * ``continue_here`` / ``cancel_continuation`` — one more turn in this
      conversation in some minutes (``continuations``; woken when set)

    The agent and the calling conversation come from the ``X-Agent-Name``
    and ``X-Claub-Conversation`` headers (``HarnessAuth.caller``); a call
    without them is refused.
    """
    mcp = fastmcp.FastMCP(name="claub-schedule-manager")

    @mcp.tool()
    async def list_schedules(request: Request = fastmcp.server.dependencies.CurrentRequest()) -> str:  # type: ignore[assignment]
        """List all schedules for the requesting agent."""
        try:
            agent, _ = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _list_schedules(agent, store)

    # The description names this instance's quiet hours, so it is formatted
    # here rather than written as the function's docstring.
    @mcp.tool(description=_CREATE_SCHEDULE_DESCRIPTION.format(quiet=quiet.describe()))
    async def create_schedule(
        cron: str,
        prompt: str,
        one_shot: bool = True,
        topic: str = "",
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        try:
            agent, conversation = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _create_schedule(
            agent, cron, prompt, one_shot, store, scheduler, notify, history, quiet, conversation=conversation,
            topic=topic or None,
        )

    @mcp.tool()
    async def delete_schedule(
        id: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Delete a schedule by ID for the requesting agent.

        Args:
            id: The schedule entry ID returned by ``create_schedule`` or
                ``list_schedules``.
        """
        try:
            agent, _ = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _delete_schedule(agent, id, store, scheduler)

    @mcp.tool(description=_CONTINUE_HERE_DESCRIPTION)
    async def continue_here(
        message: str,
        in_minutes: int,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        try:
            agent, conversation = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _set_continuation(agent, conversation, message, store.store, continuations,
                                       minutes=in_minutes, after_restart=False)

    @mcp.tool()
    async def cancel_continuation(
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        """Cancel this conversation's pending continuation (``continue_here``)."""
        try:
            agent, conversation = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _cancel_continuation(agent, conversation, store.store)

    return mcp


def create_restart_server(store: Store, continuations: ContinuationLane | None = None, *, auth: HarnessAuth) -> fastmcp.FastMCP:
    """The ``restart`` server: ``continue_after_restart``, for the topics whose agents may deploy Claub (a machine's)."""
    mcp = fastmcp.FastMCP(name="claub-restart")

    @mcp.tool(description=_CONTINUE_AFTER_RESTART_DESCRIPTION)
    async def continue_after_restart(
        message: str,
        request: Request = fastmcp.server.dependencies.CurrentRequest(),  # type: ignore[assignment]
    ) -> str:
        try:
            agent, conversation = auth.caller(request)
        except ValueError as exc:
            return f"Error: {exc}"
        return await _set_continuation(agent, conversation, message, store, continuations,
                                       minutes=RESTART_WAIT_MINUTES, after_restart=True)

    return mcp
