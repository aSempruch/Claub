# Claub App Server (Stage 2, server side) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give Claub a second connector for Alan's Android app: core routing across connectors, core-served history, escalating reminders, FCM push, app calls and side-button quick questions. Discord-only instances see no change.

**Architecture:** First, finish the Stage 1 boundary:
- the core holds several connectors, routes each conversation to its owner and sends agent-started conversations to an outreach connector;
- the core decides how a turn ends, and connectors only render the outcome.

Then add connector-neutral core modules: `history.py` (messages as shown), `reach.py` (reminders, steps, settings, escalation math) and `push.py` (FCM). On top of them, `app_connector.py` serves the HTTP and WebSocket protocol in `docs/app-protocol.md`, `app_voice.py` carries call audio as a `VoiceEndpoint`, and `speech.py` (extracted from `voice.py`) handles quick questions. Agents get `reach_user` and `list_reminders` through a new `reach` MCP server, mounted only when the app connector is enabled.

**Tech Stack:** Python 3.12, Starlette and uvicorn (already used), FastMCP, aiohttp (voice server), SQLite (stdlib), `google-auth` (new; FCM OAuth), `audioop` (resampling), pytest and pytest-asyncio, uv.

**Spec:** `docs/superpowers/specs/2026-11-07-claub-app-and-connectors-design.md` ("Carried into Stage 2", "Reaching Alan", "Reaching an agent", "Voice calls in the app", "The Android app" protocol needs, "Connectivity", "How we'll know it works, Stage 2"). **Protocol:** `docs/app-protocol.md`. The app connector implements it exactly; any deviation changes the doc in the same commit.

## Global Constraints

- **Discord-only instances (Riley, Sam, Kim) see no change.** Messages, threads, prompts, slash commands and voice behave as before, and they get no `reach` server and no app port. Alan's Discord behaves as before, except that agent-started conversations move to the app once a device is registered (spec: "Where agent-started conversations go").
- **The HTTP API (Home Assistant) keeps posting in Discord.** Voice-channel joins (`join_voice_channel`) stay in Discord. `notify` texts (agent died, scheduled task failed, auth) go to the primary connector (Discord).
- **One path, no compatibility layers.** No aliases. Moved and renamed names change their callers and docs in the same task.
- **Core modules contain no `import discord` and no `voice_recv`:** `agent_runtime.py`, `claub_core.py`, `connector.py`, `voice.py`, `history.py`, `reach.py`, `push.py`, `speech.py`, `reach_server.py`, `app_connector.py`, `app_voice.py`.
- **Steps are ordered:** `quiet < bubble < nag < call`.
- **Reach defaults:**
  - Ceiling when unset: `nag`.
  - Escalation: `bubble_to_nag_s=3600`, `nag_to_call_s=3600`, `nag_repeat_s=1800`, `snooze_s=1800`, `ring_s=45`.
  - A declined call counts as a snooze. An unanswered call is retried once after `nag_repeat_s`, then the reminder stays open at its step with no more calls.
- **Storage:** reach state and settings live in `/claub/data/app.sqlite3`, never in `claub.yaml`.
- **Secrets stay in the deploy environment only:** `CLAUB_APP_TOKEN`, and the FCM service-account JSON at `CLAUB_FCM_CREDENTIALS` (a path). Never in the repo or the vault.
- **The app connector is enabled by `app: {enabled: true}` in `claub.yaml`** and listens on `CLAUB_APP_PORT` (default 9420) on 0.0.0.0. If it is enabled without `CLAUB_APP_TOKEN`, startup fails with `RuntimeError("app.enabled needs CLAUB_APP_TOKEN")`.
- **Log lines `deploy-all.sh` parses keep their text** (`Discord connected as`, `Voice session started|ended for`, `send_message start|done (agent=`).
- **Tests:** `cd bot && uv run --extra dev pytest tests/ -q --ignore=tests/test_integration.py` passes after every task. Unit tests never start a real CLI, never reach FCM, and never reach the voice server.
- **Style:** existing style (`from __future__ import annotations`, module loggers, docstrings that say why). Deploy only through `~/docker/claub-shared/deploy-all.sh` after a fast-forward merge to local `main`. Never push.

## Review Focus

1. **A reminder acted on from the phone while the escalation loop is about to fire** must not escalate after the action. Pinned by `test_action_before_due_escalation_wins` (Task 5).
2. **Quiet hours begin while a reminder sits at `nag`.** It must not ring a call during quiet hours, and it resumes after them. Pinned by `test_quiet_hours_cap_escalation_and_resume` (Task 4).
3. **The phone reconnects after missing events.** Replay from `after_seq` returns exactly the missed events, and a gap beyond the buffer says `replayed: false`. Pinned by `test_events_replay_or_report_gap` (Task 9).
4. **A Discord conversation ID reaches the app connector, or the reverse.** It is refused, not crashed. Pinned by `test_foreign_conversation_routes_to_its_owner` (Task 2) and `test_app_rejects_discord_ids` (Task 8).
5. **A call starts while a Discord voice call runs**, or the reverse. This returns `409` or "in use", and the other call keeps running. Pinned by `test_second_call_is_refused_either_way` (Task 10).

## File Structure

