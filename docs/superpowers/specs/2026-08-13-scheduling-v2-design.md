# Scheduling v2 — Heartbeats, Chain Guard, Per-Agent Budgets

**Date:** 2026-08-13
**Status:** Approved design, pre-implementation
**Branch:** `feature/scheduling-v2`

## Problem

The current scheduling system rations agent activity with a single global density
limit (8 firings/24h, 40/7d across all agents). With 7 agents, that arithmetic
cannot give every agent even one daily activation, and agents feel sparse. Worse,
the intended pattern — one-shot chains where each firing schedules its successor —
has no safety net: when a firing fails to create the next one-shot, the agent goes
silent forever with no notification. As of 2026-08-13, three of seven agents
(journalist, main, shopping-assistant) had dead chains, discovered only by manual
inspection. The analyst agent independently diagnosed this failure mode and built
its own watchdog schedule; other agents carry "CREATE THE NEXT ONE-SHOT FIRST"
boilerplate in every prompt — reliability engineering pushed into prompts because
the harness doesn't provide it.

Research across other harnesses (OpenClaw, Letta, ChatGPT Tasks/Pulse, Devin,
OpenHands, LangGraph — see conversation research, 2026-08-13) shows the field
separates two budgets Claub currently conflates:

- **Compute budget** — tokens per activation. Mature systems make quiet checks
  nearly free (small model, slim context, suppressed output) so they can be
  frequent. OpenClaw has *no* firing-count limit at all; cost control is
  structural.
- **Attention budget** — how often the user gets pinged. Systems cap
  *interruptions* (ChatGPT Tasks: active-task caps, hourly floor, auto-pause on
  neglect; Pulse: one finite daily digest).

Claub caps firings, which throttles both budgets with one crude knob. Agents
can't afford to *check* things, only to act.

## Design constraint (hard requirement)

**No time-driven activation may fire in a rigid pattern** — same time, same
cadence, no variation. Every periodic mechanism in the system, including the new
heartbeat, must have all three of:

1. **Randomized timing** — jitter on cron-scheduled work; drawn (not cron)
   intervals for heartbeats.
2. **A skip mechanism** — some activations don't happen, so no perfect streak
   exists.
3. **Quiet hours** — the existing 1–6 AM block applies to every lane.

This is an invariant, not a feature: any future activation lane inherits it.

## Overview of changes

| # | Change | Kind |
|---|---|---|
| 1 | Heartbeat lane — randomized two-tier awareness sweeps | New subsystem |
| 2 | Chain guard — harness-owned one-shot chain continuity | New logic in bot |
| 3 | Per-agent density budgets replacing the global pool | Rework of `check_schedule_density` |
| 4 | DOW semantics fix — crontab day-of-week fires on the correct day | Bug fix (groundwork) |
| 5 | Doc sync — stale 5/30 limits in CLAUDE.md and `claub-schedules` skill | Docs (groundwork) |

Groundwork (4, 5) lands first on the branch; the new features build on it.

---

## 1. Heartbeat lane

### Cadence model

Per-agent, on by default. The bot maintains one heartbeat loop per configured
agent. After each beat (fired or skipped), the next beat time is drawn:

- Interval ~ lognormal around the agent's `median_minutes` (default **90**),
  clamped to **[30 min, 3 h]**.
- **Skip roll ~20%**: a skipped beat performs no checks at all; the next
  interval is drawn immediately, so skips manifest as occasional long gaps.
- Any drawn time landing in the **1–6 AM quiet window** is pushed past 6 AM
  with fresh jitter (same semantics as the existing nighttime rule for
  schedules: hours 2–5 fully blocked).
- Next-beat times live **in memory only**. On bot restart, every agent's first
  beat is freshly drawn — restart adds randomness rather than losing state.

No cron expressions anywhere in this lane. Two agents can never sync up, and no
beat ever lands at the same clock time two days running.

Config, following the existing global-defaults + per-agent-override pattern in
`agents.yaml` (same precedent as `on_start` hooks):

```yaml
heartbeat:              # top-level: global defaults
  enabled: true
  median_minutes: 90

agents:
  analyst:
    channel_id: "..."
    heartbeat:
      median_minutes: 45      # per-agent override
  gaming:
    channel_id: "..."
    heartbeat:
      enabled: false          # opt out entirely
```

### Execution: two tiers

**Tier 0 — code checks (free, always run on a non-skipped beat).**
In-process, no model call:

- **Dead-chain check:** the agent has at least one recorded firing in
  `firing_history.json` but zero pending schedules → escalate with reason
  `"schedule chain is dead — last fired <timestamp>, nothing pending"`.
