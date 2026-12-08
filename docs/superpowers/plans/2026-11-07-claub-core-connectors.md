# Claub Core and Discord Connector (Stage 1) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split `discord_bot.py`'s `AssistantBot` into a Discord-free core (agent runtime, flows, voice sessions) and a Discord connector, with no change anyone can see in Discord.

**Architecture:** Extract in place, keeping the suite green after each task. First the conversation-key helpers and process construction move out. Then an `AgentRuntime` takes processes, turns and the background loops. Voice audio I/O goes behind an endpoint protocol, so `voice.py` no longer imports `discord`. A `ClaubCore` takes the flows (schedules, heartbeats, agent messages, the HTTP API, voice calls) and talks to its connector through a `Connector` protocol. Last, the remaining Discord code becomes `DiscordConnector` in `discord_connector.py`, `main.py` wires core and connector, and `discord_bot.py` is deleted. The core holds exactly one connector in Stage 1. Every connector call goes through `ClaubCore.connector`, so Stage 2 can add routing by `Connector.owns()` and an outreach connector in one place.

**Tech Stack:** Python 3.12, discord.py with `discord-ext-voice-recv-dave`, FastMCP and Starlette, uvicorn, APScheduler, pytest and pytest-asyncio, uv.

**Spec:** `docs/superpowers/specs/2026-11-07-claub-app-and-connectors-design.md` (Stage 1: "The core", "Connectors", "Where agent-started conversations go", "How we'll know it works").

## Global Constraints

- No visible change in Discord for any instance. Message text, headers (`API_MESSAGE_HEADER`, `AGENT_MESSAGE_HEADER`, `VOICE_REQUEST_HEADER`), starter icons, thread titles, webhook usernames and tags, reactions, and slash-command replies stay byte-for-byte the same. Prompts sent to agents stay verbatim too, including the ones that mention Discord. Stage 2 rewords them.
- Every existing Discord thread on every instance resumes its session and keeps its archive history. Session keys stay `{agent}:{conversation_id}`, bare agent keys keep the channel-default model, and archive conversation IDs stay the conversation part. There is no data migration.
- One path, no compatibility layers. Renamed names (`thread_key`, `_Cleared`, `_merged_hooks`, `_ensure_authoring_symlink`, `AssistantBot`, `discord_bot`) get no aliases. Docs and skills that name them change in the same task.
- `agent_runtime.py`, `claub_core.py`, `connector.py` and `voice.py` contain no `import discord` and no `voice_recv`.
- Log lines that `~/docker/claub-shared/deploy-all.sh` parses keep their text: `Discord connected as …`, `Voice session started for {agent}`, `Voice session ended for {agent}`, and `claude_process`'s `send_message start|done (agent=…)`.
- The HTTP API stays as it is and keeps posting in Discord (spec: "HTTP API: left as it is").
- Tests: `cd bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py` (about 40 s) passes after every task. Unit tests never start a real CLI. The autouse fixtures that stub `generate_title` and `list_models` follow those names to their new modules.
- Follow the existing style: `from __future__ import annotations`, module loggers via `logging.getLogger(__name__)`, and docstrings that say why. Bodies move verbatim unless a step says otherwise.
- Deploy only through `~/docker/claub-shared/deploy-all.sh` after a fast-forward merge to local `main`. Never push.

## Review Focus

1. **A thread created before the split, continued after it,** resumes its saved session and its archive conversation. Pinned by `test_pre_split_session_keys_still_resolve` (Task 1) and `test_a_pre_split_thread_resumes_its_session` (Task 3).
2. **Shutdown during a live voice call** must post the debrief through Discord before the client closes. Pinned by `test_shutdown_hands_off_a_live_call_before_the_connector_closes` (Task 6).
3. **Audio from someone not allowed on the call** never reaches the session now that the filter has moved into the Discord endpoint. Pinned by `test_endpoint_passes_only_allowed_speakers_audio` (Task 5).
4. **An HTTP API message for an agent whose channel is gone** still fails with 503 before any turn starts (a synchronous `ChannelUnavailable`). Pinned by `test_api_submit_refuses_an_unreachable_agent` (Task 6).
5. **An agent process that dies** is still announced once in its channel with the same text. Pinned by `test_dead_agent_is_reported_once` (Task 4) and `test_dead_agent_is_announced_through_the_connector` (Task 6).

## File Structure

| File | Responsibility |
|---|---|
| `bot/src/claude_assistant/session.py` (modify) | Session store, plus connector-neutral conversation-key helpers |
| `bot/src/claude_assistant/agent_runtime.py` (create) | Process construction (`build_agent_process` and helpers), `AgentRuntime`: processes, the turn lock, steering, sessions, the archive, model and context, `/clear` and `/stop` primitives, supervisor, idle reaper, idle compaction |
| `bot/src/claude_assistant/voice.py` (modify) | Voice session logic only: STT and TTS streams, holds, interruptions, handoff. Audio comes through the `VoiceEndpoint` and `VoiceAudio` protocols. |
| `bot/src/claude_assistant/discord_voice.py` (create) | `DiscordVoiceEndpoint` and `DiscordVoiceAudio`: voice-channel join, receive with speaker filtering, playback adapter, activity messages in the voice chat |
| `bot/src/claude_assistant/connector.py` (create) | `Request`, `VoiceCall` and the `Connector` protocol |
| `bot/src/claude_assistant/claub_core.py` (create) | `ClaubCore`: startup and shutdown, scheduler, heartbeats, MCP and API servers, and every flow Claub starts itself or receives from outside a connector |
| `bot/src/claude_assistant/discord_connector.py` (from `discord_bot.py` via `git mv`) | `DiscordConnector`: client, events, routing, threads, titles, webhooks, chunked delivery, attachments, typing, tool-progress display, slash commands, voice-channel glue |
| `bot/src/claude_assistant/main.py` (modify) | Builds the runtime, core and Discord connector, then runs the core |
| `bot/tests/test_session.py` (modify), `test_agent_runtime.py` (create), `test_discord_voice.py` (create), `test_claub_core.py` (create), `test_discord_connector.py` (from `test_discord_bot.py` via `git mv`), `test_voice.py`, `test_backend_routing.py`, `test_claub_runtime.py`, `test_safe_typing.py` (modify) | Tests follow the code they cover |