| File | Responsibility |
|---|---|
| `connector.py` (modify) | `Request`, `VoiceCall`, `TurnOutcome`, `Connector` protocol (gains `deliver_reach`, `outreach_ready`) |
| `claub_core.py` (modify) | Connector routing (`attach(…, primary=)`, `owner`, `outreach`), `run_conversation_turn`, reach engine and escalation loop, app-call start |
| `file_sender.py` (modify) | `extract_files` returns paths. The Discord connector wraps them in `discord.File`. |
| `history.py` (create) | `HistoryStore`: app conversations, messages (`seq`), attachments, in `app.sqlite3` |
| `reach.py` (create) | `Step`, `Reminder`, `Settings`, `ReachStore` (same database), escalation math (`next_step`, `effective_ceiling`) |
| `push.py` (create) | `PushSender` protocol, `FcmSender`, `NoPush` |
| `reach_server.py` (create) | FastMCP `reach` server: `reach_user` and `list_reminders` (`X-Agent-Name`) |
| `speech.py` (create, from `voice.py`) | `SttStream` (moved), `TtsStream` (extracted from `VoiceSession._speak`), frame conversion `to_phone(pcm48s)` / `from_phone(pcm16m)` |
| `app_connector.py` (create) | `AppConnector`: Starlette app (REST + `/events` + `/ask`), the Connector methods, the event hub |
| `app_voice.py` (create) | `AppCallEndpoint` and `AppCallAudio` (`VoiceEndpoint`/`VoiceAudio` over the call socket) |
| `claub_config.py`, `config.py` (modify) | `app.enabled` |
| `main.py` (modify) | Builds and attaches `AppConnector` when it is enabled |
| `scripts/app-client/claub_app_client.py` (create) | A scripted protocol client for verification. It reads WAV in and writes WAV out. |
| `docs/app-protocol.md` (exists), `.gitignore` (`!/docs/app-protocol.md`), `AGENTS.md`, `example-claub/README.md` | Contract and docs |
| Tests: `test_connector_routing.py`, `test_history.py`, `test_reach.py`, `test_reach_engine.py`, `test_push.py`, `test_reach_server.py`, `test_app_connector.py`, `test_app_voice.py`, `test_speech.py`; `tests/fakes.py` gains `FakePush` and `FakeConnector` (moved from `test_claub_core.py`) | |

---

### Task 1: The core decides how a turn ends

**Files:** Modify `connector.py`, `claub_core.py`, `discord_connector.py`, `file_sender.py`. Test: `test_claub_core.py`, `test_discord_connector.py`.

**Interfaces:**

- Produces, in `connector.py`:

```python
@dataclass(frozen=True)
class TurnOutcome:
    status: str                      # "replied" | "steered" | "dropped" | "failed"
    text: str = ""                   # the reply without [FILE:] markers (replied), or the notice to show (failed)
    files: tuple[Path, ...] = ()     # readable files the reply attached
    raw: str = ""                    # the reply as the agent wrote it (replied)
```

- Produces, in `ClaubCore`:

```python
async def run_conversation_turn(self, agent: str, conv: str, content: str, *, kind: str,
                                said: str | None = None, steerable: bool, label: str | None = None,
                                on_tool=None, on_narration=None, on_text=None) -> TurnOutcome
```

  It steers when `steerable` and `runtime.steer(...)` succeeds, which gives `steered`. Otherwise it runs `runtime.run_turn(..., clear_count=runtime.clear_count(conv))`, which ends one of these ways:
  - `Cleared` → `dropped`.
  - `AuthenticationError` → `failed` with `runtime.authentication_message()`.
  - `RuntimeError e` → `failed`, with text `f"Agent stalled on the {label}: {e}"` when there is a label and `f"Agent stalled: {e}"` without one. These are today's texts, byte for byte.
  - Otherwise `replied`, with `extract_files(result)` applied.
  - The log lines move with this code.
- `AgentRuntime.run_turn` gains `on_text: Callable[[str], None] | None = None`, passed to `process.send_message`.
- `file_sender.extract_files(text) -> tuple[str, list[Path]]`. `DiscordConnector._send_chunked` builds the `discord.File`s itself.
- `DiscordConnector._run_request_turn` and `_handle_agent_message` call `core.run_conversation_turn` and only render the outcome: the steered reaction plus `_split_tool_progress`, posting a notice, or `_deliver_result`. There are no exception handlers for turn errors left in the connector.

- [ ] **Step 1: Write the failing tests** in `test_claub_core.py`:
  - `test_turn_outcome_replied_extracts_files`: the reply contains `[FILE:/tmp/x.txt]` and the file exists; expect `files == (Path("/tmp/x.txt"),)` and the marker gone from `text`.
  - `test_turn_outcome_failed_keeps_stalled_text`: `run_turn` raises `RuntimeError("boom")` with `label="message from main"`; expect `text == "Agent stalled on the message from main: boom"`.
  - `test_turn_outcome_dropped_after_clear`.
  - `test_turn_outcome_steered`.

  In `test_discord_connector.py`, the existing stalled, auth and `/clear` tests must still pass unchanged.
- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_claub_core.py -k turn_outcome -v`. Expected: `AttributeError: … run_conversation_turn`.
- [ ] **Step 3: Implement** `TurnOutcome`, `run_conversation_turn`, the `on_text` pass-through and the `extract_files` change. Then switch both Discord call sites.
- [ ] **Step 4: Run the full suite.** Expected: PASS. Then run `grep -n "except Cleared\|except AuthenticationError" bot/src/claude_assistant/discord_connector.py`. Expected: no output.
- [ ] **Step 5: Commit.** `git commit -am "Decide turn outcomes in the core; connectors render them"`

### Task 2: Several connectors, routed by owner and outreach

**Files:** Modify `claub_core.py`, `connector.py`, `discord_connector.py`, `voice.py` (protocol docstrings and comments), `main.py`, `tests/fakes.py`. Test: `test_connector_routing.py` (create), `test_claub_core.py`.

**Interfaces:**

- `ClaubCore.attach(connector, *, primary: bool = False)`. Exactly one connector must be primary (Discord). `start()` raises `RuntimeError` if none or two are primary.
- Properties and methods on `ClaubCore`:
  - `primary -> Connector`
  - `owner(conversation_id: str) -> Connector`: the first connector whose `owns()` is true, otherwise raises `KeyError`.
  - `outreach -> Connector`: the first non-primary connector whose `outreach_ready()` is true, otherwise `primary`.
- `Connector` protocol gains `def outreach_ready(self) -> bool` (Discord: False). Task 5 adds `deliver_reach`.
- Routing, after this task:

  | Flow | Goes to |
  |---|---|
  | `post`, `has_conversation`, the debrief `post`, compaction notes | `owner(id)` |
  | `run_request(conversation_id=x)` | `owner(x)` |
  | `run_request(conversation_id=None)` for an agent message | `outreach` |
  | API submit, `join_voice`, `notify` | `primary` |
  | `handle_scheduled`, `handle_heartbeat_escalation`, `post_new_conversation` in the voice debrief without a conversation | `outreach` |

  `reachable()` is checked on the connector the flow goes to.
- `ClaubCore.connector` is removed: every flow names its route. `run()` runs every attached connector's `run()` concurrently, and stops when the primary's returns. `_shutdown_then_close` closes them all.
- `DiscordConnector._voice_call_thread` uses the current conversation only `if thread_id is not None and self.owns(thread_id)`.
- In `voice.py`, the `VoiceEndpoint` docstring states the frame format (20 ms, 48 kHz, 16-bit stereo, 3840 bytes) and the requirement that the endpoint cancels echo. "Discord" wording leaves `voice.py`'s comments.
- `FakeConnector` moves to `tests/fakes.py` with parameters `name` and `owns_prefix`.

- [ ] **Step 1: Write the failing tests** in `test_connector_routing.py`:
  - `test_foreign_conversation_routes_to_its_owner`: two fakes, `discord` (digits) and `app` (`app-`). Posting to `"app-1"` reaches the app fake, and to `"42"` reaches the Discord fake. `owner("x")` raises `KeyError`.
  - `test_outreach_prefers_a_ready_app`: the app fake's `outreach_ready` is True → scheduled posts reach the app. It is False → they reach Discord.
  - `test_api_and_voice_join_stay_primary`.
  - `test_exactly_one_primary`.
  - `test_voice_thread_ignores_foreign_ids`: `runtime.current_conversation_id` is `"app-1"`, so `prepare_voice_call` opens a new Discord thread and doesn't raise `ValueError`.
- [ ] **Step 2: Run them and confirm they fail.** Expected: `TypeError: attach() got an unexpected keyword argument 'primary'`.
- [ ] **Step 3: Implement the routing.** `main.py` uses `core.attach(discord, primary=True)`. Update `test_claub_core.py` and `test_discord_connector.py` fixtures the same way.
- [ ] **Step 4: Run the full suite.** Expected: PASS. Then run `grep -n "self.connector\b" bot/src/claude_assistant/claub_core.py`. Expected: no output.
- [ ] **Step 5: Commit.** `git commit -am "Route conversations to their connector; outreach for agent-started ones"`

### Task 3: `HistoryStore`

**Files:** Create `history.py`. Test: `test_history.py`.

**Interfaces:**

- `HistoryStore(path: Path)` opens `app.sqlite3` in WAL mode. Its tables:
  - `conversations(id PK, agent, kind, title, started_at, updated_at)`
  - `messages(seq INTEGER PK AUTOINCREMENT, conversation, agent, role, text, at, reminder_id)`
  - `attachments(id PK, message_seq, name, mime, size, path)`
- Methods:
  - `new_conversation(agent, kind, title=None) -> str`, which returns `"app-" + uuid4().hex[:12]`.
  - `set_title(id, title)`.
  - `add_message(conversation, agent, role, text, attachments: list[str] = (), reminder_id=None) -> Message`. It bumps `updated_at`. `attachments` are IDs from `add_attachment`.
  - `add_attachment(name, mime, path: Path) -> Attachment`, with id `"f_" + hex12`. The file is copied under `<data>/app-files/<id>/<name>`.
  - `conversations(agent=None, limit=50, before=None)`, `messages(conversation, after_seq=0, limit=200)`, `conversation(id)`, `attachment(id) -> (Attachment, Path) | None`, `last_seq() -> int`.
- `Message`, `Conversation` and `Attachment` are frozen dataclasses with `to_json()` giving exactly the protocol's shapes.

- [ ] **Step 1: Write the failing tests:**
  - `test_messages_have_increasing_seq_and_round_trip_json` checks the JSON keys equal the protocol's `Message` keys.
  - `test_conversations_newest_first_with_last_message`.
  - `test_attachment_copied_and_served`.
  - `test_after_seq_pages`.
- [ ] **Step 2: Run them and confirm they fail.** Expected: `ModuleNotFoundError`.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit.** `git add bot/src/claude_assistant/history.py bot/tests/test_history.py && git commit -m "Add the app's message history store"`

### Task 4: Reach model and escalation math

**Files:** Create `reach.py`. Test: `test_reach.py`.

**Interfaces:**

- `class Step(IntEnum): QUIET=0; BUBBLE=1; NAG=2; CALL=3`, with `Step.parse(s)` and `.label`.
- `@dataclass Reminder`, with the protocol fields plus `call_attempts: int` and `last_delivered_step: Step | None`. `to_json()` gives exactly the protocol's shape.
- `@dataclass Settings(favorites, ceilings: dict[str, Step], quiet_hours: QuietHours | None, escalation: Escalation)`, with `Escalation`'s defaults from Global Constraints. It has `to_json()` and `merged(patch: dict) -> Settings`, which applies the PATCH rule from the protocol.
- `effective_ceiling(settings, agent, now: datetime) -> Step` returns the agent's ceiling (default `NAG`), lowered to `quiet_hours.ceiling` inside quiet hours (the hours read on `quiet_hours.timezone`).
- `due(reminder, settings, now: float) -> Step | None` gives the step to deliver now, or None. Its rules:
  - A non-reminder, or a closed or snoozed reminder still in its snooze, gives None.
  - A snooze that ended gives a re-delivery at the same step.
  - At `next_escalation_at`, it gives `min(step + 1, top_step, ceiling)` when that is above `step`.
  - At NAG (top or capped), it re-delivers every `nag_repeat_s`.
  - At CALL, an unanswered call is retried once.
- `schedule_next(reminder, settings, now) -> None` sets `next_escalation_at` from the step's delay.
- `ReachStore(path)` uses the same `app.sqlite3` (`reminders` table with JSON columns, plus `settings` and `devices` tables). Methods:
  - `create(agent, conversation_id, text, step, top_step, reminder) -> Reminder`, with id `"r_" + hex6`.
  - `get`, `update`, `open()`, `recent(days=7)`, `for_agent(agent, days=7)`.
  - `settings()` and `save_settings(s)`.
  - `devices() -> list[Device]`, `put_device(device_id, fcm_token, name)` and `remove_device(device_id)`.

- [ ] **Step 1: Write the failing tests:**
  - `test_steps_order_and_parse`.
  - `test_default_ceiling_is_nag`.
  - `test_escalates_bubble_to_nag_after_delay`.
  - `test_top_step_caps_escalation`.
  - `test_ceiling_caps_escalation`.
  - `test_quiet_hours_cap_escalation_and_resume`: at NAG with top CALL, inside 23:00-07:00 with ceiling BUBBLE, no CALL is due. After 07:00, CALL is due.
  - `test_nag_repeats`.
  - `test_snooze_redelivers_same_step`.
  - `test_unanswered_call_retried_once`.
  - `test_settings_patch_merges_ceilings_and_escalation`.
  - `test_store_round_trip`.
- [ ] **Step 2: Run them and confirm they fail.** Expected: `ModuleNotFoundError`.
- [ ] **Step 3: Implement.** `due` and `schedule_next` are pure; they take `now` and do no I/O.
- [ ] **Step 4: Run the tests.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "Add reminders, steps, settings and escalation rules"` (staging the new files)

