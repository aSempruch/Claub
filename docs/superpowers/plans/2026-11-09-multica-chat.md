# Multica Chat in the Claub App: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Alan's Claub app can chat by text with his Multica agents. Claub relays as Alan, polls for replies, stores them as ordinary app messages and pushes them.

**Architecture:**
- A `MulticaClient` (HTTP) and a `MulticaBridge` (agent directory, chat mapping, reply polling) live in the Claub server.
- `AppConnector` routes conversations whose agent name starts with `multica:` to the bridge instead of the agent runtime. Everything after that (history, events, push) is the existing path.
- The Android app only learns three optional `Agent` fields (`source`, `group`, `capabilities`) and hides voice for chat-only agents.

**Tech Stack:**
- Server: Python 3.12, aiohttp, Starlette, sqlite3 and pytest-asyncio. Repo `mac:/Users/you/Claude`; work in the worktree `/Users/you/Claude-claub-app-server`, branch `claub-app-server`.
- App: Kotlin and Compose in `/Users/you/repos/claub-android`.

**Spec:** `docs/superpowers/specs/2026-11-09-multica-chat-design.md` (same repo). Alan approved it on 2026-11-09 and added: "keep it simple, no need for chat migration".

## Global Constraints

- **Text only.** Multica agents never get `/ask`, calls, reminders or reach steps.
- **The app never talks to Multica.** All Multica traffic and credentials stay in the Claub server.
- **Off unless configured.** With no `multica:` block in `claub.yaml`, nothing changes: Riley's, Sam's and Kim's instances behave exactly as before.
- **Secrets come from the environment only:** `CLAUB_MULTICA_TOKEN`, `CLAUB_MULTICA_ACCESS_ID` and `CLAUB_MULTICA_ACCESS_SECRET`. Never in the repo, logs or test fixtures with real values.
- **Multica requests:**
  - Base URL from config (`https://multica.example.com`).
  - Headers: `Authorization: Bearer <token>`, `CF-Access-Client-Id`, `CF-Access-Client-Secret`, and `X-Workspace-Slug: <slug>` on workspace-scoped calls.
  - `allow_redirects=False`, with a 10 s timeout per request.