---

### Task 1: Connector-neutral conversation keys

**Files:**
- Modify: `bot/src/claude_assistant/session.py`
- Modify: `bot/src/claude_assistant/discord_bot.py` (`_archive_id`, `_new_conversation`, every `thread_key` call)
- Test: `bot/tests/test_session.py`, plus every test that imports `thread_key`

**Interfaces:**
- Produces, in `session.py`:
  - `PENDING_PREFIX = "new-"`
  - `conversation_key(agent: str, conversation_id: int | str) -> str`, which returns `f"{agent}:{conversation_id}"` and replaces `thread_key`
  - `key_agent(key: str) -> str`, unchanged
  - `key_conversation(key: str) -> str | None`, which returns the part after `:`, or None for a bare agent key
  - `new_conversation_key(agent: str) -> str`, which returns `f"{agent}:{PENDING_PREFIX}{uuid4().hex[:12]}"` (was `AssistantBot._new_conversation`)
  - `archive_id(key: str) -> str`, which returns the conversation part, or `"background"` for a bare key (was `discord_bot._archive_id`)
  - `is_pending(conversation_id: str) -> bool`

- [ ] **Step 1: Write the failing tests** in `bot/tests/test_session.py`, and rename `test_thread_keys_are_separate_conversations` to use `conversation_key`:

```python
def test_conversation_keys_round_trip() -> None:
    key = conversation_key("main", 42)
    assert key == "main:42" and key_agent(key) == "main" and key_conversation(key) == "42"
    assert key_conversation("main") is None
    assert archive_id("main:42") == "42" and archive_id("main") == "background"


def test_new_conversation_keys_are_pending_and_unique() -> None:
    a, b = new_conversation_key("main"), new_conversation_key("main")
    assert a != b and key_agent(a) == "main"
    assert is_pending(key_conversation(a)) and not is_pending("42")


def test_pre_split_session_keys_still_resolve(tmp_path: Path) -> None:
    path = tmp_path / "sessions.json"
    path.write_text(json.dumps({"main:1234567890": {"session_id": "s1"}, "main": {"model": "sonnet"}}))
    store = SessionStore(path)
    assert store.get(conversation_key("main", 1234567890)) == "s1"
    assert store.get_model("main") == "sonnet"
```

- [ ] **Step 2: Run them and confirm they fail.** Run `cd bot && uv run --extra dev pytest tests/test_session.py -v`. Expected: FAIL with `ImportError: cannot import name 'conversation_key'`.
- [ ] **Step 3: Implement the helpers in `session.py`** and delete `thread_key`. Update the `SessionStore` docstring to say "conversation" instead of "Discord thread".
- [ ] **Step 4: Switch every caller.** In `discord_bot.py`, replace `thread_key(` with `conversation_key(`, `_archive_id(` with `archive_id(`, and `self._new_conversation(` with `new_conversation_key(`. Delete `_archive_id` and the `_new_conversation` staticmethod. Do the same in the tests. Then run `grep -rn "thread_key\|_archive_id\|_new_conversation" bot/src bot/tests`. Expected: no output.
- [ ] **Step 5: Run the full suite.** Expected: PASS.
- [ ] **Step 6: Commit.** `git commit -am "Name session keys by conversation, not Discord thread"`

### Task 2: Process construction moves to `agent_runtime.py`

**Files:**
- Create: `bot/src/claude_assistant/agent_runtime.py`
- Modify: `discord_bot.py`, `debug_agent.py`, `scripts/test-codex-container.py`
- Test: `bot/tests/test_agent_runtime.py` (create), `test_backend_routing.py`, `test_claub_runtime.py`, `test_voice.py`, `test_discord_bot.py`

**Interfaces:**
- Produces, in `agent_runtime.py`, with bodies moved verbatim:
  - `merged_hooks(config: AssistantConfig, agent_name: str, attr: str) -> list[str]` (was `_merged_hooks`)
  - `ensure_authoring_symlink(workspace: Path, name: str) -> None` (was `_ensure_authoring_symlink`)
  - `resolve_model(config, name, override) -> str | None` and `build_agent_process(*, …) -> AgentProcess`, with signatures unchanged

- [ ] **Step 1: Write the failing test.** Create `bot/tests/test_agent_runtime.py`. Move the three `test_merged_hooks_*` tests and `test_build_agent_process_model_precedence` there from `test_discord_bot.py`, importing from `claude_assistant.agent_runtime` and calling `merged_hooks`. Add:

```python
def test_core_modules_do_not_import_discord() -> None:
    import claude_assistant.agent_runtime as runtime
    source = Path(runtime.__file__).read_text()
    assert "import discord" not in source and "voice_recv" not in source
```

