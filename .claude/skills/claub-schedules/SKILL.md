---
name: claub-schedules
description: Use when working on Claub's scheduling — schedules and firings in the store, the due-loop, cron density limits, one-shot and missed schedules, firing history retention, the schedules MCP tools, continuations (continue_here), or diagnosing why a schedule was rejected or never fired
---

# Claub Schedules

Schedules are managed **dynamically at runtime** via the embedded MCP server — never in `claub.yaml`. Agents create, list, and delete their own cron schedules with `mcp__schedules__list_schedules`, `mcp__schedules__create_schedule`, `mcp__schedules__delete_schedule`. A schedule belongs to a topic: `create_schedule`'s optional `topic` (an id or title of one of the agent's topics), else the calling conversation's; its firings start their conversations there, and `list_schedules` names the topic of a child's. Limits stay per agent (its top-level topic and everything below it); closing a topic pauses its schedules and its descendants'.

## Persistence

Schedules are rows of the store's `schedules` table (`data/claub.sqlite3`, `store/schedules.py`), by topic (the agent's): `id` (the 6-hex id agents see), `kind` (`once` | `cron`), `cron` (as given), `fire_at` (the planned time of the next firing: a one-shot's one absolute time, a recurring schedule's next occurrence), `next_fire_at` (that plus the jitter drawn when it was armed), `skip_chance`, `prompt`, `state` (`active` | `paused` | `done` | `missed`). Agents see `list_schedules` as before: `[{"id", "cron", "prompt", "one_shot"}]`, active ones only. Inspect with `sqlite3 data/claub.sqlite3 'SELECT * FROM schedules'` (read-only; never edit while the bot runs).

Cron has one meaning everywhere (croniter through `cron_compat.py`, `day_or=False`): day of week 0 or 7 is Sunday, and with both day of month and day of week restricted *both* must match (`0 9 1 * 1`: Mondays that are the 1st), as APScheduler had it. Times are computed on `TZ`'s zone (`cron_compat.zone()`), so a DST fall-back never repeats an occurrence; a cron that can never fire is rejected at creation.

## Behavior

