"""Randomized per-agent heartbeat lane.

Design: docs/superpowers/specs/2026-08-13-scheduling-v2-design.md; the memory
tidy-up check: docs/superpowers/specs/2026-10-15-conversation-memory-design.md.

No cron expressions here by design — every next-beat time is drawn fresh from
a lognormal distribution, a skip roll makes streaks impossible, and the
instance's quiet hours (``quiet_hours.py``, shared with the schedule lane)
displace draws past the window's end with fresh jitter. Next-beat times are
held in memory only; a restart re-draws rather than resumes.

The interval clamps are env-overridable (CLAUB_HEARTBEAT_MIN_INTERVAL_S /
CLAUB_HEARTBEAT_MAX_INTERVAL_S) so empirical soak tests can compress time;
production leaves them unset.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path


from claude_assistant.archive import ConversationArchive
from claude_assistant.backends import BACKEND_AGY, BACKEND_CLAUDE, parse_model
from claude_assistant.firing_history import FiringHistory
from claude_assistant.health import Health
from claude_assistant.memory_tidy import tidy_due
from claude_assistant.quiet_hours import QuietHours
from claude_assistant.schedule_store import ScheduleStore
from claude_assistant.usage_limit import is_notice

log = logging.getLogger(__name__)

HEARTBEAT_MIN_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MIN_INTERVAL_S", 30 * 60))
HEARTBEAT_MAX_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MAX_INTERVAL_S", 3 * 3600))
HEARTBEAT_SIGMA = 0.5
HEARTBEAT_SKIP_PROB = 0.20
MAX_HEARTBEAT_ESCALATIONS_PER_DAY = 4
TRIAGE_TIMEOUT_S = 60.0

# The CLI's alias, so the one-shot calls follow the newest Haiku that Claude Code knows.
DEFAULT_TRIAGE_MODEL = "haiku"
DEFAULT_AGY_TRIAGE_MODEL = "gemini-4-hydrogen-low"


def agy_available() -> bool:
    """Whether the Antigravity CLI is installed and signed in on this server."""
    if shutil.which("agy") is None:
        return False
    return (Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").is_file()


def triage_model_for(default_model: str | None, backend: str | None) -> str | None:
    """Small one-shot model for a conversation on *backend*.

    When no custom ``CLAUB_HEARTBEAT_MODEL`` overrides the default and ``agy`` is signed in,
    conversations running on ``agy`` use a fast Gemini model directly instead of consuming
    Claude quota (or failing when Claude's session limit is exhausted).
    """
    if backend == BACKEND_AGY and default_model == DEFAULT_TRIAGE_MODEL and agy_available():
        return DEFAULT_AGY_TRIAGE_MODEL
    return default_model

# After an agent's schedule chain ends, it is asked to rebuild it once, between
# these many hours after the last firing.
CHAIN_GRACE_HOURS = (4.0, 20.0)
# Firing-history schedule_id of that question, so it is asked once per chain.
CHAIN_WAKE_ID = "chain"
# Firing-history schedule_id of telling the agent about one-shots missed while the bot was down.
MISSED_WAKE_ID = "missed"


def chain_grace_s(agent: str, last_fired: str) -> float:
    """How long after *last_fired* the agent is asked about its ended chain.

    Drawn from the firing itself, so a restart keeps the same wait.
    """
    return random.Random(f"{agent}|{last_fired}").uniform(*CHAIN_GRACE_HOURS) * 3600


def draw_interval_s(median_minutes: int, rng: random.Random = random) -> float:
    """Lognormal interval around *median_minutes*, clamped to [30 min, 3 h]."""
    mu = math.log(median_minutes * 60)
    raw = rng.lognormvariate(mu, HEARTBEAT_SIGMA)
    return min(max(raw, HEARTBEAT_MIN_INTERVAL_S), HEARTBEAT_MAX_INTERVAL_S)


def read_checklist(workspace: Path) -> str | None:
    """Return HEARTBEAT.md content, or None if missing or effectively empty.

    Effectively empty = only blank lines, headings, fence markers, or HTML
    comments — an empty checklist must cost zero model calls.
    """
    path = workspace / "HEARTBEAT.md"
    try:
        text = path.read_text()
    except (FileNotFoundError, OSError):
        return None
    # Remove complete HTML comment spans using regex
    cleaned = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    # Handle unclosed trailing comments
    if "<!--" in cleaned:
        cleaned = cleaned[:cleaned.index("<!--")]
    # Scan cleaned text for structural markers only
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "```")):
            continue
        # Any other non-empty line means there's real content
        return text
    return None


def render_state_bundle(
    now: datetime, pending: list[dict], last_fired: str | None
) -> str:
    """Render the injected state the triage model sees (kept deliberately slim)."""
    lines = [f"Current time: {now.strftime('%A, %B %d, %Y at %I:%M %p')}"]
    if pending:
        lines.append("Pending schedules:")
        for e in pending:
            prompt_head = " ".join(e["prompt"].split())[:80]
            shot = "one-shot" if e.get("one_shot") else "recurring"
            lines.append(f"- [{shot}] `{e['cron']}` — {prompt_head}")
    else:
        lines.append("Pending schedules: none")
    lines.append(f"Last scheduled firing: {last_fired or 'none on record'}")
    return "\n".join(lines)


def build_triage_prompt(agent: str, checklist: str, state_bundle: str) -> str:
    return (
        f"You are a heartbeat triage check for the assistant agent {agent!r}. "
        f"You cannot use tools, browse, or do work — your only job is deciding "
        f"whether the real agent should be woken to look at something now.\n\n"
        f"Current state:\n{state_bundle}\n\n"
        f"The agent's own checklist:\n{checklist}\n\n"
        f"If, given the current time and state, some checklist item warrants "
        f"the agent's attention now, reply with exactly one line:\n"
        f"WAKE: <one-line reason>\n"
        f"Otherwise reply with exactly:\nOK\n"
        f"Reply with nothing else. When unsure, reply OK."
    )


def parse_triage_output(text: str) -> tuple[bool, str]:
    """Parse triage output. Malformed output fails silent (treated as OK)."""
    stripped = text.strip()
    if stripped == "OK":
        return (False, "")
    if stripped.startswith("WAKE:"):
        # Extract tail after "WAKE:", split into lines, take first line, then strip.
        # This ensures a blank first line (e.g., "WAKE:\nreason") is treated as empty.
        tail = stripped[len("WAKE:"):]
        lines = tail.splitlines()
        reason = lines[0].strip() if lines else ""
        if reason:
            return (True, reason)
        return (False, "")
    if stripped:
        log.warning("Malformed triage output treated as OK: %r", stripped[:200])
    return (False, "")


async def _kill(proc, group: bool = False) -> None:
    """Kill and reap a one-shot CLI (with *group*, its whole process group); never raises."""
    try:
        if group:
            try:
                os.killpg(proc.pid, 9)
            except (OSError, TypeError):
                proc.kill()
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    try:
        await proc.wait()
    except Exception:  # noqa: BLE001 (already gone)
        pass


async def _run_triage_once(
    prompt: str,
    model: str | None,
    *,
    timeout_s: float,
    workdir: Path,
    extra_args: tuple[str, ...],
    own_group: bool,
) -> tuple[str | None, bool]:
    """Run one triage subprocess. Returns ``(stdout_or_none, hit_usage_limit)``."""
    backend, cli_model = parse_model(model)
    if backend == BACKEND_AGY:
        if not prompt.strip():
            return None, False
        # ``agy -p`` takes a prompt string as its flag argument; piping stdin without ``-p``
        # runs non-interactively in print mode while keeping the prompt out of argv.
        argv = [
            "agy", "--output-format", "text", "--disable-slash-commands",
            *(("--model", cli_model) if cli_model else ()),
        ]
    else:
        argv = ["claude", "-p", *(("--model", cli_model) if cli_model else ()), "--no-session-persistence", *extra_args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
            **({"start_new_session": True} if own_group else {}),
        )
    except Exception:
        log.warning("Failed to spawn heartbeat triage process (%s)", backend, exc_info=True)
        return None, False
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(input=prompt.encode()), timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        log.warning("Heartbeat triage timed out after %.0fs (%s)", timeout_s, backend)
        await _kill(proc, own_group)
        return None, False
    except asyncio.CancelledError:
        # The caller gave up (its own timeout): the CLI must not run on unwatched.
        await asyncio.shield(_kill(proc, own_group))
        raise
    except Exception:
        log.warning("Heartbeat triage communicate failed (%s)", backend, exc_info=True)
        await _kill(proc, own_group)
        return None, False
    err_text = stderr.decode(errors="replace").strip()
    out_text = stdout.decode(errors="replace")
    if proc.returncode != 0:
        detail = (err_text or out_text.strip())[:300]
        log.warning("Heartbeat triage exited %s (%s): %s", proc.returncode, backend, detail)
        return None, is_notice(detail)
    if is_notice(out_text):
        log.warning("Heartbeat triage hit usage limit (%s): %s", backend, out_text.strip()[:300])
        return None, True
    return out_text, False


async def run_triage(
    prompt: str,
    model: str | None,
    timeout_s: float = TRIAGE_TIMEOUT_S,
    cwd: Path | None = None,
    extra_args: tuple[str, ...] = (),
    own_group: bool = False,
) -> str | None:
    """Run the one-shot triage subprocess. Returns raw stdout, or None on failure.

    Runs ``claude -p`` or ``agy`` in the server's environment: ``--model`` only when
    *model* is given (``ClaubCore.small_model``). The prompt goes on
    stdin, never in argv (where ``ps`` shows it to every user of the host).
    cwd defaults to the system temp dir so the CLI picks up no workspace
    CLAUDE.md bootstrap — triage context stays slim by construction. Runs
    alongside any other CLI: every instance runs on a fixed token, which no
    CLI refreshes. When the chosen backend fails with a usage-limit notice and
    the other backend is available on this server, retries once on it within
    the remaining *timeout_s* budget.
    """
    workdir = cwd or Path(tempfile.gettempdir())
    deadline = time.monotonic() + timeout_s
    out, limited = await _run_triage_once(
        prompt, model, timeout_s=timeout_s, workdir=workdir, extra_args=extra_args, own_group=own_group,
    )
    if out is not None or not limited:
        return out
    backend, _ = parse_model(model)
    fallback: str | None = None
    if backend == BACKEND_CLAUDE and agy_available():
        fallback = DEFAULT_AGY_TRIAGE_MODEL
    elif backend == BACKEND_AGY and shutil.which("claude") is not None:
        fallback = DEFAULT_TRIAGE_MODEL
    if fallback is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return None
    log.info("One-shot triage (%s) hit usage limit; retrying with %s", model or backend, fallback)
    out, _ = await _run_triage_once(
        prompt, fallback, timeout_s=remaining, workdir=workdir, extra_args=extra_args, own_group=own_group,
    )
    return out


def missed_one_shots_text(missed: list, *, for_user: bool = False) -> str:
    """What an agent (or, for one without a heartbeat, its user) is told about one-shots that never fired."""
    lines = "\n".join(
        f"- `{s.cron}`, due {datetime.fromtimestamp(s.fire_at):%Y-%m-%d %H:%M}: {' '.join(s.prompt.split())[:120]}"
        for s in missed
    )
    if for_user:
        return (
            f"{len(missed)} one-shot schedule(s) did not fire: the bot was down when they were due, "
            f"over a day ago, so they were not run late.\n{lines}"
        )
    return (
        f"{len(missed)} of your one-shot schedule(s) did not fire: the bot was down when they were due, "
        f"over a day ago, so they were not run late.\n{lines}\n"
        f"Decide whether each is still worth doing: reschedule what is, and let the rest go. This "
        f"reminder is internal upkeep the user never sees: if you have nothing worth telling them, "
        f"reply [NO_POST]."
    )


class HeartbeatLoop:
    """One randomized heartbeat loop for one agent.

    run() sleeps a freshly drawn interval each cycle, rolls the skip die, and
    on a non-skip runs beat(): a list of checks, each a reason to wake the
    agent, cheapest first. Never raises out of run() except CancelledError.
    """

    def __init__(
        self,
        agent_name: str,
        median_minutes: int,
        store: ScheduleStore,
        history: FiringHistory,
        workspace: Path,
        escalate: Callable[..., Awaitable[None]],
        model: str | None = None,
        rng: random.Random = random,
        archive: ConversationArchive | None = None,
        tidy: Callable[[str], Awaitable[None]] | None = None,
        quiet: QuietHours = QuietHours(),
        health: Health | None = None,
        schedules: bool = True,
    ) -> None:
        self.agent_name = agent_name
        # ``schedules.enabled``: off, the agent has no schedule tools, so the
        # missed-schedule and chain checks have nothing to ask it for.
        self._schedules = schedules
        self.median_minutes = median_minutes
        self._store = store
        self._history = history
        self._workspace = workspace
        self._escalate = escalate
        # ``ClaubCore.small_model``.
        self._model = model
        self._rng = rng
        self._archive = archive
        self._tidy = tidy
        self._quiet = quiet
        # Each beat reports to ``heartbeat:<agent>``.
        self._health = health or Health()

    async def run(self) -> None:
        while True:
            interval = draw_interval_s(self.median_minutes, rng=self._rng)
            fire_at = self._quiet.displace(
                datetime.now() + timedelta(seconds=interval), rng=self._rng
            )
            await asyncio.sleep(max((fire_at - datetime.now()).total_seconds(), 0))
            if self._rng.random() < HEARTBEAT_SKIP_PROB:
                log.info("Heartbeat skip for %s", self.agent_name)
                continue
            try:
                await self.beat()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("Heartbeat beat failed for %s", self.agent_name)
                self._health.fail(f"heartbeat:{self.agent_name}", f"{type(exc).__name__}: {exc}")
            else:
                self._health.ok(f"heartbeat:{self.agent_name}")

    async def beat(self) -> None:
        """Run the checks in order; the first one that acts ends the beat.

        One action per beat, so an agent is never woken for several things
        at once; whatever else is due waits for a later beat.
        """
        log.info("Heartbeat beat for %s", self.agent_name)
        checks = (self._check_missed, self._check_chain) if self._schedules else ()
        for check in (*checks, self._check_memory, self._check_checklist):
            if await check():
                return

    async def _check_chain(self) -> bool:
        """Free: ask the agent to rebuild its schedule chain once it has ended.

        Ended means one of its schedules fired in the last week and none is
        pending. The agent is asked a random 4-20 hours after that last
        firing, and only once: if it schedules nothing, it has declined, and
        is not asked again until one of its own schedules fires. Both facts
        come from the firing history, so a restart changes neither.
        """
        if self._store.list(self.agent_name):
            return False
        now = datetime.now()
        fires = self._history.recent_for_agent(self.agent_name, days=7, kind="schedule")
        if not fires:
            return False
        last = max(e["fired_at"] for e in fires)
        last_at = datetime.fromisoformat(last)
        if (now - last_at).total_seconds() < chain_grace_s(self.agent_name, last):
            return False
        asked = any(
            e.get("schedule_id") == CHAIN_WAKE_ID and datetime.fromisoformat(e["fired_at"]) > last_at
            for e in self._history.recent_for_agent(self.agent_name, days=7, kind="heartbeat")
        )
        if asked:
            return False
        reason = (
            f"Your schedule chain ended: your last scheduled check-in fired {last[:16]} "
            f"and nothing is pending. Review your memory and decide your own next "
            f"check-in cadence: create the one-shot(s) you actually need, or none if "
            f"you genuinely have no ongoing work, and you won't be asked again until "
            f"one of your own schedules fires. This reminder is internal upkeep the "
            f"user never sees: if you have nothing worth telling them, reply "
            f"[NO_POST]; otherwise reply as a normal check-in, without mentioning this "
            f"reminder or your scheduling."
        )
        await self._try_escalate(reason, wake_id=CHAIN_WAKE_ID, upkeep=True)
        return True

    async def _check_missed(self) -> bool:
        """Free: tell the agent about one-shots that were missed while the bot was down.

        The due-loop marks a one-shot ``missed`` when it was overdue by more
        than a day; the agent is told once, then those are done.
        """
        missed = self._store.missed(self.agent_name)
        if not missed or self._quiet.contains(datetime.now()):
            return False  # in quiet hours they wait for a later beat, as every wake does
        reason = missed_one_shots_text(missed)
        if await self._try_escalate(reason, wake_id=MISSED_WAKE_ID, upkeep=True):
            self._store.mark_reported([s.id for s in missed])
            return True
        return False

    async def _check_memory(self) -> bool:
        """Free: tidy the memory notes when enough was said since the last tidy-up."""
        if self._archive is None or self._tidy is None:
            return False
        if not tidy_due(self._archive, time.time()):
            return False
        log.info("Heartbeat memory tidy-up for %s", self.agent_name)
        await self._tidy(self.agent_name)
        return True

    async def _check_checklist(self) -> bool:
        """One small-model call: wake the agent when its HEARTBEAT.md says so."""
        checklist = read_checklist(self._workspace)
        if checklist is None:
            log.info("Heartbeat beat for %s ended — no checklist, free path", self.agent_name)
            return False
        pending = self._store.list(self.agent_name)
        recent_schedule_fires = self._history.recent_for_agent(
            self.agent_name, days=7, kind="schedule"
        )
        bundle = render_state_bundle(
            datetime.now(),
            pending,
            max((e["fired_at"] for e in recent_schedule_fires), default=None),
        )
        raw = await run_triage(
            build_triage_prompt(self.agent_name, checklist, bundle), self._model,
        )
        if raw is None:
            return False  # triage failed — abandon the beat, fail silent
        wake, reason = parse_triage_output(raw)
        log.info("Heartbeat triage for %s → %s", self.agent_name, "WAKE" if wake else "OK")
        if wake:
            await self._try_escalate(reason)
        return wake

    async def _try_escalate(self, reason: str, wake_id: str = "heartbeat", upkeep: bool = False) -> bool:
        """Wake the agent for *reason*, within the daily cap; *upkeep* reasons are never shown.

        Returns whether the agent was woken.
        """
        count = self._history.count_recent_kind(self.agent_name, "heartbeat", hours=24)
        if count >= MAX_HEARTBEAT_ESCALATIONS_PER_DAY:
            log.warning(
                "Heartbeat escalation for %s dropped (cap %d/24h reached): %s",
                self.agent_name, MAX_HEARTBEAT_ESCALATIONS_PER_DAY, reason,
            )
            return False
        self._history.record(
            self.agent_name, wake_id, "", reason, one_shot=True, kind="heartbeat"
        )
        await self._escalate(self.agent_name, reason, upkeep=upkeep)
        return True