- If there is no anomaly and the agent's workspace `HEARTBEAT.md` is missing,
  empty, or contains only headings/comments → **the beat ends here, zero model
  calls** (OpenClaw's empty-checklist skip).

**Tier 1 — triage (cheap model).**
Only when `HEARTBEAT.md` has content. The bot spawns a one-shot
`claude -p --model claude-haiku-4-5-20251001` process (model configurable via
`CLAUB_HEARTBEAT_MODEL`) with slim context — *not* the agent's persistent
session, *no* MCP servers, no workspace CLAUDE.md bootstrap. The prompt
contains:

- The agent's `HEARTBEAT.md` checklist text.
- A state bundle the bot renders: current date/time, the agent's pending
  schedules (cron + prompt summaries), last firing time, last Discord channel
  activity time.
- The output contract: reply exactly `OK` if nothing needs attention, or
  `WAKE: <one-line reason>` if something on the checklist warrants the real
  agent's attention.

Triage cannot browse, read email, or call tools — its job is *deciding whether
waking is warranted* from time + injected state + checklist text, not doing the
work. Checklist items that need tools (e.g. "check Gmail for X") therefore
resolve to `WAKE` when their condition (usually time-based) is met, and the
real agent does the checking.

Any output that is not exactly `OK` and does not parse as `WAKE: ...` is
treated as `OK` and logged at warning level — a confused triage model must fail
silent, never fail noisy. Triage process failures (non-zero exit, timeout
over 60 s) are logged and the beat is abandoned; the next beat is drawn as normal.

**Escalation.**
A Tier 0 anomaly or Tier 1 `WAKE` injects a message into the agent's normal
persistent session via the existing send path:

```
[heartbeat — current time: <formatted now>] <reason>
```

From there the standard flow applies — the agent may act, post to Discord, or
finish with `[NO_POST]`. The response is delivered to the channel under the
same rules as scheduled firings.

### Budgets and recording

- **Escalation cap: 4 per agent per rolling 24 h** (constant
  `MAX_HEARTBEAT_ESCALATIONS_PER_DAY`). Beyond the cap, beats still run Tier 0
  + Tier 1 but a `WAKE` is logged and dropped instead of injected. This bounds
  the worst case (a badly written checklist that always says wake) at 4
  full-model turns/day.
- Heartbeat escalations are **exempt from schedule density limits** — they are
  not schedules. They are recorded in `firing_history.json` with
  `"kind": "heartbeat"` (existing entries implicitly `"kind": "schedule"`;
  reader code treats a missing key as `"schedule"`). The history record powers
  both the escalation cap and observability.
- Triage runs and empty-beat skips are logged (`log.info`) but not persisted.

### HEARTBEAT.md

Agent-authored, self-modifiable workspace config — level 3 of the config
hierarchy per the `add-claub-agent` skill. Agents create and maintain their own
checklist; the global CLAUDE.md gains a short section telling agents the file
exists, what triage can and cannot see, and that checklist items should state
*conditions* ("Thursday afternoon: Epic free games rotate — worth a look"), not
tasks-to-execute. No bot-side schema: it's free text for the triage model.

## 2. Chain guard

Harness-owned continuity for one-shot chains, replacing the per-prompt
"CREATE THE NEXT ONE-SHOT FIRST" convention.

**Trigger:** after any scheduled firing completes (the agent's response is
fully received — success or error), the bot checks the store: does this agent
have at least one pending schedule?

**Action when none:** the bot auto-creates a one-shot at a randomized time
within the next waking day — drawn uniformly from 4–20 hours ahead, re-drawn if
it lands in the quiet window — with the prompt:

```
[chain-guard] Your schedule chain ended without a successor. Review your
memory and decide your own next check-in cadence: create the one-shot(s) you
actually need, or delete nothing and reply [NO_POST] if you genuinely have no
ongoing work.
```

Chain-guard creations bypass the density check (they restore liveness; they
don't add load — net schedules for the agent go 0 → 1) and are recorded in
`firing_history.json` when they fire like any schedule. The creation itself is
logged and posted to the agent's channel using the existing schedule-change
notification path, so a broken chain is *visible* the moment it breaks.

**Backstop:** the heartbeat Tier 0 dead-chain check catches anything the
completion hook misses (schedules deleted out-of-band, store edits, bugs).
Between the two, a chain cannot silently die; the worst case is one
heartbeat-interval of silence.

**Non-recursion:** if a chain-guard firing itself ends with no successor (the
agent explicitly declined to reschedule), the guard fires again only after the
next *scheduled* firing or heartbeat escalation for that agent — the bot marks
the agent as "declined continuation" in memory and the guard stands down until
the agent next creates a schedule by itself. An agent that opts out of ongoing
work stays opted out; the heartbeat lane remains its only pulse.

**Prompt cleanup (deployment step, not code):** after this ships, the
"CREATE THE NEXT ONE-SHOT FIRST" boilerplate comes out of live agent schedule
prompts, and agents are told the harness now guarantees chain continuity.

## 3. Per-agent density budgets

`check_schedule_density` is re-parameterized from one global pool to two layers:

| Layer | Per 24 h | Per 7 d |
|---|---|---|
| **Per-agent** | 6 | 30 |
| **Global backstop** | 20 | 100 |

- The per-agent check considers only that agent's schedules + history; its
  rejection message names the agent's own schedules and is always actionable.
- The global backstop (~3× the peak observed usage of 7/day) exists to catch
  systemic runaway; its rejection message says a global limit tripped and to
  ask the project owner rather than suggesting the agent fix it.
- Window math (projected fires over the 120-day horizon + last 7 days of
  non-skipped history, sliding-window two-pointer) is unchanged — it just runs
  per-agent first, then globally.
- Skipped firings remain excluded from history counting. Projected recurring
  fires still count at full weight (no skip discount) — with per-agent budgets
  this generous, discounting adds complexity for no felt benefit. Explicitly a
  non-goal.
- Constants move to module level next to the existing ones:
  `MAX_FIRINGS_PER_AGENT_PER_DAY = 6`, `MAX_FIRINGS_PER_AGENT_PER_WEEK = 30`,
  `MAX_FIRINGS_PER_DAY = 20`, `MAX_FIRINGS_PER_WEEK = 100`.

## 4. Groundwork fix: day-of-week semantics

APScheduler's `CronTrigger.from_crontab` passes the DOW field through with
APScheduler semantics (0 = Monday), while standard cron and `croniter` — which
the density check uses for projection — treat 0 = Sunday. Result: `0 9 * * 1`
fires Tuesday, projections disagree with firings, and the analyst agent
maintains "pin by day-of-month, never day-of-week" workaround lore in its
journal and schedule prompts.

**Fix:** a single translation helper used everywhere a `CronTrigger` is built
(scheduler job registration, creation-time validation, nighttime check). It
converts the crontab DOW field from standard semantics to APScheduler's before
constructing the trigger, handling numeric values, ranges, lists, and steps;
named days (`mon`–`sun`) pass through untouched since both systems agree on
names. `croniter` usage in density projection is already standard-semantics and
stays as-is. Unit tests pin the contract: `* * * * 1` fires Monday, matching
`croniter`'s projection for the same expression.

**Deployment note:** existing stored schedules were written *around* the bug
(day-of-month pinning); none of the live entries use numeric DOW except the
analyst watchdog (`* * * * 6`), which its own prompt declares day-agnostic. No
migration needed. Analyst's journal lore gets retired via a channel message
after deploy.

## 5. Groundwork fix: documentation sync

`CLAUDE.md` and the `claub-schedules` skill still document the old 5/30 global
limits (code has been 8/40 since they were raised). Both get updated to
describe the v2 scheme: per-agent 6/30, global backstop 20/100, heartbeat lane
(exempt, escalation-capped), chain guard, and the anti-rigidity invariant.

## Testing

Unit tests (pytest + pytest-asyncio, existing patterns in `bot/tests/`):

- **Interval draw:** distribution respects clamps; quiet-window redraws land
  outside 1–6 AM; skip roll produces no-check beats; restart re-draws.
- **Tier 0:** dead-chain detection (history present, store empty) escalates;
  empty/heading-only HEARTBEAT.md ends the beat with no subprocess spawned
  (assert via mock).
- **Tier 1:** `OK` silent; `WAKE: reason` injects the prefixed message;
  malformed output → treated as OK + warning; subprocess failure/timeout →
  beat abandoned cleanly.
- **Escalation cap:** 5th escalation in 24 h is dropped and logged.
- **Chain guard:** fires on empty store post-firing; randomized time within
  bounds and outside quiet window; declined-continuation stand-down; no
  density check applied.
- **Density:** per-agent limit rejects the 7th daily firing for one agent while
  another agent's creation succeeds; global backstop rejects when aggregate
  exceeds 20/day; error messages name the correct layer.
- **DOW:** `from_crontab`-built triggers and croniter agree on fire days for
  numeric DOW, ranges (`1-5`), lists (`1,3,5`), steps (`*/2`), and names.

## Deferred to v2.1 (explicit non-goals now)

- **Engagement decay** — stretching cadence for agents whose posts get no
  reactions/replies (needs Discord event tracking + persistence).
- **Memory-consolidation beats** — Letta-style idle compute spent updating the
  agent's `memory/` files instead of messaging.
- **Digest lane** — batching low-urgency findings into one daily post
  (Pulse-style; journalist is the natural pilot).
- **Recurring-fire skip discount** in density math.

## File touch list

| File | Change |
|---|---|
| `bot/src/claude_assistant/heartbeat.py` | New — cadence loop, tier 0/1, escalation |
| `bot/src/claude_assistant/scheduler.py` | Chain-guard hook point, DOW translation use |
| `bot/src/claude_assistant/mcp_server.py` | Per-agent + global density layers, DOW translation in validation |
| `bot/src/claude_assistant/config.py` | `heartbeat` config parsing (global + per-agent) |
| `bot/src/claude_assistant/discord_bot.py` | Wire heartbeat loops into lifecycle; chain-guard completion hook |
| `bot/src/claude_assistant/firing_history.py` | `kind` field support |
| `bot/src/claude_assistant/cron_compat.py` | New — crontab→APScheduler DOW translation helper |
| `bot/tests/…` | New/updated tests per Testing section |
| `CLAUDE.md`, `.claude/skills/claub-schedules/SKILL.md` | Doc sync |
| `/claub/config/CLAUDE.md` (instance, deploy step) | HEARTBEAT.md guidance for agents |