### Task 5: The reach engine in the core

**Files:** Modify `claub_core.py`. Test: `test_reach_engine.py`.

**Interfaces:**

- `ClaubCore.__init__` gains `reach: ReachStore | None = None` and `history: HistoryStore | None = None`. Both are None on Discord-only instances.
- `async reach_user(self, agent, message, *, step: Step, reminder: bool, top_step: Step | None) -> Reminder`.
  - It writes the message into the agent's current outreach conversation when `runtime.current_conversation_id(agent)` is owned by `outreach`. Otherwise it opens a new conversation through `outreach.post_new_conversation(..., kind="reminder")`.
  - It stores the reminder, then calls `outreach.deliver_reach(agent, reminder)` at `min(step, ceiling)`.
  - `top_step` defaults to `step` for non-reminders, and to `max(step, NAG)` for reminders.
- `async reminder_action(self, reminder_id, action: str, seconds: float | None = None) -> Reminder`:
  - `done`, `skip`: close it, cancel delivery, record the outcome.
  - `snooze`: `snoozed_until = now + seconds`.
  - `decline`: snooze, and record `declined`.
  - `seen`: record only.
  - `replied`: called by the app connector on a reply in the reminder's conversation.

  Every action happens under `self._reach_lock`, the same lock the loop holds.
- `_escalate_reminders()` is a loop every 30 s, started in `start()` when `reach` is set. Under `_reach_lock`, for each open reminder whose `due(...)` returns a step:
  1. Deliver it.
  2. Record `escalated` or `delivered`.
  3. Run `schedule_next`.
  4. When the step is CALL, `start_app_call(agent, reminder)` (Task 10). Until Task 10 lands, the call step is delivered through `deliver_reach` as a NAG.
- `reminder_outcomes(agent) -> list[dict]` returns `reach.for_agent(agent)` as JSON, for `list_reminders`.
- `Connector` protocol gains `async def deliver_reach(self, agent: str, reminder: Reminder) -> None`. Discord raises `NotImplementedError`; nothing calls it there, because the reach server isn't mounted on Discord-only instances.