- **Agent name format:** `multica:<workspace-slug>:<agent-id>`.
- **Polling cadence:** every 3 s for the first 2 min after a send, then every 15 s, giving up 2 h after the send with a notice.
- **Agent directory:** cached 5 min, keeping the last good list on failure.
- **Chat titles:** the first message, whitespace-collapsed, cut to 60 characters with "…" (Multica doesn't auto-title on this self-host).
- **Protocol doc:** change `docs/app-protocol.md` together with the code. The Android repo's copy at `docs/app-protocol.md` must stay byte-identical.
- **Deploys** only through `~/docker/claub-shared/deploy-all.sh`, after merging into `main`.

## Rulings (deviations from the spec, and why)

- **`busy` for a Multica agent** is true while any of Claub's own Multica chats with that agent has an outstanding message. The spec suggested `GET /api/chat/pending-tasks`, but v0.6.1 keys those by chat session, not agent, so the local state is both simpler and exact for app-started chats.
- **Turn states:**
  - The send response's `queued: true` gives the `turn` state `queued`, and the first poll that sees `GET .../pending-task` with `status == "running"` gives `running`.
  - When `pending-task` is unavailable, the turn goes straight to `running`.
  - The poll that stores the reply gives `done`, and a `failure_reason` gives `failed`. The failure is stored as a `notice` with the reason.

## Review Focus

1. **Multica down or token expired while a chat is outstanding.** Polling keeps retrying at its cadence without crashing the connector. After 2 h the conversation gets one notice, "No reply from <agent> after 2 hours; check Multica", and stops. (Task 3 test `test_poll_gives_up_after_two_hours_with_one_notice`.)
2. **Claub restarts while a reply is outstanding.** On startup the bridge resumes polling every outstanding chat. A reply that landed during the downtime is stored exactly once. (Task 3 test `test_resume_after_restart_stores_reply_once`.)
3. **The agent answers in several messages, or two user messages are sent before the first reply.** Every new assistant message is stored once, in order, and nothing is duplicated across polls. (Task 3 test `test_multiple_replies_stored_once_in_order`.)
4. **The chat is deleted or archived in Multica, then Alan sends a follow-up from the app.** The send gets 400, 404, 409 or 410. The bridge starts a new Multica chat for the same app conversation and the message goes through. (Task 3 test `test_follow_up_after_chat_deleted_starts_new_chat`.)
5. **An agent is archived, or a workspace becomes unreachable.** The agent drops out of `GET /agents`. A conversation with a vanished agent answers a new message with `404 unknown_agent`, and Claub agents are unaffected. (Task 4 test `test_multica_failure_leaves_claub_agents_listed`.)

---

### Task 1: Configuration

**Files:**
- Modify: `bot/src/claude_assistant/config.py` (an `AssistantConfig.multica_url: str | None = None` field, plus parsing).
- Modify: `bot/src/claude_assistant/claub_config.py` (accept `multica: {enabled: bool, url: str}` at instance level only, like `app:`; reject it in a shared base).
- Modify: `bot/src/claude_assistant/main.py` (read the three env vars when `multica_url` is set; fail at startup with a clear message naming the missing variable).
- Modify: `example-claub/README.md` (document the block and the env vars).
- Test: `bot/tests/test_claub_config.py`, `bot/tests/test_config.py`.

**Interfaces:**
- Produces: `AssistantConfig.multica_url` (None when disabled), and `main.multica_credentials() -> tuple[str, str, str] | None` (token, access id, access secret), which raises `SystemExit` with a message when enabled but incomplete.

- [ ] **Step 1:** Write the failing tests:
  - `test_multica_block_sets_url`: `multica: {enabled: true, url: "https://m.example"}` gives `multica_url == "https://m.example"`.
  - `test_multica_disabled_or_absent_is_none`.
  - `test_multica_in_shared_base_rejected`.
  - `test_multica_url_must_be_https`: `http://…` raises `ValueError`.
  - `test_multica_credentials_missing_env_exits`.
- [ ] **Step 2:** Run `cd bot && uv run --extra dev pytest tests/test_claub_config.py tests/test_config.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement, following how `app_enabled` is parsed and validated.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: "Config: optional multica block (instance-only) and its credentials".

### Task 2: MulticaClient

**Files:**
- Create: `bot/src/claude_assistant/multica_client.py`.
- Test: `bot/tests/test_multica_client.py`, against an `aiohttp.test_utils.TestServer` fake Multica.

**Interfaces:**
- Produces:
  - `class MulticaError(Exception)` with `.status: int | None`.
  - `@dataclass(frozen=True) class MulticaAgent(id, name, description, avatar_url: str | None, workspace_slug, workspace_name)`.
  - `@dataclass(frozen=True) class Sent(message_id: str, queued: bool)`.
  - `class MulticaClient(session: aiohttp.ClientSession, url: str, token: str, access_id: str, access_secret: str)`, with these methods:
    - `async def agents() -> list[MulticaAgent]`: `GET /api/workspaces`, then `GET /api/agents` per workspace. Skips agents with `archived_at`. A workspace whose agent call fails is skipped and logged, not fatal.
    - `async def create_chat(slug, agent_id, title) -> str`: `POST /api/chat/sessions`, returning the `id`.
    - `async def send(slug, chat_id, content) -> Sent`: `POST /api/chat/sessions/{id}/messages {content}`.
    - `async def messages(slug, chat_id) -> list[dict]`: `GET .../messages`, as raw dicts (`id`, `role`, `content`, `task_id`, `failure_reason`, `message_kind`, `created_at`).
    - `async def pending_status(slug, chat_id) -> str | None`: `GET .../pending-task`, returning `status` or None.
    - `async def clear_queued(slug, chat_id) -> None`: `DELETE .../queued-tasks`.
    - `async def avatar(url) -> tuple[bytes, str]`: GET with the same headers; only URLs on the configured host, else `MulticaError`.
  - A pure function `new_replies(messages: list[dict], after_message_id: str, known_ids: set[str]) -> list[dict]`. It returns the assistant messages after `after_message_id` that aren't in `known_ids`, skipping any that answer a user message sent earlier than `after_message_id` (same `task_id` rule as Home Assistant's `find_reply`, `/homeassistant/custom_components/multica/core.py` on hass).
- **Error text:**
  - 3xx: "Cloudflare Access rejected Claub's service token".
  - 401: "Multica rejected Claub's API token".
  - 403: "Access denied by Cloudflare Access".
  - Otherwise: `Multica error (HTTP n): <error>`, or "Multica is unreachable at <url>".

- [ ] **Step 1:** Write the failing tests:
  - `test_agents_groups_by_workspace_and_skips_archived`.
  - `test_every_request_carries_auth_cf_and_workspace_headers`.
  - `test_redirect_is_cloudflare_error_not_followed`.
  - `test_one_workspace_failing_keeps_others`.
  - `test_send_parses_message_id_and_queued`.
  - `test_avatar_refuses_foreign_host`.
  - `test_new_replies_skips_earlier_tasks_and_known_ids`.
  - `test_new_replies_returns_all_later_assistant_messages_in_order`.
- [ ] **Step 2:** Run `uv run --extra dev pytest tests/test_multica_client.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: "Multica client: workspaces, agents, chats and replies through Cloudflare Access".

### Task 3: MulticaBridge (directory, chat store, polling)

**Files:**
- Create: `bot/src/claude_assistant/multica_bridge.py`.
- Test: `bot/tests/test_multica_bridge.py`, with a fake client and an injectable clock and sleep.

**Interfaces:**
- Consumes: Task 2's `MulticaClient`, `MulticaAgent`, `Sent` and `new_replies`.
- Produces:
  - `AGENT_PREFIX = "multica:"`; `def agent_name(a: MulticaAgent) -> str` returns `f"multica:{slug}:{id}"`; `def is_multica(name: str) -> bool`.
  - `class MulticaChats(db_path: Path)`: a sqlite table `multica_chats(conversation_id PRIMARY KEY, workspace_slug, chat_id, outstanding_message_id NULL, sent_at REAL NULL, known_ids TEXT JSON)` in `app.sqlite3`, with `get`, `put`, `set_outstanding`, `clear_outstanding`, `add_known` and `outstanding() -> list[row]`.
  - `class BridgeSink(Protocol)`, which AppConnector implements:
    - `turn(conversation_id, agent, state)`
    - `async reply(conversation_id, agent, text)`, which stores and pushes.
    - `notice(conversation_id, agent, text)`
  - `class MulticaBridge(client, chats: MulticaChats, sink: BridgeSink, *, clock=time.monotonic, sleep=asyncio.sleep)`, with these methods:
    - `async def agents() -> list[MulticaAgent]`: 5-min cache, keeping the last good list on failure.
    - `def agent(name) -> MulticaAgent | None`, from the cache.
    - `def busy(name) -> bool`: true if any outstanding chat is with this agent.
    - `async def send(conversation_id, agent_name, text, *, title_source: str) -> bool`: creates the Multica chat on first use (title per Global Constraints), or recreates it on 400, 404, 409 or 410. Sends, records the outstanding message, emits `queued` or `running`, starts the poll task, and returns `queued`.
    - `async def stop(conversation_id) -> bool`: `clear_queued`. Returns False when a reply is already running (the connector answers 409).
    - `def resume() -> None`: starts poll tasks for every outstanding chat (call at startup).
    - `async def close()`.
  - **Poll loop:**
    - Cadence per Global Constraints.
    - Each poll calls `new_replies`, stores each via `sink.reply` and adds its ID to `known_ids`. A `failure_reason` becomes `sink.notice` plus turn `failed`, and `message_kind == "no_response"` becomes the reply "(no reply)".
    - It stops when a reply or failure is stored and `pending_status` is None. That allows multi-message replies: keep polling while a task is still pending.
    - Errors are logged at most once per outage per chat.

- [ ] **Step 1:** Write the failing tests:
  - `test_first_send_creates_chat_with_title_and_records_outstanding`.
  - `test_queued_then_running_then_done_turn_events`.
  - `test_multiple_replies_stored_once_in_order`.
  - `test_failure_reason_is_notice_and_failed_turn`.
  - `test_follow_up_after_chat_deleted_starts_new_chat`.
  - `test_poll_gives_up_after_two_hours_with_one_notice`.
  - `test_cadence_3s_then_15s`.
  - `test_resume_after_restart_stores_reply_once`.
  - `test_busy_only_while_outstanding`.
  - `test_directory_cache_keeps_last_good_on_failure`.
  - `test_stop_clears_queued_and_reports_running`.
- [ ] **Step 2:** Run `uv run --extra dev pytest tests/test_multica_bridge.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: "Multica bridge: agent directory, app-chat mapping and reply polling".

### Task 4: AppConnector integration and protocol

**Files:**
- Modify: `bot/src/claude_assistant/app_connector.py`.
- Modify: `bot/src/claude_assistant/main.py` (build the client and bridge when `multica_url` is set, pass `multica=bridge` to `AppConnector`, call `bridge.resume()` after start and `close()` at shutdown).
- Modify: `docs/app-protocol.md`.
- Test: `bot/tests/test_app_connector.py` (a fake bridge, and an end-to-end test using the real bridge with a fake client).

**Interfaces:**
- Consumes: Task 3's `MulticaBridge`, `is_multica`, `agent_name` and `BridgeSink`.
- Produces:
  - `AppConnector(..., multica: MulticaBridge | None = None)`. The connector implements `BridgeSink` with its existing `_turn_event`, `_store_reply` and a notice via `_store(..., "notice", ...)`.
  - **`GET /agents`:**
    - Claub agents gain `"source": "claub"` and `"capabilities": ["chat", "ask", "call"]`.
    - Multica agents are appended, sorted by workspace name then agent name, as `{"name": "multica:<slug>:<id>", "display_name": <name>, "description", "avatar_url": "/app/v1/agents/<name>/avatar" or null, "busy": bridge.busy(name), "source": "multica", "group": <workspace name>, "capabilities": ["chat"]}`.
    - A bridge failure lists the Claub agents alone.
  - **`GET /agents/{name}/avatar`** serves a Multica agent's picture through `client.avatar`, with an in-memory cache keyed by URL for 1 hour.
  - **`POST /conversations`** with a Multica agent:
    - `spoken: true` → `400 bad_request` "Multica agents are text only".
    - Attachments → `400` "Multica agents take text only".
    - Otherwise it makes the conversation (kind `chat`, provisional title, with **no** `_retitle` call, so no Claub model is spent), stores the user message, `await bridge.send(...)`, and returns `{"conversation_id", "queued"}`.
  - **`POST /conversations/{id}/messages`** for a Multica conversation follows the same rules. It returns `{"queued": q, "steered": false}`.
  - **`POST /conversations/{id}/stop`** for a Multica conversation answers `204` when the stop took effect, else `409 {"error": "conflict", "message": "Multica can't stop a reply that's already running"}`.
  - **`POST /ask` or `POST /calls`** naming a Multica agent → `400` "Multica agents are text only".
  - **Push title:** `_title(agent)` uses the Multica display name for Multica agents.
  - **Protocol doc:**
    - Document `source`, `group` and `capabilities` on `Agent`, and the name format.
    - Note text-only behavior and the 409 for stop.
    - State that clients must ignore unknown `capabilities` values and treat a missing `capabilities` as `["chat", "ask", "call"]`.

- [ ] **Step 1:** Write the failing tests:
  - `test_agents_include_multica_grouped_with_capabilities`.
  - `test_claub_agents_have_source_and_capabilities`.
  - `test_multica_failure_leaves_claub_agents_listed`.
  - `test_post_conversation_to_multica_relays_and_no_retitle`.
  - `test_multica_spoken_or_attachment_is_400`.
  - `test_multica_reply_is_stored_pushed_and_evented` (end to end, with the real bridge and a fake client).
  - `test_stop_multica_running_is_409`.
  - `test_ask_and_call_refuse_multica_agent`.
  - `test_multica_avatar_proxied_behind_token`.
  - `test_no_multica_block_changes_nothing` (the `/agents` payload equals today's plus `source` and `capabilities` only).
- [ ] **Step 2:** Run `uv run --extra dev pytest tests/test_app_connector.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement, and update the protocol doc.
- [ ] **Step 4:** Run the full suite with `uv run --extra dev pytest tests/ -q --ignore=tests/test_integration.py`. Expected: all PASS, and the `scripts/app-client` tests still pass.
- [ ] **Step 5:** Commit: "App connector: Multica agents as text-only chats through the bridge".

### Task 5: Credentials, configuration and deployment (controller task, not a subagent)

- [ ] **Step 1:** Write a scratchpad script, `claub_multica_access.py`, in the style of `claub_cf_route.py`. It:
  - creates the Cloudflare Access service token `claub-multica-chat` (1-year duration);
  - adds a non-identity policy "Claub (mac) service token" for it to the Access app "Multica", leaving every existing policy untouched;
  - stores the id and secret in the MacBook Keychain (`claub-multica-access-id` and `claub-multica-access-secret`), never printing them.

  Alan runs it with `! zsh -ic 'python3 …'`.
- [ ] **Step 2:** Alan creates the Multica PAT "Claub app" and stores it in the Keychain as `claub-multica-token`.
- [ ] **Step 3:** Write the three values into `mac:~/Claude/.envrc` as `CLAUB_MULTICA_TOKEN`, `CLAUB_MULTICA_ACCESS_ID` and `CLAUB_MULTICA_ACCESS_SECRET`. Pipe them from the Keychain over ssh stdin; they never go on a command line. Then add `multica: {enabled: true, url: https://multica.example.com}` to Alan's `~/docker/claub/config/claub.yaml`.
- [ ] **Step 4:** Merge `claub-app-server` into `main` (fast-forward) and run `deploy-all.sh`. Verify:
  - all 4 instances are healthy;
  - `GET /app/v1/agents` through Cloudflare lists Multica agents grouped by workspace;
  - a scripted chat with sMedia Faculty's Mika ("Reply with the single word pong.") gets "pong" stored as an app message.

  `scripts/app-client` can drive the check.
- [ ] **Step 5:** Update the vault notes `Deployments/Claub-on-Mac.md` and `Deployments/Multica-on-Homelab.md`: the new token, the policy and the PAT, with their expiries and where they're stored.

### Task 6: Android (after the design-pass branch is merged)

**Files:**
- `app/src/main/java/com/asempruch/claub/protocol/Models.kt`: `Agent` gains `source: String = "claub"`, `group: String? = null` and `capabilities: List<String> = listOf("chat", "ask", "call")`, plus `val canTalk get() = "ask" in capabilities` and `val canCall get() = "call" in capabilities`.
- The inbox agent list: sections, Claub agents first, then one section per `group` with a mono uppercase section label, in the design-pass style.
- The Ask sheet: Multica agents appear in "everyone else" under their group label. Tapping a chat-only agent opens its chat, not voice.
- The chat screen: the call button is hidden when `!canCall`, and voice input in the composer is hidden when `!canTalk`.
- `tools/fake-claub`: serve one Multica-style agent (`multica:demo:a1`, group "Demo workspace", capabilities `["chat"]`) that echoes, so the e2e tests cover it.
- `docs/app-protocol.md`: copy the server version byte for byte.
- Tests:
  - unit: `AgentModelTest` (defaults, and parsing a missing `capabilities`);
  - instrumented: `MulticaAgentTest` (the section shows, the chat works, no call button, and the Ask sheet opens chat for it).

- [ ] **Step 1:** Write the failing tests named above.
- [ ] **Step 2:** Run `./gradlew testDebugUnitTest` and `tools/e2e-fake.sh` on `emulator-5554` only. Expected: the new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the same commands, plus `lintDebug`. Expected: all PASS.
- [ ] **Step 5:** Commit; then `tools/install-phone.sh`, after Alan has seen the design screenshots.