- [ ] **Step 2: Run it and confirm it fails.** Run `uv run --extra dev pytest tests/test_agent_runtime.py -v`. Expected: FAIL with `ModuleNotFoundError: claude_assistant.agent_runtime`.
- [ ] **Step 3: Move the four functions into `agent_runtime.py`.** `discord_bot.py`, `debug_agent.py` and `scripts/test-codex-container.py` then import them from there. `debug_agent.py` uses `ensure_authoring_symlink`. Tests keep patching `claude_assistant.discord_bot.build_agent_process` for now, because `discord_bot` still calls that name. Task 3 moves the patch target.
- [ ] **Step 4: Update the remaining test imports.** In `test_backend_routing.py`, `test_claub_runtime.py` and `test_voice.py`, import `build_agent_process` from `agent_runtime`. Then run the full suite. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -am "Move agent process construction into agent_runtime"`

### Task 3: `AgentRuntime`: processes, conversations and turns

**Files:**
- Modify: `bot/src/claude_assistant/agent_runtime.py`, `bot/src/claude_assistant/discord_bot.py`
- Test: `bot/tests/test_agent_runtime.py`, `test_discord_bot.py`, `test_backend_routing.py`

**Interfaces:**
- Produces, in `agent_runtime.py`:
  - `class Cleared(Exception)`, which was `discord_bot._Cleared` and is now public because the connector catches it
  - `AGENT_DIED = "Agent `{name}` died. Send a message to restart it."`, used by Task 4
  - `class AgentRuntime`, constructed with keyword arguments `config`, `workspaces_dir`, `sessions: SessionStore`, `archives: ArchiveRegistry`, `config_dir: Path | None`, `mcp_config: Path | None`, `agents_dir: Path | None` and `all_skills: list[str]`. Its attribute `sessions` is public.
  - It owns the state that `AssistantBot` held for this: `_processes`, `_process_convs`, `_turn_locks`, `_last_activity`, `_reaped`, `_clear_counts`, `_idle_convs`, `_veto_pin_started` and `_max_pin_secs`.
  - Methods moved from `AssistantBot`, with bodies verbatim unless noted:

    | Method | Was |
    |---|---|
    | `async run_turn(agent, content, *, raw=False, steerable=False, clear_count=None, on_tool=None, on_narration=None, conv=None, kind=None, said=None) -> str` | `_send_with_restart` |
    | `async steer(agent, conv, content, kind="chat", said=None) -> bool` | `_steer`, minus the `ToolProgress.split()` call, which stays with the caller |
    | `clear_count(conv) -> int` | |
    | `async clear_conversation(agent, conv) -> None` | the body of `_handle_reset` after its checks |
    | `async stop_agent(agent) -> None` | the body of `_handle_stop` after `_resolve` |
    | `is_busy(agent) -> bool` | `process and process.is_alive and process.busy` |
    | `live_process(agent) -> AgentProcess \| None` | passed to the messaging MCP as `get_live_process` |
    | `current_conversation_id(agent) -> str \| None` | `_conversation_thread_id`: the live process's conversation part, None for a bare or pending key |
    | `current_archive_id(agent) -> str \| None` | |
    | `record(agent, conv, kind, role, text) -> None` | `_record` |
    | `rekey(agent, old, new) -> None` | `_rekey_conversation` |
    | `forget(conv) -> None` | `_forget_conversation` |
    | `set_title(agent, conversation_id, title) -> None` | the archive half of `_archive_title` |
    | `model_override`, `effective_model`, `context_tag` | same signatures |
    | `load_agent_definition`, `agent_descriptions`, `mcp_configs_for`, `disallowed_skills_for` | |
    | `build_voice_process(agent) -> AgentProcess` | the `build_agent_process(...)` call in `_join_voice`, verbatim |
    | `authentication_message() -> str` | |
    | `async stop_all() -> None` | the parallel stop in `shutdown` |

    `_start_agent`, `_get_or_start_process`, `_restart_process` and `_turn_lock` keep their names as private `AgentRuntime` methods.

- Consumes: Task 1's key helpers and Task 2's `build_agent_process`.

- [ ] **Step 1: Write the failing tests.** Move these into `test_agent_runtime.py` along with `_FakeProcess` and `_fake_build`: `test_get_or_start_process_*`, `test_turns_switch_the_process_between_conversations`, `test_turns_of_one_agent_run_one_at_a_time`, `test_model_override_of_a_thread_beats_the_agents`, `test_start_failure_drops_model_override`, `test_turns_are_archived_with_what_the_agent_wrote`, `test_archive_drops_posting_markers` and `test_steered_messages_are_archived`. They use a `runtime` fixture (a real `SessionStore` and `ArchiveRegistry` under `tmp_path`), call `runtime.run_turn(...)` and `runtime._processes`, and patch `claude_assistant.agent_runtime.build_agent_process`. Move the failed-start tests in `test_backend_routing.py` to `AgentRuntime` too. Add:

`runtime_with_sessions(data)` writes *data* to `tmp_path / "sessions.json"` and returns an `AgentRuntime` on a `SessionStore` of it. It also records one archived `chat` message for every digit conversation in *data*, so the archive has the pre-split conversation.

```python
@pytest.mark.asyncio
async def test_a_pre_split_thread_resumes_its_session(runtime_with_sessions) -> None:
    runtime = runtime_with_sessions({"main:1234567890": {"session_id": "old-session"}})
    with patch("claude_assistant.agent_runtime.build_agent_process", side_effect=_fake_build):
        await runtime.run_turn("main", "hi", conv="main:1234567890", kind="chat")
    assert _FakeProcess.made[0].starts == [("old-session", True)]
    assert runtime.archives.get("main").conversation("1234567890") is not None


def test_current_conversation_id_skips_bare_and_pending_keys(runtime) -> None:
    runtime._process_convs.update({"main": "main:77", "journalist": "journalist:new-abc"})
    assert runtime.current_conversation_id("main") == "77"
    assert runtime.current_conversation_id("journalist") is None
```

- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_agent_runtime.py -v`. Expected: FAIL with `ImportError: cannot import name 'AgentRuntime'`.
- [ ] **Step 3: Implement `AgentRuntime`** by moving the methods listed above out of `AssistantBot`.
- [ ] **Step 4: Rewire `AssistantBot` to the runtime.** `AssistantBot.__init__` builds `self.runtime = AgentRuntime(...)` from its existing arguments. Every call site uses the runtime: `self.runtime.run_turn(`, `except Cleared`, `self.runtime.sessions`, and so on. Where `AssistantBot` steers, it calls `self._tool_progress[agent].split()` itself after `runtime.steer(...)` returns True. In `test_discord_bot.py`, `bot._send_with_restart`, `bot.sessions` and `bot._processes` become `bot.runtime.run_turn`, `bot.runtime.sessions` and `bot.runtime._processes`, and the patch target becomes `claude_assistant.agent_runtime.build_agent_process`.
- [ ] **Step 5: Run the full suite.** Expected: PASS.
- [ ] **Step 6: Commit.** `git commit -am "Move agent processes and turns into AgentRuntime"`

### Task 4: Background loops move to the runtime

