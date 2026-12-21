---
name: claub-logs
description: Use when reading Claub bot logs, diagnosing container issues, understanding agent lifecycle events, or troubleshooting schedule/MCP/auth problems from the containers' docker logs output
---

# Reading Claub Logs

## Log Format

All logs follow: `TIMESTAMP LOGGER_NAME LEVEL MESSAGE`

```
2026-03-24 09:00:01,234 claude_assistant INFO Starting claude-assistant
```

- **Logger:** `claude_assistant` (all modules) and `claude_assistant.claude_process` (set to DEBUG)
- **Output:** stderr only — visible via `docker logs claub-<instance>-claub-1` on Homelab, where every instance runs (Komodo stacks `claub-<instance>`; never `docker compose up` them by hand)
- **Timestamps:** Container TZ is `America/New_York`

## Lifecycle: What Normal Startup Looks Like

```
claude_assistant INFO Starting claude-assistant (Discord and the app)  # instance.py — bot process begins, naming its connectors
claude_assistant INFO Discord connected as BotName#1234  # discord/connector.py — Discord ready (instances with DISCORD_BOT_TOKEN)
claude_assistant INFO App connector ready on 0.0.0.0:9420  # app_connector.py — app API serving (app instances)
claude_assistant INFO Starting MCP server on 127.0.0.1:9400  # claub_core.py — schedule MCP up
claude_assistant INFO Scheduler started with 3 schedules      # scheduler.py — due-loop armed
```

Agent processes start **lazily** (first message or scheduled trigger), not at boot.

## Agent Process Logs

### Starting

```
claude_assistant INFO Starting agent main: claude --agent main --input-format stream-json ...
```
Shows full CLI command. Appears on first message to an agent or when supervisor restarts it.

### Stderr Passthrough (DEBUG)

```
claude_assistant.claude_process DEBUG claude stderr: ...
```
Raw stderr from the Claude CLI subprocess. Useful for diagnosing CLI-level issues (auth prompts, model errors, tool failures). Only visible because `claude_process` logger is set to DEBUG.

### Idle Reaper

```
claude_assistant INFO Reaping idle agent main (idle 600s)
```
Agent killed after 10 min inactivity. **This is normal** — prevents stale OAuth tokens. The process restarts on next message. If you see a reap followed immediately by a supervisor restart, the `_reaped` set should prevent it — if it doesn't, that's a bug.

### Supervisor Restarts

```
claude_assistant WARNING Agent main died, restarting...
```
Background supervisor detected a dead process. Automatic recovery. If followed by:

```
claude_assistant EXCEPTION Failed to restart agent main
```
...the restart itself failed (check for auth issues or CLI crash).

### Retry Without Resume

```
claude_assistant INFO Retrying main without --resume
```
First start attempt (with `--resume SESSION_ID`) failed — likely stale/invalid session. Bot clears session and retries fresh. Normal recovery path.

## Agent Lock Contention

```
claude_assistant INFO Agent journalist waiting for agent lock
```
Only one agent talks to Claude CLI at a time (global lock prevents credential races). This log means another agent is currently active. If you see long gaps between this and the response, another agent's request is taking a while.

## Authentication Errors

```
claude_assistant ERROR Claude authentication failed for main
```
or for scheduled tasks:
```
claude_assistant ERROR Claude authentication failed for scheduled agent journalist
```
**Action:** Run `docker exec -it claub-<instance>-claub-1 claude` on Homelab and re-authenticate.

## Schedule Logs

### Scheduled Task Firing

```
claude_assistant INFO One-shot schedule a1b2c3 for main firing    # at its armed time (planned + jitter)
claude_assistant INFO Scheduled task firing for main             # actually executing now
```
Jitter prevents multiple agents from hitting Claude simultaneously.

### One-Shot Schedule

```
claude_assistant INFO One-shot schedule a1b2c3 for main — firing and removing
```
Schedule with `one_shot: true` — fires once, then auto-deletes from persistence.

### Orphaned Schedules

```
claude_assistant WARNING Leaving schedule a1b2c3 alone: agent of topic t_… is not running here
```
A schedule of a closed top-level topic. Harmless; it never fires until the topic reopens.

### MCP Schedule Mutations

```
claude_assistant INFO Created schedule a1b2c3 for main: 'Check the news'
claude_assistant INFO Deleted schedule a1b2c3 for main
```
Agent used MCP tools to manage its own schedules.

## Scheduled Task Failures

```
claude_assistant ERROR Channel not found for agent ghost
```
The agent's top-level topic has no Discord link the bot can see. Check with `python -m claude_assistant.topics /claub/data show <agent>` and fix with `link <agent> discord <channel id>`.

```
claude_assistant EXCEPTION Scheduled task failed for main
```
RuntimeError during execution — check the traceback that follows.

## Agent Opt-Out

