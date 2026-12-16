# Claub subagents: design (2026-12-15, built 2026-12-16)

Status: approved 2026-12-15, built 2026-12-16 (schema 22, protocol 2.35). **As built** (end of this file) records where
the build differs from the design and why.

## Goal

An agent in any Claub conversation can start a **subagent** on any model Claub runs: Gemini via `agy`, Codex,
or Claude. The subagent runs through Claub's own harness (the same topic context, rules and meters) instead of
a CLI started from Bash. It runs **only in the background**, and when it finishes it **hands back** to the parent
the way Claude Code's background subagents do.

The owner's decisions (2026-12-15):
- **Always in the background.** There is no blocking or inline mode at all.
- **Handback like Claude Code's.** A finished subagent wakes or steers the parent with a task notification, and
  the parent can send it more messages afterwards.
- **No enforced isolation** (no worktrees or locks). The parent sets the policy in its prompt.
- **Wrapping `agy` is fine.** It ships an ACP mode, so being driven by a client is intended. 

## Agent-facing tools (new embedded MCP server `subagents`)

| Tool | Does | Returns at once |
|---|---|---|
| `start_subagent(description, prompt, model?, effort?, fork=false)` | Starts a hidden subagent conversation in the caller's topic and gives it `prompt` as its first turn. `model` defaults to the topic's model, `description` is the 3-5 word label shown everywhere, and `fork` prepends a recap of the parent conversation. | `{subagent_id, model}` |
| `message_subagent(subagent_id, message)` | Sends another turn to a subagent that is idle, or steers it while it runs (like Claude Code's `SendMessage`). Each finished turn hands back again. | `{queued}` or `{steered}` |
| `stop_subagent(subagent_id)` | Interrupts it. The handback arrives with status `stopped`. | `{stopped}` |
| `list_subagents()` | Lists this conversation's subagents: id, description, model, status, and the last result's first line. | list |

- **No result-polling tool.** Results only arrive by handback, so the parent never blocks or polls.
- **Depth 1.** A subagent's own processes never get this server.
- **Concurrency cap.** At most `subagents.max_running` (default 4) per parent conversation. One more is refused with a
  message the model can act on.

## Handback

When a subagent's turn ends (`completed`, `failed`, `stopped`, or `interrupted` by a restart), Claub delivers this
to the parent conversation:

```
<subagent-notification>
<subagent-id>sa_…</subagent-id>
<description>…</description>
<model>gemini-4-neon</model>
<status>completed</status>
<result>…the subagent's final reply, in full…</result>
<usage>turns, duration</usage>
</subagent-notification>
```

- **Parent mid-turn:** the notification **steers** it through the existing `steer()` path (taken in after the current
  tool call), as Claude Code does for its own notifications.
- **Parent idle:** it runs a parent turn of a new kind, `subagent`, the same way a CLI-own background-task turn runs
  (`AgentRuntime._own_turn` semantics): it shows as running, can be stopped, and its reply is posted unless `[NO_POST]`.
  This covers every backend, because Claub sends the turn itself, so ACP parents (`agy`, Codex) get handbacks too.
- **Several finishing together** are batched into one turn while the parent is busy, so one finish doesn't mean one
  turn each.
- **Size:** a result longer than about 20k characters is cut, with a note that the full transcript is available.

## Data model

- New migration: a `conversations.parent_id` column (nullable FK, on delete cascade) and `conversations.kind`
  (`chat`, or `subagent`).
- Subagents are ordinary conversations otherwise: their own sessions, `sessions.backend` and message rows, so
  `AgentRuntime`, the backends, the recap, usage and the transcript all work unchanged.
- Each parent's running subagents go into `conversations.background`, the entries Claude Code's background tasks
  already use, with `kind: "subagent"`. Then:
  - the parent counts as running,
  - push and notification rules hold the "done" reply,
  - the reaper and the deploy wait treat them as tasks,
  - ephemeral expiry skips the parent.

## Context

- **Built by `AgentRuntime._build` for the caller's topic:** the same instructions, TOPIC.md chain, notes index,
  skills, grants, folders and policy (`agy_policy`, the Claude rules). Codex is refused on Claub's generated config,
  exactly as for a conversation.
- **Not given:**
  - the parent's transcript, unless `fork` is set (then it reuses the backend-switch recap code);
  - schedules, `continue_here` and reach tools, which are left out or made inert (a subagent doesn't schedule or
    message the user);
  - the `subagents` server itself.
- **Brief note in the prompt:** "You are a subagent of conversation X. Your final message goes back to it verbatim.
  Nobody else reads it."
- **Same working folder as the parent, and no isolation is enforced** (the owner, 2026-12-15: not now, not later). The parent's prompt tells the subagent how to share the work (separate files, its own worktree, read-only), as with Claude Code's subagents. Claub adds no locks, worktrees or file rules for subagents.

## Visibility (protocol bump; web and Android)

- **Lists:** subagent conversations are never in Recent or topic lists, and never push or badge (the `derive` rules
  `ephemeral` already uses).
- **In the parent's chat:**
  - the tool call shows as a **subagent card**: the description, the model chip, a live status (running, done,
    failed, stopped), and a tap that opens the subagent's transcript read-only;
  - a handback shows as a passing notice ("Gemini 4 Neon subagent 'audit deps' finished") before the turn it causes.
- **Wire:** `Conversation.parent_id` and `kind`, a `SubagentFrame` or a background entry carrying `subagent_id`, and
  `GET /conversations/{id}/subagents`.
- **Discord:** subtext lines in the parent's thread. Nothing new to open.

## Lifecycle and failure

- **Restart:** subagent processes die with Claub. At the next start, every subagent that was running hands back
  `interrupted`, in one turn, together with the existing restart wake. The parent can `message_subagent` it to
  resume (the session is kept, so Claude resumes it and ACP backends get a recap).
- **Parent stopped by the user:** this does *not* stop its subagents. They are background work, as in Claude Code. A
  parent deleted or closed: its subagents are stopped and cascade-deleted.
- **Expiry:** a subagent quiet for a day, with the parent idle, is deleted like an ephemeral conversation
  (transcripts too).
- **Process pool:** a subagent takes a `runtime.max_processes` slot. A running one counts as busy, and an idle one is
  evicted first.
- **Usage meters and limits:** usage counts against its own provider, and a usage-limit error hands back `failed`
  with that message.
- **Remote and machine topics:** they run where the topic runs, the same as a conversation does.

## Tests (TDD)

- Server:
  - `test_subagents.py`: start, list, the handback turn when the parent is idle, a steer when it's busy, batching,
    stop, depth 1, the concurrency cap, a restart → `interrupted`, the cascade on delete, expiry;
  - backend routing for an `agy` and a Codex subagent on the fakes;
  - wire conformance.
- Web e2e: the card and opening the transcript. Android: a Robolectric test of the card on the fake.

## Out of scope (v1)

Nested subagents, inline/blocking mode (rejected by the owner), and a subagent asking the user
anything.

## As built (2026-12-16)

Code: `subagents.py` (`Subagents`, owned by `ClaubCore.subagents`), `subagents_server.py` (the harness server at
`/subagents/mcp`), `app_v2/conversations.py` (the two GET routes), schema 22, protocol 2.35. Tests: `bot/tests/test_subagents.py`,
conformance `cases/test_i_subagents.py` (on the fake, feature `subagents`).

Where it differs from the design above:

- **No `conversations.kind` column.** A subagent is a conversation of origin `subagent` (added to `ORIGINS` and
  `HIDDEN_ORIGINS`, so `hidden = 1`) with `parent_id` set; `parent_id` alone tells a subagent apart. It is always
  `ephemeral`, so the existing expiry deletes it a day after it went quiet; `Conversations.expired` also waits while its
  parent is running or has background entries. Deleting a parent deletes its subagents (and returns their sessions, so
  their transcripts go too).
- **The card is the record.** The parent gets one `subagent` notice per subagent (`messages.notice = 'subagent'`,
  `messages.subagent` the card JSON `{id, description, model, status, started_at, ended_at, summary, prompt}`), stored in
  the parent whatever its connector, and updated in place with a new `seq` as the status changes (like a `secret`
  notice). `list_subagents`, `GET /conversations/{id}/subagents` and the restart's `interrupted` all read and write it.
  A Discord parent also gets a passing note line.
- **Wire:** no `Conversation.parent_id`/`kind` (subagents are never in a list, so no client needs them) and no
  `SubagentFrame`: `Message.subagent` (`Subagent`), `MessageKind` `subagent`, `BackgroundTask.kind` `subagent` (its `id`
  the subagent's), `GET /conversations/{id}/subagents` (`SubagentList`) and `GET /conversations/{id}/subagents/{subagent}`
  (`SubagentTranscript`: the card and what was said in it, the said text as `Message.text`), capability `subagents`.
- **Concurrency cap** is `subagents.MAX_RUNNING = 4`, a constant, not a `claub.yaml` key.
- **The subagent's turns** run with kind `subagent` (priority `chat`): the usage limit hands back `failed` instead of
  scheduling a resume. The prompt starts with a one-line brief ("you are a subagent of conversation X …"); the
  transcript keeps the prompt as the agent gave it. `fork` puts the parent's recap (the backend-switch recap) between
  the brief and the prompt.
- **Background entries:** `AgentRuntime.extra_background` merges the running subagents into the parent's stored
  `background` next to its own process's tasks (`refresh_background` rewrites them when one starts or ends), so the
  parent is Running, its "done" push is held, ephemeral expiry skips it, and a restart's wake lists each interrupted
  subagent with a hint that `message_subagent` resumes it (`continuations.restart_wake_prompt`). A subagent's own
  stored background tasks are cleared at start instead of waking it. The deploy already waits for a running subagent,
  whose process is busy.
- **Handback:** `runtime.steer` into the parent's running turn when it can; else queued per parent and run by one
  delivery task as `ScheduledTurns.turn_in_conversation(kind="subagent", wake=…)`, after waiting for the parent's
  running or queued turn, so results that finish meanwhile go in one turn. A turn a subagent's process runs on its own
  (its own background task's notification) hands back too (`ClaubCore.post_unprompted`), never posts as a new
  conversation; a dead subagent process is only logged.
- **Trash** stops the parent's running subagents (`Subagents.stop_all_of`); they are deleted with the parent when the
  parent itself is deleted.