**Files:**
- Modify: `agent_runtime.py`, `discord_bot.py` (`_supervise_all`, `_reap_idle_processes`, `_compact_idle_conversations`, `_start_idle_compactions`, `_track_idle`, `_compact_idle`)
- Test: `test_agent_runtime.py`, `test_discord_bot.py`

**Interfaces:**
- Produces, on `AgentRuntime`:

  | Method | Was |
  |---|---|
  | `async supervise(on_death: Callable[[str], Awaitable[None]]) -> None` | `_supervise_all`, calling `on_death(agent)` once where it called `_notify_channel` |
  | `async reap_idle() -> None` | `_reap_idle_processes`, verbatim |
  | `due_idle_compactions(now: float) -> list[tuple[str, IdleConversation]]` | `_start_idle_compactions`, minus task creation: pops and returns those due with `context_pct >= MIN_CONTEXT_PCT` |
  | `async compact_idle(conv: str, idle: IdleConversation) -> str \| None` | `_compact_idle`, minus the thread lookup and the post |

  `_track_idle` moves verbatim and is still called at the end of `run_turn`. `compact_idle` returns the note `f"-# Compacted while idle, before the prompt cache expired (context {change})."` when compaction happened, and None when it skipped or the CLI didn't compact.
- `AssistantBot` keeps one 60-second loop. For each due conversation it starts a task that first checks that the thread exists (`_find_thread`), skips it if not, then awaits `runtime.compact_idle(...)` and posts the note with `silent=True`.

- [ ] **Step 1: Write the failing tests.** Move the reaper tests (`test_reaper_*`) and the idle-compaction tests (`idle_bot` fixture, `_CompactingProcess`) into `test_agent_runtime.py`, written against `runtime.compact_idle` and `runtime.due_idle_compactions`. The note-posting assertions stay in `test_discord_bot.py` as `test_idle_compaction_notes_the_thread_silently`. Add:

```python
@pytest.mark.asyncio
async def test_dead_agent_is_reported_once(runtime, monkeypatch) -> None:
    dead = _FakeProcess(); dead.is_alive = False
    runtime._processes["main"] = dead
    reported: list[str] = []
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))  # _ticks(n): returns n times, then raises CancelledError
    async def on_death(name: str) -> None:
        reported.append(name)
    await runtime.supervise(on_death)
    assert reported == ["main"] and "main" not in runtime._processes
```

- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_agent_runtime.py -v`. Expected: FAIL with `AttributeError: 'AgentRuntime' object has no attribute 'supervise'`.
- [ ] **Step 3: Implement the four methods.** `AssistantBot.setup_hook` then starts `runtime.supervise(self._on_agent_death)`, where `_on_agent_death` notifies the channel with `AGENT_DIED.format(name=...)`, and `runtime.reap_idle()`. On Claude it also starts the bot's compaction loop.
- [ ] **Step 4: Run the full suite.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -am "Run supervisor, reaper and idle compaction in AgentRuntime"`

### Task 5: Voice audio behind an endpoint