```
claude_assistant INFO Agent main opted out of posting
```
Agent's response started with `[NO_POST]` — it decided the scheduled task had nothing worth posting. Normal for agents with conditional posting logic.

## Startup Errors

```
claude_assistant ERROR Not starting: no connector. Set DISCORD_BOT_TOKEN for Discord, app.enabled for the app, or both.
```
No Discord token and the app not enabled. (No token alone is fine: the instance runs on the app without Discord.)

```
FileNotFoundError: Required Claub config not found: /claub/config/claub.yaml
```
Config bind mount issue. Check `docker-compose.yml` volumes.

## App Connector Logs

Only on instances with `app: {enabled: true}`. All are `claude_assistant` lines:

```
claude_assistant INFO Starting the app API on 0.0.0.0:9420      # app_connector.py — the app port is up
claude_assistant INFO Push is off: CLAUB_FCM_CREDENTIALS is not set   # push.py — nothing reaches the phone
claude_assistant INFO App device registered: <id> (<name>)      # a phone registered its FCM token
claude_assistant WARNING FCM send failed: HTTP 403 ...          # push.py — a failed send; the device stays registered
claude_assistant INFO Removing unregistered device <id> (<name>) # FCM said UNREGISTERED
claude_assistant INFO Reminder <id> for <agent>: done           # reach_engine.py — an action on a reminder
claude_assistant INFO App call <id> for <agent> ended: hangup   # a call's end, with its reason
claude_assistant INFO Quick question for <agent> in <conv> (queued=False)  # an /ask socket
claude_assistant INFO Voice STT finished for <agent>; has_words=True        # a call's utterance, never its words
claude_assistant INFO reach_user for <agent> posted in discord; no connector is ready for outreach
```

No speech content in logs, and no recordings kept: voice lines (calls, `/ask`, `claub-mac-voice`'s
`~/Library/Logs/claub-mac-voice.log`) carry counts, timings, voice names and ids, never a transcript, a spoken
sentence or audio. To see what was said on a call, read the conversation in the app (its shown messages) or the
agent's `voice-debriefs/`, not the logs.

The `reach_user` line means the app was not ready (no registered device, or push off) and the message went to Discord. To check the connector from outside, open the web app, or run the conformance suite against a scratch server (`protocol/v2/conformance/README.md`).

## Shutdown

```
claude_assistant INFO Shutting down...
claude_assistant INFO Supervisor loop cancelled
claude_assistant INFO Idle reaper cancelled
```
Clean shutdown sequence. All three lines should appear together.

## Modules With No Logging

These modules operate silently — failures surface in calling code:
- `config.py` — YAML parsing (errors bubble to instance.py)
- `discord/router.py` — channel routing (misroutes cause no log, just no response)
- `session.py` / `schedule_store.py` — atomic JSON persistence
- `discord/chunker.py` — message splitting

## Talking to an Agent Directly

When logs aren't enough, drive the agent yourself. The debug CLI (`claude_assistant.debug_agent`) builds the process the way the runtime does (`ProcessBuilder.build_process`), from the agent's top-level topic's settings in the store — its prompt chain, granted MCP servers, allowed/disallowed tools, model, effort — as conversation `debug`, without touching any conversation's session. It drops `--resume` and adds `--no-session-persistence`, so every run is a fresh session.

```bash
docker exec claub-<instance>-claub-1 uv run --project /app/bot \
  python -m claude_assistant.debug_agent {name} -p "your prompt here"
```

Omit `-p` for interactive stdin mode (manual back-and-forth).

To exercise the exact production voice model, effort, identity, and
workspace without joining Discord or invoking STT/TTS, add `--voice`:

```bash
docker exec claub-<instance>-claub-1 uv run --project /app/bot \\
  python -m claude_assistant.debug_agent {name} --voice -p "Reply with exactly OK"
```

This keeps a fresh non-persistent text-in/text-out debug session and disables
lifecycle hooks, matching voice-process construction without the audio transport.

To isolate whether a problem is in the CLI itself vs. the bot's wiring, drop to raw `claude`, which skips all bot config:

```bash
docker exec claub-<instance>-claub-1 claude -p "say hello" --no-session-persistence
```

If the raw call works and the debug CLI doesn't, the bug is in config/wiring. If both fail, it's the CLI or auth.

## Quick Troubleshooting

| Symptom | Look For |
|---------|----------|
| Agent not responding | `waiting for agent lock` (contention) or no start log (routing issue) |
| Agent keeps restarting | `WARNING Agent X died` in a loop — check stderr DEBUG lines |
| Stale conversation | `Retrying without --resume` not appearing — session may be corrupt, use `/clear` |
| Schedule not firing | `Leaving schedule … alone`, or `One-shot … missed` (it was over a day overdue) |
| Auth expired | `ERROR Claude authentication failed` — re-auth in container |
| No logs at all | Container not running or wrong container name (`claub-<instance>-claub-1` on Homelab) |