- **The due-loop** (`scheduler.py`) sleeps until the earliest `next_fire_at` (at most 60 s; creating a schedule wakes it), then fires everything due, each as its own task.
- **One-shots** are marked `done` when their firing starts, never deleted, so a crash mid-turn never fires one twice. Jitter: median ~5.5 min, capped at 15, drawn when armed (so a restart keeps it).
- **Recurring** schedules are re-armed for their next occurrence with fresh jitter (median ~20 min, capped at 55), then roll their flat `skip_chance` and fire otherwise. The chance is set at creation by `scheduler.skip_chance_for(cron)`: the long-run rate of the old weekday-weighted model with its streaks for that cron's weekdays, so a schedule skips as often as it did on APScheduler (about 0.23 daily, 0.15 Mon-Fri, 0.05 Wednesday only, 0.44 weekends). One whose previous firing is still running skips that time (`skipped`), as `max_instances=1` did.
- **Missed while the bot was down:** a one-shot at most 24 h overdue fires late; an older one becomes `missed` (a `firings` row with outcome `missed`), and the agent is told at its next heartbeat, or, without a heartbeat, its channel is (`core.notify`), outside quiet hours either way (then it is `done`). A recurring schedule overdue at startup fires once if its planned time is under 2 h old, else waits for its next occurrence.
- **Firings** (`firings` table) are written when a firing starts (`outcome` `running`) and updated with how it ended (`replied`, `no_post`, `failed`, `unreachable`; `skipped` and `missed` rows are written already ended; `interrupted` when the bot stopped mid-firing, set at the next start; `cancelled` when shutdown cancelled it; none of `skipped`, `missed`, `failed`, `interrupted`, `cancelled` counts as fired), with the conversation it ran in and the `cron` and `prompt` it ran with. The turn's `turns` row carries the firing id.
- **What the user gets:** a firing (and a heartbeat escalation, a continuation or resume) posts only the turn's reply (`TurnResult.reply`), not the narration written between tool calls, which stays in the transcript (`said`); a turn with nothing but narration posts that. `[NO_POST]` anywhere in the turn opts out. Every process is told (`SUMMARY_INSTRUCTIONS`) to reply `[NO_POST]` to a `[scheduled …]`/`[heartbeat …]` turn when nothing needs the user, unless the schedule's prompt asks to hear either way (Alan, 2026-12-23), and otherwise to open the reply with a one-sentence `[SUMMARY]` of what they should know, so the app and its push show that line and expand to the details (Alan, 2026-12-11).
- **Server:** `127.0.0.1:9400`, configurable via `CLAUB_MCP_PORT`.
- **Identity:** the server is built in: each conversation process gets its entry from `AgentRuntime` (the `Schedules` feature's `HarnessServer`, `features.py`) with `X-Agent-Name` and `X-Claub-Conversation` headers (`embedded_mcp.harness_mcp_config`); a call without the conversation is refused. A new schedule records that conversation (`created_by`, and `conversation_id` when it is in the store); its firings still run in new conversations.
- **Continuations:** `mcp__schedules__continue_here(message, within_minutes=30)` asks for one more turn in the calling conversation, at the next start or after `within_minutes` (1-240) without one, exactly once (`continuations` table, `continuations.py`, `ScheduledTurns.handle_continuation`); one pending per conversation, replaced by a new call; `cancel_continuation` drops it. For an agent that deploys Claub: set it, start the deploy detached, end the turn. Inspect with `sqlite3 -readonly data/claub.sqlite3 'SELECT * FROM continuations'`.
- **Notification:** creating a recurring schedule posts to the agent's Discord channel. One-shot creations and deletions post nothing; the tool call shows them.

## Quiet Hours

One nightly window per instance (`quiet_hours.py`), used by both lanes: `create_schedule` rejects a cron that would fire inside it (a one-shot by its actual next fire, a recurring one over a projected week), and heartbeat beats drawn inside it wait until it ends. Default 2:00-5:59 AM container time. `quiet_hours` in `claub.yaml` (`start`, `end`, `timezone`; see `example-claub/README.md`) moves it or reads it on another zone's clock. The `create_schedule` tool description and its rejection message state the window, with the local-time equivalent when it is zoned. Existing schedules are not rechecked when the window changes.

## Density Limits

Schedule creation is checked against **two layers**, per-agent first, then a global backstop across all agents combined:

| Layer | Window | Max firings |
|---|---|---|
| Per-agent | Rolling 24 h | 6 |
| Per-agent | Rolling 7 d | 30 |
| Global backstop | Rolling 24 h | 20 |
| Global backstop | Rolling 7 d | 100 |

Both layers combine projected future fire times (120-day horizon) with the last 7 days of firing history — **skipped and heartbeat firings are excluded** from that history, so only real schedule firings count toward the budget. A creation that looks harmless in isolation can still be rejected because other agents already filled the global window. The per-agent rejection message is actionable (spread schedules out or delete some); the global backstop message tells the agent to ask Alan rather than work around it.

## Heartbeat Lane

A separate, per-agent randomized loop — never cron — that runs Claub's upkeep checks between scheduled firings, in order, at most one acting per beat (`HeartbeatLoop.beat`):

- **Interval:** each cycle draws a fresh lognormal interval around `median_minutes` (default 90, configurable 5-720 via the `heartbeat:` config — see below), clamped to 30 min-3 h (env-overridable via `CLAUB_HEARTBEAT_MIN_INTERVAL_S` / `CLAUB_HEARTBEAT_MAX_INTERVAL_S` for soak testing). A ~20% skip roll makes streaks impossible. Draws landing in quiet hours are displaced to the window's end plus up to an hour.
- **Missed one-shots (free, code-only, first):** one-shots the due-loop marked `missed` are listed to the agent once, as unseen upkeep, so it can reschedule what still matters.
- **Chain ended (free, code-only):** one of the agent's schedules fired in the last 7 days and nothing is pending. Once a random 4-20 h have passed since that last firing — drawn from the firing's timestamp, so a restart keeps it — the agent is woken once, as unseen upkeep: the prompt tells it to reply `[NO_POST]` or as a normal check-in without mentioning the reminder, and the thread title comes from the reply alone. The wake is recorded as a firing (lane `chain`; read back as `kind: heartbeat`, `schedule_id: chain`); if the agent schedules nothing, that record means it declined, and it isn't asked again until one of its own schedules fires.
- **Memory tidy-up (free check):** see AGENTS.md, "Conversation Memory". Due after enough talk with people, 12 h apart, once the agent is quiet; runs a hidden turn, not an escalation, so it is outside the cap below.
- **No model call, no checklist:** every check is code. An agent that wants waking at some time sets its own one-shot; the `HEARTBEAT.md` checklist and its small-model triage were removed on 2026-12-17 (they woke agents with nothing to do, several times a day).
- **Escalation:** missed one-shots or an ended chain run as a turn in a fresh conversation, same as a scheduled firing. Capped at **4 escalations/agent/rolling-24h**; beyond the cap, escalations are dropped and logged, not queued.
- **Config:** `heartbeat:` mapping (`enabled`, `median_minutes`) at the top level of `claub.yaml`, and the agent's top-level topic's `heartbeat` setting (change it with `python -m claude_assistant.topics /claub/data set <agent> 'heartbeat={"median_minutes": 60}'`, read at the bot's next start), merged defaults ← global ← topic, per-key.
- **Firing history:** heartbeat escalations are firings in lane `heartbeat` (chain wakes `chain`) and are exempt from the density limits above (only schedule firings that happened count toward density).

## Firing History

All firings are rows of the store's `firings` table (lane `schedule`, `heartbeat` or `chain`; `outcome`), read by agent name through `firing_history.FiringHistory`. Retention via `CLAUB_SCHEDULE_HISTORY_RETENTION_DAYS` (default 30).

## Design Intent

Agents are meant to use **one-shot schedules with natural time variation** rather than rigid recurring cron. A lognormal jitter model plus a skip chance makes check-ins feel organic instead of robotic. The heartbeat lane extends that same anti-rigidity principle to the gaps between scheduled firings, so an agent's presence doesn't depend on it having pre-planned every check-in.

Numeric day-of-week uses standard cron semantics (0=Sunday) end-to-end (croniter for firing, density and quiet hours), so the day-of-month pinning workaround some agents used to dodge the old DOW mismatch is obsolete.

## Diagnosing

| Symptom | Look for |
|---|---|
| Creation rejected | Density limit — check the `firings` table and other agents' projected fires; message tells you whether it was the per-agent or global layer |
| Schedule never fires | `Leaving schedule … alone` (its top-level topic is closed: disarmed until it reopens), `Schedule … disarmed` (it raised; a `scheduler` health failure), `next_fire_at` NULL, or `state` not `active` |
| Fired twice | Should not happen: a one-shot is `done` before its turn; check its `firings` rows |
| One-shot never fired after downtime | Over 24 h overdue: `missed` (`One-shot … missed` in the log); the agent is told at its next heartbeat |
| Fires minutes late | Normal — jitter delay. One-shots: median ~5.5 min, mean ~6, capped at 15. Recurring: median ~20 min, capped at 55; `next_fire_at - fire_at` is the jitter |
| Heartbeat never escalates | Nothing to do: it only wakes for missed one-shots and an ended chain (memory tidy-ups are their own turn); otherwise the 4/24h escalation cap already reached, or `Heartbeat skip` log lines from the skip roll |
| Agent woken about an ended chain | One of its schedules fired and left nothing pending — check whether that was intentional; if so it should create nothing and reply `[NO_POST]`, which declines until its next own firing |

Log lines for all of these are catalogued in the `claub-logs` skill.