**Files:**
- Modify: `bot/src/claude_assistant/voice.py`, `discord_bot.py` (`_join_voice`, `on_voice_state_update`, `_handle_message`'s voice branch, `_handle_voice_chat_message`)
- Create: `bot/src/claude_assistant/discord_voice.py`
- Test: `bot/tests/test_voice.py`, `bot/tests/test_discord_voice.py` (create)

**Interfaces:**
- Produces, in `voice.py`. All audio is 20 ms frames of 48 kHz, 16-bit stereo PCM (3840 bytes), the format the session already uses.

```python
class FrameSource(Protocol):
    def read(self) -> bytes: ...          # next frame; b"" once finished

class VoiceAudio(Protocol):               # a joined call, as a connector provides it
    def play(self, source: FrameSource, after: Callable[[Exception | None], None] | None = None) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop_playing(self) -> None: ...
    def is_playing(self) -> bool: ...
    def is_connected(self) -> bool: ...
    def stop(self) -> None: ...           # stop playing and receiving
    async def disconnect(self) -> None: ...

class VoiceEndpoint(Protocol):            # where a call happens, before it is joined
    async def connect(self, on_audio: Callable[[bytes], None]) -> VoiceAudio: ...  # on_audio may run on any thread
    async def post_activity(self, text: str) -> Any: ...  # silent, editable activity message in the call's chat
    def present(self) -> bool: ...        # an allowed person is still on the call
```

- `VoiceSession(*, agent_name, endpoint: VoiceEndpoint, process, speech_url, voice, report, show_tools=False, record=...)` drops `channel` and `allowed_user_ids`.
- Its `self.client` becomes `self.audio: VoiceAudio | None`.
- `_on_audio(pcm: bytes)` replaces `_on_audio(user, data)` and still hands off with `call_soon_threadsafe`.
- `start()` sets `self.audio = await self.endpoint.connect(self._on_audio)`.
- `_tool_progress()` uses `ToolProgress(self.endpoint.post_activity)`.
- `ProcessingSound` and `StreamingPCMSource` stop subclassing `discord.AudioSource` and lose `is_opus`.
- Produces, in `discord_voice.py`:
  - `DiscordVoiceEndpoint(channel: discord.VoiceChannel, allowed_user_ids: set[int])`, with public `channel` and `allowed_user_ids`. `connect` joins with `voice_recv.VoiceRecvClient`, listens with a `BasicSink` that passes `data.pcm` on only for allowed, non-empty speakers, and returns `DiscordVoiceAudio`. `post_activity` sends with `allowed_mentions=discord.AllowedMentions.none(), silent=True`. `present()` returns `any(m.id in allowed_user_ids for m in channel.members)`.
  - `DiscordVoiceAudio(client)` delegates each `VoiceAudio` method. Its `play` wraps the source in `_DiscordFrames(discord.AudioSource)`, whose `read()` delegates and whose `is_opus()` returns False.
- `AssistantBot` keeps `self._voice_endpoint: DiscordVoiceEndpoint | None`. It uses the endpoint's `channel` and `allowed_user_ids` where it used `session.channel` and `session.allowed_user_ids`, and `endpoint.present()` for the after-join presence check.

- [ ] **Step 1: Write the failing tests.** In `test_discord_voice.py`:
  - `_voice_channel(members)` is a `SimpleNamespace` whose `members` are `SimpleNamespace(id=…)`, whose `connect(cls=None)` returns a fake recv client with `listen(sink)`, and whose `send` is an `AsyncMock`.
  - `_capture_sink()` patches `discord_voice.voice_recv.BasicSink` with a class that stores its callback, and returns that holder.

```python
def test_endpoint_passes_only_allowed_speakers_audio() -> None:
    sink = _capture_sink()                      # patches voice_recv.BasicSink to keep its callback
    received: list[bytes] = []
    endpoint = DiscordVoiceEndpoint(_voice_channel(members=[7]), {7})
    asyncio.run(endpoint.connect(received.append))
    sink.callback(SimpleNamespace(id=8), SimpleNamespace(pcm=b"x" * 3840))
    sink.callback(None, SimpleNamespace(pcm=b"x" * 3840))
    sink.callback(SimpleNamespace(id=7), SimpleNamespace(pcm=b""))
    sink.callback(SimpleNamespace(id=7), SimpleNamespace(pcm=b"y" * 3840))
    assert received == [b"y" * 3840]


def test_discord_frames_are_raw_pcm() -> None:
    frames = _DiscordFrames(SimpleNamespace(read=lambda: b"z" * 3840))
    assert frames.read() == b"z" * 3840 and frames.is_opus() is False


def test_present_needs_an_allowed_member() -> None:
    assert DiscordVoiceEndpoint(_voice_channel(members=[7, 9]), {7}).present()
    assert not DiscordVoiceEndpoint(_voice_channel(members=[9]), {7}).present()
```

  In `test_voice.py`, add `test_voice_module_has_no_discord_dependency` (the same source check as Task 2, on `voice.py`).
- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_voice.py tests/test_discord_voice.py -v`. Expected: FAIL with `ModuleNotFoundError: claude_assistant.discord_voice`, and the source check fails.
- [ ] **Step 3: Implement the protocols, the session changes and `discord_voice.py`** as described above.
- [ ] **Step 4: Update `test_voice.py` mechanically.**
  - `FakeClient` becomes `FakeAudio` (drop `listen`).
  - `voice_channel(client)` becomes `voice_endpoint(audio)`, whose `connect(on_audio)` counts joins and returns `audio`, whose `post_activity` records text, and whose `present()` returns True.
  - Rename `channel=` to `endpoint=` and `session.client` to `session.audio`, and drop the `allowed_user_ids=` arguments.
  - `test_voice_ignores_other_users_and_flushes_one_utterance` keeps its flush half and feeds `session._on_audio(pcm)`. Its user filter is now covered by `test_endpoint_passes_only_allowed_speakers_audio`.
  - Drop the `assert not source.is_opus()` line.
- [ ] **Step 5: Wire it into `AssistantBot`.** `_join_voice` builds `DiscordVoiceEndpoint(channel, participants)` and passes `endpoint=`. The voice-chat and voice-state handlers read `self._voice_endpoint`. Update the voice tests in `test_discord_bot.py`: `_voice_session.channel` becomes `_voice_endpoint.channel`. Then run the full suite. Expected: PASS.
- [ ] **Step 6: Commit.** `git commit -am "Give voice sessions their audio through an endpoint"`

### Task 6: `ClaubCore` and the `Connector` protocol

**Files:**
- Create: `bot/src/claude_assistant/connector.py`, `bot/src/claude_assistant/claub_core.py`
- Modify: `discord_bot.py`. It keeps the Discord parts and gains the connector methods. Its `__init__` builds the core and attaches itself until Task 7 moves that wiring to `main.py`.
- Test: `bot/tests/test_claub_core.py` (create), `test_discord_bot.py`

**Interfaces:**
- Produces, in `connector.py`:

```python
@dataclass(frozen=True)
class Request:            # a message for an agent that nobody typed in the connector
    shown: str            # displayed as is, e.g. AGENT_MESSAGE_HEADER.format(sender=…) + text
    prompt: str           # what the agent receives
    label: str            # logs and failure notices, e.g. "message from Bookworm"
    kind: str             # archive kind: "agent", "api" or "voice"
    said: str             # archived as what the user side said
    steerable: bool = False
    title_source: str | None = None

@dataclass(frozen=True)
class VoiceCall:
    endpoint: VoiceEndpoint
    conversation_id: str | None   # where the call's requests and debrief go

class Connector(Protocol):
    name: str
    def owns(self, conversation_id: str) -> bool: ...
    def reachable(self, agent: str) -> bool: ...
    async def run_request(self, agent: str, request: Request, *, conversation_id: str | None = None,
                          on_conversation: Callable[[str], None] | None = None) -> str | None: ...
    async def post_new_conversation(self, agent: str, key: str, text: str, *, kind: str, title_source: str) -> str | None: ...
    async def post(self, agent: str, conversation_id: str, text: str, *, silent: bool = False) -> bool: ...
    async def has_conversation(self, agent: str, conversation_id: str) -> bool: ...
    async def notify(self, agent: str, text: str) -> None: ...
    async def prepare_voice_call(self, agent: str, initial_prompt: str) -> VoiceCall | str: ...
    async def run(self) -> None: ...
    async def close(self) -> None: ...
```

  The contracts the Discord implementation must honour, each moved from the method named:
  - `run_request` (`_run_channel_request` plus `_run_request_turn`). It shows the request, opening a conversation when `conversation_id` is None, calls `on_conversation(conversation_id)`, runs the turn through `core.runtime.run_turn` with typing and tool progress, and posts the reply. It returns the reply, or None when the turn failed or was dropped. It raises `RuntimeError(f"The Discord channel for {agent} is unavailable.")` when there is no channel, and `ValueError(f"thread {conversation_id} is not one of {agent}'s threads; leave thread_id out to start a new conversation")` for a foreign conversation.
  - `post_new_conversation` (`_post_in_new_thread`). `kind` is `"schedule"`, `"heartbeat"` or `"voice"`, which map to `SCHEDULED_ICON`, `HEARTBEAT_ICON` and `VOICE_ICON`. It calls `core.runtime.rekey` and `core.runtime.set_title` itself. It returns the new key, or None after falling back to the channel, in which case the conversation has been forgotten.
  - `post`. It posts into an existing conversation, through `_send_response(..., silent=True)` when silent and `_deliver_result` otherwise. It returns False when the thread is gone.
  - `owns`. It returns `conversation_id.isdigit()`.
  - `prepare_voice_call` (the Discord half of `_join_voice` plus `_voice_call_thread`). It returns `"Configured voice channel is unavailable."` or `"Join the configured voice channel first."` exactly as today.
- Produces, in `claub_core.py`:
  - `ClaubCore(*, config, runtime: AgentRuntime, schedule_store, firing_history=None, mcp_port=9400, api_token=None, api_port=9410)`, with attributes `config`, `runtime` and `small_model` (was `_small_model`), and the property `voice_session`.
  - `attach(connector: Connector) -> None` sets the one connector, and raises `RuntimeError` if one is already attached. Stage 2 replaces this.
  - The `connector` property is the only way flows reach a connector.
  - `async start() -> None` does what `setup_hook` did except slash-command sync and model listing: the scheduler, `runtime.supervise(self._on_agent_death)`, `runtime.reap_idle()`, the idle-compaction loop on Claude, the MCP server, the API server when there is a token, and the heartbeat loops. A second call raises `RuntimeError`.
  - `async shutdown() -> None` runs `finish_voice` on a live call first, then cancels its tasks, stops the scheduler, runs `runtime.stop_all()` and closes the archives. It does not close the connector.
  - `async run() -> None` installs the SIGTERM and SIGINT handlers, then runs `start()` and `await connector.run()`. In a `finally` it runs `shutdown()` and then `connector.close()`.
  - Flows, with bodies moved from `AssistantBot` and Discord calls replaced by connector calls:

    | Method | Was |
    |---|---|
    | `handle_scheduled(agent, prompt)` | `_handle_scheduled` |
    | `handle_heartbeat_escalation(agent, reason, upkeep=False)` | `_handle_heartbeat_escalation` |
    | `handle_memory_tidy(agent)` | `_handle_memory_tidy` |
    | `deliver_agent_message(agent, content, *, sender=None, message=None, thread_id=None) -> AgentReply` | `_deliver_agent_message` |
    | `api_agents() -> list[AgentInfo]` | `_api_agents` |
    | `api_submit(request) -> asyncio.Task[str \| None]` | `_api_submit` |
    | `join_voice(agent, initial_prompt) -> str` | `_join_voice` |
    | `voice_request(agent, message) -> str` | `_voice_request` |
    | `deliver_voice_handoff(agent, content) -> str` | `_deliver_voice_handoff` |
    | `finish_voice(session)` | `_finish_voice_session` |
    | `notify(agent, text)` | `_notify_channel` |
    | `_on_agent_death(agent)` | the notify in `_supervise_all` |
    | `_compact_and_note(conv, idle)` | Task 4's per-conversation task |

  - The call's conversation is held as `_voice_conversation_id: str | None`, which replaces `_voice_thread`.
  - `handle_scheduled` and `handle_heartbeat_escalation` return early when `not connector.reachable(agent)`, as today.
  - `api_submit` raises `ChannelUnavailable(f"The Discord channel for {request.agent} is unavailable.")` synchronously when the agent isn't reachable.
  - The `"Voice session started for %s"` and `"Voice session ended for %s"` log lines move with `join_voice` and `finish_voice`.

- Also moves to `claub_core.py`, because the flows build these texts: `AGENT_MESSAGE_HEADER`, `API_MESSAGE_HEADER`, `VOICE_REQUEST_HEADER`, `MAX_VOICE_REQUEST_CHARS`, `VOICE_DEBRIEF_EMPTY` and `VOICE_DEBRIEF_FAILED`. Tests import the debrief constants from there. The starter icons and `THREAD_ARCHIVE_MINUTES` stay with Discord.

- [ ] **Step 1: Write the failing tests** in `test_claub_core.py`.
  - `FakeConnector` has `name = "fake"` and `owns` returning True. `reachable(agent)` checks a `reachable_agents: set[str]` attribute that defaults to every configured agent. Each async method is an `AsyncMock`: `run_request`, `post_new_conversation`, `post`, `has_conversation`, `notify`, `prepare_voice_call`, `run` and `close`.
  - The `core` fixture uses a `main` and `journalist` config like `test_discord_bot.py`'s, an `AgentRuntime` with a real `SessionStore` and `ArchiveRegistry` under `tmp_path`, a `ScheduleStore`, and `ClaubCore` with `fake` attached.

```python
def test_core_has_no_discord_dependency() -> None:
    for module in (claub_core, connector):
        assert "import discord" not in Path(module.__file__).read_text()

@pytest.mark.asyncio
async def test_scheduled_post_opens_a_conversation_through_the_connector(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(return_value="done")
    await core.handle_scheduled("main", "water the plants")
    agent, key, text = fake.post_new_conversation.await_args.args
    assert (agent, text) == ("main", "done") and key.startswith("main:new-")
    assert fake.post_new_conversation.await_args.kwargs == {"kind": "schedule", "title_source": "water the plants\n\ndone"}

@pytest.mark.asyncio
async def test_scheduled_no_post_forgets_the_conversation(core, fake) -> None:
    core.runtime.run_turn = AsyncMock(return_value="[NO_POST]")
    await core.handle_scheduled("main", "check")
    fake.post_new_conversation.assert_not_awaited()

@pytest.mark.asyncio
async def test_scheduled_turn_needs_a_reachable_agent(core, fake) -> None:
    fake.reachable_agents = set()
    core.runtime.run_turn = AsyncMock()
    await core.handle_scheduled("main", "check")
    core.runtime.run_turn.assert_not_awaited()

@pytest.mark.asyncio
async def test_agent_message_continues_the_given_conversation(core, fake) -> None:
    fake.run_request.return_value = "ok"
    reply = await core.deliver_agent_message("journalist", "[message from agent main] hi",
                                             sender="main", message="hi", thread_id="700")
    request = fake.run_request.await_args.args[1]
    assert fake.run_request.await_args.kwargs["conversation_id"] == "700"
    assert request.kind == "agent" and request.shown == "\N{ROBOT FACE} **Message from main:**\nhi"
    assert reply.text == "ok"

def test_api_submit_refuses_an_unreachable_agent(core, fake) -> None:
    fake.reachable_agents = set()
    with pytest.raises(ChannelUnavailable, match="The Discord channel for main is unavailable."):
        core.api_submit(ApiMessage(agent="main", message="hi", source="HA", wait=False))
    fake.run_request.assert_not_awaited()

@pytest.mark.asyncio
async def test_shutdown_hands_off_a_live_call_before_the_connector_closes(core, fake) -> None:
    order: list[str] = []
    core._voice_session = SimpleNamespace(agent_name="main", stop=AsyncMock(side_effect=lambda: order.append("handoff")))
    fake.close = AsyncMock(side_effect=lambda: order.append("close"))
    fake.run = AsyncMock()                 # returns at once, as when the client stops
    with patch.object(core, "start", new=AsyncMock()):
        await core.run()
    assert order == ["handoff", "close"]

@pytest.mark.asyncio
async def test_start_twice_is_refused(core) -> None:
    with patch.object(core, "_start_mcp_server", new=AsyncMock()):
        await core.start()
        with pytest.raises(RuntimeError):
            await core.start()
    await core.shutdown()

@pytest.mark.asyncio
async def test_dead_agent_is_announced_through_the_connector(core, fake) -> None:
    await core._on_agent_death("main")
    fake.notify.assert_awaited_once_with("main", "Agent `main` died. Send a message to restart it.")
```

- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_claub_core.py -v`. Expected: FAIL with `ModuleNotFoundError: claude_assistant.claub_core`.
- [ ] **Step 3: Implement `connector.py` and `claub_core.py`.** Move the flows and the startup and shutdown pieces out of `AssistantBot`.
- [ ] **Step 4: Make `AssistantBot` a connector.**
  - Give it `name = "discord"` and implement the `Connector` methods by renaming and adapting `_run_channel_request`, `_post_in_new_thread` and `_notify_channel`, and splitting `_join_voice`.
  - Its `setup_hook` keeps only `_sync_slash_commands` and `_load_model_options`.
  - Its `on_voice_state_update` and voice-chat handling call `self.core.finish_voice(...)` and read `self.core.voice_session`.
  - Thread titles use `self.core.small_model`.
- [ ] **Step 5: Adapt `test_discord_bot.py`.**
  - The `bot` fixture still returns `AssistantBot`. Tests reach the core as `bot.core`: `bot.core.deliver_agent_message`, `bot.core.api_submit`, `bot.core.handle_scheduled`, `bot.core.join_voice`, `bot.core._voice_conversation_id`, `bot.core.voice_session`, and patch `bot.core.runtime.run_turn`.
  - Discord-visible assertions (channel and thread sends, headers, threads opened, reactions) stay as they are.
  - `test_setup_hook_is_assigned_not_on_ready` now asserts that `setup_hook` holds `_sync_slash_commands`. `test_on_ready_does_not_duplicate_init` asserts that repeated `on_ready` calls start nothing.
  - `test_setup_hook_starts_heartbeat_tasks`, `test_heartbeat_disabled_agent_gets_no_task` and `test_api_server_starts_only_with_a_token` move to `test_claub_core.py` against `core.start()`.
- [ ] **Step 6: Run the full suite.** Expected: PASS.
- [ ] **Step 7: Commit.** `git commit -am "Move Claub's flows into ClaubCore behind a Connector protocol"`

### Task 7: `DiscordConnector`, wiring in `main.py`, and docs

**Files:**
- Rename: `bot/src/claude_assistant/discord_bot.py` to `discord_connector.py`, and `bot/tests/test_discord_bot.py` to `test_discord_connector.py` (both with `git mv`)
- Modify: `main.py`, `debug_agent.py`, `heartbeat.py` (comment on line 51), `agent_messaging.py` (docstring on line 246), `test_safe_typing.py`, `AGENTS.md`, `README.md`, `docs/voice.md`, `.claude/skills/claub-logs/SKILL.md`

**Interfaces:**
- Produces:
  - `DiscordConnector(core: ClaubCore, token: str)`, which was `AssistantBot` and no longer builds the core. `run()` calls `self._client.start(token)`, and `close()` calls `self._client.close()`. The class keeps `router`.
  - In `main.py`, `main()` builds `SessionStore`, `ArchiveRegistry(claub_home / "data" / "archive")`, `AgentRuntime`, `ClaubCore` and `DiscordConnector`. It then calls `core.attach(discord)` and `asyncio.run(core.run())`.
- The test fixture helper is `make_discord(config, tmp_path, sessions=None) -> DiscordConnector`, defined in `test_discord_connector.py`. The autouse stubs patch `claude_assistant.discord_connector.generate_title` and `claude_assistant.discord_connector.list_models`.

- [ ] **Step 1: Write the failing test.** In `test_discord_connector.py`:

```python
def test_discord_bot_module_is_gone() -> None:
    assert importlib.util.find_spec("claude_assistant.discord_bot") is None

def test_main_wires_core_and_discord(monkeypatch, tmp_path) -> None:
    ran = {}
    monkeypatch.setattr("claude_assistant.main.asyncio.run", lambda coro: ran.setdefault("coro", coro).close())
    _main_with_minimal_instance(monkeypatch, tmp_path)   # sets CLAUB_HOME and DISCORD_BOT_TOKEN=x, patches main._resolve_paths to tmp files with a one-agent agents.yaml, then calls main.main()
    assert ran["coro"].__qualname__ == "ClaubCore.run"
```

- [ ] **Step 2: Run them and confirm they fail.** Run `uv run --extra dev pytest tests/test_discord_bot.py -k "gone or wires" -v`. Expected: FAIL, because the module still exists.
- [ ] **Step 3: Rename the files and wire `main.py`.** Use `git mv` for both files, rename the class, move the core construction out of the connector into `main.py`, and update imports in `debug_agent.py` and `test_safe_typing.py`.
- [ ] **Step 4: Update the docs in the same commit.**
  - `AGENTS.md`:
    - The architecture diagram shows Core (`ClaubCore`, `AgentRuntime`) plus connectors (Discord, HTTP API).
    - The Project Structure lists the new modules.
    - "Message Flow" names `DiscordConnector` and the core.
    - Line 364 reads `_open_thread` in `discord_connector.py`.
    - Line 374 points at `tests/test_discord_connector.py::test_on_ready_does_not_duplicate_init`.
    - Line 405 reads `ensure_authoring_symlink()` in `agent_runtime.py`.
  - `README.md` line 11 gets the diagram's new names.
  - `docs/voice.md` line 51: the session lives in `voice.py`, Discord audio in `discord_voice.py`, and routing in `claub_core.py` and `discord_connector.py`.
  - `claub-logs/SKILL.md` lines 24-25 name `discord_connector.py` and `claub_core.py`.
  - Fix the comments in `heartbeat.py` and `agent_messaging.py`.
  - Then run `grep -rn "discord_bot\|AssistantBot\|_ensure_authoring_symlink\|_merged_hooks" bot/src bot/tests scripts AGENTS.md README.md docs/voice.md .claude/skills`. Expected: no output.
- [ ] **Step 5: Run the full suite.** Expected: PASS.
- [ ] **Step 6: Commit.** `git commit -am "Discord is a connector: DiscordConnector, ClaubCore wired in main"`

### Task 8: Ship to every instance and verify

**Files:** none changed, unless verification finds a bug. If it does, go back to the owning task's tests.

- [ ] **Step 1: Run the full suite on the branch.** Run `cd bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py`. Expected: all pass, with the usual opt-in skips only.
- [ ] **Step 2: Record the thread-continuity baseline on all four instances,** before deploying. Read-only, and it prints counts only, never content. For each container (`claude-claub-1`, `claub-riley-claub-1`, `claub-sam-claub-1`, `claub-kim-claub-1`), run `docker exec <c> uv run --project /app/bot python -c "<script>"`. The script loads `SessionStore(Path('/claub/data/sessions.json'))` and counts keys whose conversation part is digits. For each, it checks `ArchiveRegistry(Path('/claub/data/archive')).get(agent).conversation(cid) is not None`, then prints `threads=<n> archived=<m>`. Save the four lines.
- [ ] **Step 3: Dry run.** Run `~/docker/claub-shared/deploy-all.sh --check`. Expected: the build and every config compile succeed, and nothing is recreated.
- [ ] **Step 4: Merge.** Run `git switch main && git merge --ff-only claub-app`. No push.
- [ ] **Step 5: Deploy.** Run `~/docker/claub-shared/deploy-all.sh`. Expected: every instance prints `<name> ok: Discord connected, claub:latest, claude CLI on its long-lived token`.
- [ ] **Step 6: Check the logs on every instance.** Run `docker logs --since <start> <c> 2>&1`. Expected: `Discord connected as`, `Registered 4 slash command(s)`, and `Started <n> heartbeat loop(s)`, with no `Traceback` and no `ERROR`.
- [ ] **Step 7: Rerun the step 2 script.** Expected: the same four `threads=… archived=…` lines.
- [ ] **Step 8: Real turns on Alan's instance.** This covers the request path, a new thread, tool progress and a scheduled post. From `~/Claude`, run `direnv exec . sh -c 'curl -s -X POST http://127.0.0.1:9410/api/agents/main/messages -H "Authorization: Bearer $CLAUB_API_TOKEN" -H "Content-Type: application/json" -d "{\"message\":\"Post-deploy check after the core/connector split: create a one-shot schedule two minutes from now whose prompt is: reply with one sentence saying the scheduled post works. Then reply with one sentence.\",\"source\":\"deploy check\",\"wait\":true,\"timeout\":120}"'`. Expected: `"status": "replied"`. Within about 3 minutes, `claude-claub-1`'s logs show the schedule firing for `main` and no `Scheduled task failed`, and `firing_history.json` gains an entry.
- [ ] **Step 9: Check the voice process.** Run `docker exec claude-claub-1 uv run --project /app/bot python -m claude_assistant.debug_agent main --voice -p "Say hello in one sentence."`. Expected: a one-sentence reply. A live Discord call (interruption and debrief) is Alan's next call. Per his working agreements it is not a completion step, and Task 5's tests cover the endpoint.
- [ ] **Step 10: Report.** Give the deployed commit, the four instances' check lines, the baseline and after counts, and the API reply status. The vault needs no edit: no location, ownership or dependency changed.

## Self-review notes

- **Spec coverage.** "The core" is covered by Tasks 3, 4 and 6 (conversations and turns), 5 (voice sessions) and 6 (flows). "Connectors" is Tasks 6 and 7. "HTTP API: left as it is" is Task 6, with the same contract and the same Discord posting. "Where agent-started conversations go" sends everything to the single attached connector in Stage 1, and Stage 2 adds the outreach choice behind `ClaubCore.connector`. "How we'll know it works, Stage 1" is Task 8. Core-served message history and reach-the-user events are Stage 2: `Connector` leaves room for them, and this plan doesn't build them.
- **Conversation IDs.** A Discord-owned conversation's core ID is its thread snowflake as a string. A pending one is `new-<hex>`. Stage 2's app connector will use its own prefix (for example `app-<hex>`) and own it through `owns()`. This is one opaque string type, one key format and no translation table, which satisfies "one path". Migrating to a namespaced Discord ID would rewrite `sessions.json` and four archives for no benefit.