- [ ] **Step 1: Write the failing tests** with `FakeConnector(name="app", owns_prefix="app-")`, which is outreach-ready and records `deliver_reach`, and a fake clock (`monkeypatch` `time.time`):
  - `test_reach_user_opens_a_reminder_conversation`.
  - `test_reach_user_in_current_app_conversation_posts_there`.
  - `test_ceiling_caps_first_delivery`.
  - `test_loop_escalates_due_reminders`.
  - `test_action_before_due_escalation_wins`: an action and the loop race under the lock. A `done` that lands first means no delivery.
  - `test_decline_is_a_snooze_with_outcome`.
  - `test_outcomes_listed_for_agent`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -am "Escalate reminders from the core"`

### Task 6: The `reach` MCP server and `app` config

**Files:** Create `reach_server.py`. Modify `claub_config.py`, `config.py`, `claub_core.py` (mount), `example-claub/README.md`. Test: `test_reach_server.py`, `test_claub_config.py`.

**Interfaces:**

- **Config:** `claub.yaml` gains a top-level `app: {enabled: bool}` (default false), validated like other sections, and `AssistantConfig.app_enabled: bool`.
- **The server:** `create_reach_server(core) -> FastMCP` named `reach`, served at `/reach/mcp` on the existing MCP app (via `combine_mcp_apps`'s mount list) only when `config.app_enabled`. The agent comes from `X-Agent-Name`, as in `memory_server.py`. Its tools:
  - `reach_user(message: str, step: str = "bubble", reminder: bool = False, top_step: str | None = None) -> str`.
    - Its description says:
      - a reminder asks the user to do something and climbs until they act;
      - otherwise the message arrives once at the step;
      - in a scheduled or heartbeat turn, reply `[NO_POST]` after calling it.
    - It returns `f"Sent as {kind} {reminder.id} at {delivered_step}."` and validates step names.
  - `list_reminders(days: int = 7) -> str`, a JSON list of the agent's reminders and their outcomes.
- **README:** add an `app` row to the config table and a short "App connector" section: `CLAUB_APP_TOKEN`, `CLAUB_APP_PORT`, `CLAUB_FCM_CREDENTIALS`, the compose port publish, and granting `reach` in `mcp_servers`/`tools.mcp.allow` (`url: http://localhost:9400/reach/mcp`, header `X-Agent-Name: ${CLAUB_AGENT_NAME}`).

- [ ] **Step 1: Write the failing tests:**
  - `test_app_section_parses_and_defaults_off`.
  - `test_reach_tools_call_core_with_agent_from_header`.
  - `test_reach_server_not_mounted_without_app`.
  - `test_bad_step_is_an_error_string`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 7: Push

**Files:** Create `push.py`. Modify `bot/pyproject.toml` (`google-auth`), `tests/fakes.py` (`FakePush`). Test: `test_push.py`.

**Interfaces:**

- `class PushSender(Protocol): async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str`, which returns `"ok"`, `"unregistered"` or `"error"`.
- `FcmSender(credentials_path: Path, http: aiohttp.ClientSession)` loads the service account with `google.oauth2.service_account.Credentials`. Its scope is `https://www.googleapis.com/auth/firebase.messaging`, and it refreshes its token in a worker thread (`asyncio.to_thread`).
  - It POSTs to `https://fcm.googleapis.com/v1/projects/{project_id}/messages:send` with this body:

    ```json
    {"message": {"token": "…", "data": {…},
                 "android": {"priority": "high", "ttl": "<ttl_s>s"}}}
    ```

  - A 404 or 410, or `UNREGISTERED`, gives `"unregistered"`.
- `NoPush` logs once and returns `"error"`. It is used when `CLAUB_FCM_CREDENTIALS` is unset.
- `push_to_devices(sender, store: ReachStore, data, ttl_s) -> None` sends to every device and removes the unregistered ones.

- [ ] **Step 1: Write the failing tests** with a fake HTTP transport (an `aiohttp` test server, or a stubbed session) and stubbed credentials:
  - `test_fcm_payload_shape`: high priority, string data, ttl.
  - `test_unregistered_token_removes_device`.
  - `test_no_credentials_uses_nopush`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.** Add `google-auth` to the dependencies and run `uv lock`.
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 8: `AppConnector` REST and Connector methods

**Files:** Create `app_connector.py`. Modify `main.py`. Test: `test_app_connector.py`.

**Interfaces:**

- `AppConnector(core, *, token: str, port: int, history: HistoryStore, reach: ReachStore, push: PushSender)`, with `name = "app"`.
  - `owns(id)` is `id.startswith("app-")`.
  - `reachable(agent)` is true for configured agents.
  - `outreach_ready()` is `bool(reach.devices())`.
  - `run()` serves `self.app` (Starlette) with uvicorn on 0.0.0.0:`port`. `close()` stops it.
- Every REST endpoint in `docs/app-protocol.md`, with these rules:
  - **Auth:** `hmac.compare_digest` on `Authorization`. 401 is `{"error": "unauthorized", ...}`.
  - **Messages:** `POST /conversations` and `POST /conversations/{id}/messages` store the user `Message` and return 202 right away. In a background task they run `core.run_conversation_turn(agent, conversation_key(agent, id), text + attachment footer, kind="chat" | "quick", steerable=True, ...)`.
    - A `replied` outcome is stored as an agent `Message`, with the outcome's files added as attachments.
    - A `failed` outcome is stored as a `notice`.
    - `queued` is `runtime.is_busy(agent)` and the busy agent's current conversation is a different one.
    - `steered` is the outcome being `steered`.
    - `spoken: true` adds `"\n\nThe user is listening: answer in one to three plain spoken sentences first."` to the prompt and uses `kind="quick"`.
  - **Attachment footer:** the same text Discord's `download_attachments` footer uses, produced by a new `attachments.footer_for(paths)` that both connectors call. Uploads are saved under `DEFAULT_BASE_DIR / agent / <upload id>/`.
  - **Replies to reminders:** a reply in a reminder's conversation calls `core.reminder_action(id, "replied")`.
  - **Connector methods:**
    - `run_request(...)` stores `request.shown` as a `user` message (a `notice` for agent and API shown headers), then runs the turn the same way.
    - `post_new_conversation(agent, key, text, *, kind, title_source)` creates the history conversation, rekeys `key` to `conversation_key(agent, new_id)`, stores an agent message, titles it with `thread_titles.generate_title(title_source, core.small_model, backend)`, and returns the new key.
    - `post`, `has_conversation`, `notify` (stores a notice in the agent's latest conversation).
    - `deliver_reach(agent, reminder)` pushes `type=reminder` (with `step`) to the devices and emits the `reminder` event.
    - `prepare_voice_call` and the call endpoints are added in Task 10.
  - **Push for ordinary messages:** every stored agent message pushes `type=message`, unless a connected events client said `foreground` with that conversation (Task 9).
- `main.py`: when `config.app_enabled`:
  - read `CLAUB_APP_TOKEN` (or raise the Global Constraints error) and `CLAUB_APP_PORT`;
  - build `HistoryStore` and `ReachStore` on `data/app.sqlite3`;
  - build `FcmSender` or `NoPush`;
  - pass `reach` and `history` to `ClaubCore`;
  - `core.attach(app)` (not primary).

- [ ] **Step 1: Write the failing tests** with Starlette's `TestClient`, a fake runtime turn and `FakePush`:
  - `test_requires_token`.
  - `test_agents_list_shape`.
  - `test_new_conversation_runs_a_turn_and_stores_reply`.
  - `test_busy_agent_reports_queued`.
  - `test_upload_then_attach_adds_footer`.
  - `test_agent_file_becomes_attachment`.
  - `test_failed_turn_is_a_notice`.
  - `test_reply_to_reminder_marks_replied`.
  - `test_reminder_actions_endpoint`.
  - `test_settings_patch`.
  - `test_device_register_makes_outreach_ready`.
  - `test_app_rejects_discord_ids`: `/conversations/12345/messages` → 404.
  - `test_enabled_without_token_fails`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 9: The events socket

**Files:** Modify `app_connector.py`. Test: `test_app_connector.py`.

**Interfaces:**

- `EventHub` holds the last 1000 events, each `{"seq": n, ...}`. Its `seq` is the history `seq` for `message` events and an in-memory counter that continues from `history.last_seq()` for the rest.
  - `publish(event: dict) -> None`.
  - `subscribe(after_seq: int | None) -> tuple[bool, list[dict], asyncio.Queue]`.
- `GET /events` (WebSocket) authenticates on the upgrade, sends `hello`, replays, then streams. It accepts `foreground` frames.
- Events are published from:
  - message storage (`message`);
  - conversation create and title (`conversation`);
  - turn start, queue and end (`turn`);
  - reminder changes (`reminder`);
  - `ToolProgress`, given an `_ActivitySink` whose `send(text)` returns an object whose `edit(content)` publishes `activity`. `close()` publishes `final: true`.

- [ ] **Step 1: Write the failing tests:**
  - `test_events_stream_new_messages`.
  - `test_events_replay_or_report_gap`.
  - `test_activity_events_replace_per_conversation`.
  - `test_foreground_suppresses_push`.
  - `test_events_require_token`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 10: App calls

**Files:** Create `speech.py` (frame conversion only in this task), `app_voice.py`. Modify `app_connector.py`, `claub_core.py`. Test: `test_app_voice.py`, `test_speech.py`.

**Interfaces:**

- In `speech.py`:
  - `from_phone(pcm: bytes) -> bytes` converts 640 bytes of 16 kHz mono into 3840 bytes of 48 kHz stereo (`audioop.ratecv` + `tostereo`, with the ratecv state kept per stream). `FrameConverter` holds that state.
  - `to_phone(pcm: bytes) -> bytes` is the reverse.
- `AppCallEndpoint(call_id, hub, ring_s)` implements `VoiceEndpoint`:
  - `connect(on_audio)` waits up to `ring_s` for `attach(ws)` (the call audio socket opening), then returns `AppCallAudio`. On timeout it raises `NoAnswer`. `decline()` makes `connect` raise `Declined`.
  - `post_activity(text)` publishes `activity` for the call's conversation.
  - `present()` is socket-open.
- `AppCallAudio` implements `VoiceAudio`. `play(source, after)` runs a task that reads a frame every 20 ms, converts it with `to_phone` and sends it, and calls `after(None)` at the end of the source. It also implements pause, resume, `stop_playing`, `stop` and `disconnect` (sends `ended`, closes).
- `ClaubCore.join_voice(agent, prompt, *, via: Connector | None = None)` defaults to `primary`. It is the one entry point for every call, so the single `_voice_session` slot covers app and Discord calls alike: "in use" when it is taken.
- `AppConnector.prepare_voice_call(agent, prompt) -> VoiceCall` creates the endpoint and the conversation (the current app conversation if there is one, else a new `voice` conversation).
- `POST /calls` (the user calls) runs `core.join_voice(..., via=app)` in a background task with the prompt `"[The user started a voice call from the app]"`. It returns 201 with the IDs right away, or 409 when the slot is taken.
- `ClaubCore.start_app_call(agent, reminder)`:
  - pushes `type=call`;
  - joins with the prompt `f"[You are calling the user about this reminder: {reminder.text}] Open by telling them why you called."`. The opening is written while the phone rings, as `VoiceSession` already does before `connect`.
  - `NoAnswer` records `unanswered`; `Declined` runs `reminder_action(decline)`.
- `/calls/{id}/audio` (WebSocket): binary frames are converted with `from_phone` and passed to `on_audio`. A `hangup` frame, or the socket closing, makes the core finish the voice session. `POST /calls/{id}/decline` declines.

- [ ] **Step 1: Write the failing tests:**
  - `test_frame_conversion_sizes_round_trip` (640 ↔ 3840 bytes).
  - `test_call_connects_when_socket_attaches`.
  - `test_unanswered_call_raises_noanswer_and_records_outcome`.
  - `test_declined_call_snoozes_reminder`.
  - `test_playback_paces_and_converts`, with a fake clock.
  - `test_hangup_finishes_session`.
  - `test_second_call_is_refused_either_way`: an app call during a Discord voice session → 409, and a Discord join during an app call → "Voice channel is already in use by …".
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.** Wire the reach loop's CALL step to `start_app_call`.
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 11: Quick questions

**Files:** Modify `speech.py` (move `SttStream` here from `voice.py`, extract `TtsStream`), `voice.py`, `app_connector.py`. Test: `test_speech.py`, `test_voice.py`, `test_app_connector.py`.

**Interfaces:**

- `speech.SttStream` moves here verbatim, and `voice.py` imports it.
- `speech.TtsStream(http, url, voice)` gives `feed(text_delta)`, `finish()` and an async iterator of 48 kHz stereo frames. It runs the same `SpeechText` release and sanitizer path `VoiceSession._speak` uses. `VoiceSession._speak` is rewritten on it, keeping the sentence markers it needs for interruption accounting. No change in what a Discord call says or how it times interruptions; `test_voice.py`'s speech tests pass unchanged.
- `GET /ask?agent=` (WebSocket) follows the protocol's quick-question sequence:
  - Phone frames go through `from_phone` into `SttStream`, which ends on `end` or 1.7 s without loud audio (reuse `END_OF_SPEECH_PAUSE_SECONDS` and the loudness check from `voice.py`, moved to `speech.py`).
  - Then `final` and a new `quick` conversation. `queued` is sent when the agent is busy.
  - Then `core.run_conversation_turn(..., kind="quick", on_text=…)`. Deltas go out as `reply_text` and into `TtsStream`, whose frames are sent through `to_phone`.
  - Then `done`.
  - If the socket closes early, the turn continues.

- [ ] **Step 1: Write the failing tests**, with fake STT and TTS servers (`aiohttp.web` test servers answering the voice server's stream protocol, as `test_voice.py`'s fakes do):
  - `test_ask_transcribes_runs_and_speaks`.
  - `test_ask_no_speech_ends`.
  - `test_ask_busy_agent_sends_queued`.
  - `test_ask_socket_closed_early_turn_continues`.
  - `test_tts_stream_releases_sentences`.
- [ ] **Step 2: Run them and confirm they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.**

### Task 12: Protocol client and docs

**Files:** Create `scripts/app-client/claub_app_client.py` (and its `README.md`). Modify `.gitignore` (`!/docs/app-protocol.md`), `AGENTS.md` (architecture: the App connector; a new "App connector" section that points to `docs/app-protocol.md`), and `docs/app-protocol.md` (any corrections found while building).

**Interfaces:**

- `claub_app_client.py` is a stdlib-plus-aiohttp script, run with `uv run --project bot`. Its subcommands are `agents`, `say <agent> <text>` (waits for the reply on `/events`), `history <conversation>`, `reminders`, `act <reminder> <action>`, `settings [--patch JSON]`, `register-device <id> <token>`, `ask <agent> <in.wav> <out.wav>` and `call <agent> <in.wav> <out.wav>`.
- Base URL, token, `CF-Access-*` and `User-Agent` come from `--url`, `CLAUB_APP_TOKEN`, `CF_ACCESS_CLIENT_ID`/`CF_ACCESS_CLIENT_SECRET`, and `ClaubAppClient/1`.

- [ ] **Step 1: Write a smoke test** `test_app_client_against_test_app`. It runs the client's `agents` and `say` against `AppConnector`'s app on an ephemeral port, with a fake turn.
- [ ] **Step 2: Run it and confirm it fails.**
- [ ] **Step 3: Implement the client and update the docs.**
- [ ] **Step 4: Run the full suite.** Expected: PASS. Then run `git check-ignore docs/app-protocol.md`. Expected: no output (tracked).
- [ ] **Step 5: Commit.**

### Task 13: Ship to every instance and verify the app path on the LAN

**Files:**
- Alan's `~/docker/claub/config/claub.yaml`: add `app: {enabled: true}`; add the `reach` server under `mcp_servers` and `tools.mcp.allow: {reach: ["*"]}`.
- His `.envrc` (deploy dir): add `CLAUB_APP_TOKEN`, generated with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Also store it in the MacBook Keychain as `claub-app-token` for the app's setup.
- `~/Claude/docker-compose.override.yml`: publish `"9420:9420"` and pass `CLAUB_APP_TOKEN` and `CLAUB_APP_PORT`.

The instance config is in its own repo; commit it there, but never commit `.envrc`.

- [ ] **Step 1: Run the full suite on the branch.** Expected: all pass.
- [ ] **Step 2: Record the baseline on all four instances.** This is read-only and counts only. Use the Stage 1 script against `conversations(id)` in each archive. It tolerates unreadable archives (Riley's `research` is a known, unrelated corruption) and prints `keys= threads= archived= unreadable=`.
- [ ] **Step 3: Merge and deploy.** Fast-forward local `main`, then run `deploy-all.sh --check`, then `deploy-all.sh`. Expected: four `ok` lines.
- [ ] **Step 4: Check the logs on every instance.** Expected: no `Traceback` or `ERROR`. Alan's instance logs `Starting app connector on 0.0.0.0:9420`; the others don't. Rerun step 2. Expected: identical counts.
- [ ] **Step 5: Run the LAN app checks from the MacBook** with `claub_app_client.py --url http://192.168.10.52:9420`:
  1. `agents` lists 14.
  2. `say researcher "Reply with one word: ok"` gets a reply event, and `history` shows both messages.
  3. Start a reminder: `say main "Use reach_user to send me a reminder with step bubble, reminder true, top_step nag: test reminder"`. Expected: `reminders` shows one at `bubble`.
  4. Escalation: `settings --patch '{"escalation":{"bubble_to_nag_s":60}}'`; within 2 minutes the reminder is at `nag` (event seen). Then `act <id> done`, and restore the setting.
  5. `ask main question.wav answer.wav`, with a WAV of "what time is it" from the voice server's TTS. Expected: `final`, `reply_text`, `done`, and a non-empty `answer.wav`.
  6. `call main hello.wav reply.wav`. Expected: `connected`, audio received, and a debrief message in the call's conversation after hangup.
  7. A real Discord-side API turn, as in Stage 1, still posts in Discord.
- [ ] **Step 6: Report** the deployed commit, the counts and the client transcripts. Push has not run yet: with no device registered and no FCM credentials, `outreach_ready()` is False, so agent-started conversations still go to Discord. Update the vault's Claub note: the app connector, port 9420, `app.sqlite3` and `CLAUB_APP_TOKEN` are material dependency changes.

### Task 14: STOP AND ASK — Cloudflare hostname and Access

- [ ] **Step 1: Ask Alan before changing live Cloudflare config.** The change: on the remotely managed Boston-HomeAssistant tunnel, add ingress `claub.example.com` → `http://192.168.10.52:9420` before the catch-all, a proxied CNAME, and an Access app "Claub App" with a non-identity policy requiring a new service token `claub-android` (1-year expiry). Use the `cloudflare-tunnels` skill and the vault's Cloudflare note. Do nothing until he says yes.
- [ ] **Step 2: After approval, apply it and verify.**
  - Without the token: Access 403.
  - With the token but no bearer: Claub 401.
  - With both: `agents` works over the internet. Check this from a non-LAN path (WireGuard off), with `User-Agent: ClaubAppClient/1`.
- [ ] **Step 3: Store the service token.** It goes in the MacBook Keychain (`claub-cf-access-id`, `claub-cf-access-secret`) for the app's build config. Record the route in the vault's Cloudflare note.

### Task 15: STOP AND ASK — Firebase project

- [ ] **Step 1: Ask Alan to create, or authorize creating, a Firebase project** under his Google account, with an Android app whose package is the Android plan's application ID. Claub needs its service-account JSON, placed at `~/docker/claub/secrets/fcm.json` (gitignored, mounted read-only, with `CLAUB_FCM_CREDENTIALS` pointing at it). The app needs the project's `google-services.json`. Do nothing until he says yes.
- [ ] **Step 2: After setup, redeploy Alan's instance** (`deploy-all.sh --no-build alan`). Register a fake token with `register-device test bogus`, then trigger a reminder. Expected: the log shows FCM `unregistered`, and the device is removed. That proves the auth path end to end without a phone. The real-phone check belongs to the Android plan.

## Self-review notes

- **Spec coverage:**
  - "Carried into Stage 2" → Tasks 1-2.
  - Core-served history → Task 3.
  - Reaching Alan (steps, top step, ceilings, quiet-hours ceiling, timings, outcomes, unlock is app-side, decline as snooze) → Tasks 4-6.
  - Push → Task 7.
  - The app connector (REST, events, uploads, files, stop, new conversation) → Tasks 8-9.
  - Voice calls both ways (opening while ringing) → Task 10.
  - Quick question (spoken, queued when busy) → Task 11.
  - Protocol for the Android plan → `docs/app-protocol.md` plus Task 12.
  - Verification and the separated approvals → Tasks 13-15.
  - App-side requirements (lock-screen auth, Samsung bubbles setting, the assistant role) belong to the Android plan.
- **Decisions on the spec's open points:**
  - **History store:** history lives in a separate `app.sqlite3`, because it holds messages as shown, notices and attachments. The archive stays agent memory.
  - **Marking reminders:** reminders are marked with the `reach_user` tool only, with no reply marker. That gives one path. Unmarked agent-started posts are ordinary messages.
  - **Audio format:** call audio is 16 kHz mono PCM, 640-byte frames, over a WebSocket. There is no Opus.
  - **Calls:** one voice call per instance across app and Discord.
  - **Escalation timings:** they live in Settings, editable from the app, so they're easy to change and verification can shorten them.
  - **Protocol doc:** it is made public through a `.gitignore` exception, the way `docs/voice.md` is.
