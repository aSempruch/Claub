import asyncio
import importlib.util
import logging
import discord
import pytest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from claude_assistant.turn_events import Narration, ToolUse, TurnResult
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.claub_core import ClaubCore
from claude_assistant.voice_calls import VOICE_DEBRIEF_EMPTY, VOICE_DEBRIEF_FAILED
from claude_assistant.connector import Connector, Request, TurnOutcome
from claude_assistant.discord.connector import DiscordConnector, _Progress
from claude_assistant.config import AssistantConfig
from claude_assistant.model_catalog import ModelOption
from claude_assistant.store import Store
from tests.fakes import Said, _FakeProcess, _compacting_build, _fake_build, _live_process, _ticks, make_topics, place


def make_discord(config: AssistantConfig, tmp_path: Path, channels: dict[str, str] | None = None,
                 titles: dict[str, str] | None = None, settings: dict[str, Any] | None = None) -> DiscordConnector:
    """A Discord connector attached to a core for *config*, on a store in *tmp_path*.

    *channels* maps each top-level topic's label to its Discord channel (default main 100, journalist 200),
    *titles* its display names, *settings* the settings of ``main``.
    """
    channels = channels or {"main": "100", "journalist": "200"}
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    layout = make_topics(store, tmp_path, tuple(channels), titles=titles, channels=channels)
    for key, value in (settings or {}).items():
        store.topics.set_setting(store.topics.id_of("main"), key, value, actor="test")
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[])
    core = ClaubCore(config=config, runtime=runtime)
    discord_connector = DiscordConnector(core, "")
    core.attach(discord_connector)
    return discord_connector


@pytest.fixture
def config() -> AssistantConfig:
    # The users the tests speak as (1, 7): an empty list would allow nobody.
    return AssistantConfig(allowed_user_ids={"1", "7"})


@pytest.fixture(autouse=True)
def _voice_server(monkeypatch):
    """The deployment names the voice server; calls here never reach it."""
    monkeypatch.setenv("CLAUB_VOICE_SERVER_URL", "ws://voice.test:10301")


@pytest.fixture(autouse=True)
def _no_title_model():
    """Thread titles come from a real model call; tests never make one."""
    with patch("claude_assistant.discord.connector.generate_title", new=AsyncMock(return_value=None)):
        yield


@pytest.fixture(autouse=True)
def _no_model_listing():
    """setup_hook lists /model options by starting the real CLI; tests never start one.

    Besides running whatever ``claude`` is on PATH, the listing hung the suite on
    Python 3.12: closing the test's event loop cancelled asyncio's own pipe-connect
    task for that subprocess, after which the transport's cleanup never finishes.
    """
    with patch("claude_assistant.discord.connector.list_models", new=AsyncMock(return_value=[])):
        yield


def _typing_cm() -> AsyncMock:
    cm = AsyncMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


def _thread(thread_id: int = 300, parent_id: int = 100) -> MagicMock:
    """A Discord thread in the channel *parent_id*."""
    thread = MagicMock(spec=discord.Thread)
    thread.id = thread_id
    thread.parent_id = parent_id
    thread.name = "thread"
    thread.send = AsyncMock()
    thread.typing = MagicMock(return_value=_typing_cm())
    return thread


@pytest.fixture
def bot(config: AssistantConfig, tmp_path: Path) -> DiscordConnector:
    return make_discord(config, tmp_path)


def thread_conv(bot: DiscordConnector, thread_id: int, agent: str = "main") -> str:
    """The conversation of *agent*'s Discord thread *thread_id*, as the connector resolves it."""
    return bot.core.runtime.conversation_for(agent, "discord", thread_id)


def store(bot: DiscordConnector) -> Store:
    return bot.core.runtime.store


def test_discord_bot_module_is_gone() -> None:
    assert importlib.util.find_spec("claude_assistant.discord_bot") is None


def _main_with_minimal_instance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run main.main() against a one-agent instance in *tmp_path*."""
    from claude_assistant import main
    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    monkeypatch.setattr(main, "load_dotenv", lambda *args, **kwargs: None)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "agents.yaml").write_text("app_enabled: false\n")
    monkeypatch.setattr(main, "_resolve_paths", lambda: (tmp_path, config_dir))
    main.main()


def test_main_wires_core_and_discord(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran = {}

    def run(coro) -> None:
        ran["coro"], ran["core"] = coro, coro.cr_frame.f_locals["self"]
        coro.close()

    monkeypatch.setattr("claude_assistant.main.asyncio.run", run)
    _main_with_minimal_instance(monkeypatch, tmp_path)
    assert ran["coro"].__qualname__ == "ClaubCore.run"
    core = ran["core"]
    assert type(core.home).__name__ == "DiscordConnector"
    assert core.home.core is core
    assert core.home._token == "x"


def test_main_checks_the_databases_before_starting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran = {}

    def run(coro) -> None:
        ran["core"] = coro.cr_frame.f_locals["self"]
        coro.close()

    monkeypatch.setattr("claude_assistant.main.asyncio.run", run)
    _main_with_minimal_instance(monkeypatch, tmp_path)
    assert ran["core"].integrity == {}  # the first start creates the database after the check
    ran["core"].runtime.store.close()
    from claude_assistant import main
    main.main()  # the next start checks it
    assert ran["core"].integrity == {tmp_path / "data" / "claub.sqlite3": "ok"}


def test_connector_methods_take_the_protocols_parameters() -> None:
    """Callers may pass any Connector argument by keyword."""
    import inspect
    methods = [
        name for name, value in vars(Connector).items()
        if inspect.isfunction(value) and not name.startswith("_")
    ]
    assert "post_new_conversation" in methods
    for name in methods:
        expected = inspect.signature(getattr(Connector, name)).parameters
        actual = inspect.signature(getattr(DiscordConnector, name)).parameters
        assert [(p.name, p.kind) for p in actual.values()] == [(p.name, p.kind) for p in expected.values()], name


def test_connector_reads_the_cores_config(bot: DiscordConnector) -> None:
    assert not hasattr(bot, "config")


def test_bot_creates_router(bot: DiscordConnector) -> None:
    assert bot.router.route("100") == "main"
    assert bot.router.route("200") == "journalist"
    assert bot.router.route("999") is None


def test_bot_starts_with_no_processes(bot: DiscordConnector) -> None:
    assert bot.core.runtime.live() == []


def test_setup_hook_is_assigned_not_on_ready(bot: DiscordConnector) -> None:
    """Init must live in setup_hook (fires once) not on_ready (fires per reconnect).

    Regression: previously init was in on_ready and every Discord reconnect
    spawned a duplicate supervisor/reaper/scheduler and tried to re-bind the
    MCP server port, crashing the bot. Those now start in ClaubCore.start;
    the slash-command sync stays in setup_hook.
    """
    assert bot._client.setup_hook.__name__ == "setup_hook"
    # The Client base method is `pass`-only; ours has real init code.
    import inspect
    src = inspect.getsource(bot._client.setup_hook)
    assert "_sync_slash_commands" in src


@pytest.mark.asyncio
async def test_on_ready_does_not_duplicate_init(bot: DiscordConnector) -> None:
    """Calling on_ready repeatedly (simulating reconnects) must start nothing."""
    # @client.event registers the handler by setattr(client, 'on_ready', coro).
    on_ready = bot._client.on_ready
    with patch.object(bot.core, "start", new=AsyncMock()) as start, \
            patch.object(bot, "_sync_slash_commands", new=AsyncMock()) as sync:
        for _ in range(3):
            await on_ready()
        await asyncio.sleep(0)
    start.assert_not_awaited()
    sync.assert_not_awaited()
    assert bot._slash_sync_task is None and bot._model_options_task is None


@pytest.mark.asyncio
async def test_handle_reset_thread_running_on_the_process(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    mock_process = MagicMock()
    mock_process.stop = AsyncMock()
    conversation = thread_conv(bot, 300)
    store(bot).sessions.set(conversation, "s-before")
    place(bot.core.runtime, conversation, mock_process)
    await bot._handle_reset(thread, thread.send)
    # The next generation starts without a session; the conversation and its thread stay.
    assert store(bot).conversations.generation(conversation) == 1
    assert store(bot).sessions.current(conversation) is None
    assert store(bot).conversations.external_id(conversation, "discord") == "300"
    mock_process.stop.assert_called_once()
    assert bot.core.runtime.process_of(conversation) is None


@pytest.mark.asyncio
async def test_handle_reset_other_thread_leaves_the_process(bot: DiscordConnector) -> None:
    """Clearing a thread the process is not on only forgets that thread's session."""
    thread = _thread(301, parent_id=200)
    mock_process = MagicMock()
    mock_process.stop = AsyncMock()
    place(bot.core.runtime, thread_conv(bot, 999, "journalist"), mock_process, "journalist", running="chat" if mock_process.busy is True else None)
    await bot._handle_reset(thread, thread.send)
    assert store(bot).conversations.generation(thread_conv(bot, 301, "journalist")) == 1
    assert store(bot).conversations.generation(thread_conv(bot, 999, "journalist")) == 0
    mock_process.stop.assert_not_called()
    assert bot.core.runtime.process_of(thread_conv(bot, 999, "journalist")) is mock_process


@pytest.mark.asyncio
async def test_stop_in_a_thread_stops_its_conversation(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    reply = AsyncMock()
    with patch.object(bot.core.runtime, "stop_conversation", new=AsyncMock(return_value=True)) as stop, \
            patch.object(bot.core.runtime, "stop_agent", new=AsyncMock()) as stop_agent:
        await bot._handle_stop(thread, reply)
    stop.assert_awaited_once_with(thread_conv(bot, 300))
    stop_agent.assert_not_awaited()
    reply.assert_awaited_once_with("Stopped.")


@pytest.mark.asyncio
async def test_stop_in_the_channel_stops_every_running_turn_of_the_agent(bot: DiscordConnector) -> None:
    channel = _channel(100)
    reply = AsyncMock()
    with patch.object(bot.core.runtime, "stop_agent", new=AsyncMock(return_value=["c_1", "c_2"])) as stop_agent:
        await bot._handle_stop(channel, reply)
    stop_agent.assert_awaited_once_with("main")
    reply.assert_awaited_once_with("Stopped 2 running turns of `main`.")


@pytest.mark.asyncio
async def test_handle_reset_in_the_channel_explains_threads(bot: DiscordConnector) -> None:
    ch = _channel(100)
    await bot._handle_reset(ch, ch.send)
    assert store(bot).conversations.count() == 0
    assert "inside a thread" in ch.send.await_args.args[0]


@pytest.mark.asyncio
async def test_handle_reset_unknown_channel(bot: DiscordConnector) -> None:
    msg = MagicMock()
    msg.channel.id = 999
    msg.channel.send = AsyncMock()
    await bot._handle_reset(msg.channel, msg.channel.send)
    assert store(bot).conversations.count() == 0


@pytest.mark.asyncio
async def test_handle_agent_message_appends_attachment_footer(
    bot: DiscordConnector, tmp_path: Path
) -> None:
    """When a Discord message has attachments, the bot downloads them and
    appends a footer to the content passed to the agent process."""
    captured: dict[str, str] = {}

    async def fake_run_turn(agent_name: str, content: str, **kwargs: Any) -> str:
        captured["agent"] = agent_name
        captured["content"] = content
        return TurnResult("ok")

    # FakeAttachment mirrors discord.Attachment surface; writes payload on save.
    class FakeAttachment:
        def __init__(self) -> None:
            self.filename = "hi.txt"
            self.size = 5
            self.content_type = "text/plain"

        async def save(self, fp: Any) -> int:
            Path(fp).write_bytes(b"hello")
            return 5

    msg = MagicMock()
    msg.channel.id = 100  # routes to "main"
    msg.channel.send = AsyncMock()
    # Need a real async-context-manager for `async with channel.typing()`
    typing_cm = AsyncMock()
    typing_cm.__aenter__ = AsyncMock(return_value=None)
    typing_cm.__aexit__ = AsyncMock(return_value=None)
    msg.channel.typing = MagicMock(return_value=typing_cm)
    msg.id = 555
    msg.attachments = [FakeAttachment()]

    with patch.object(bot.core.runtime, "run_turn", side_effect=fake_run_turn):
        with patch.object(bot, "_send_chunked", new=AsyncMock()):
            await bot._handle_agent_message(
                msg, "main", "hello agent", conv=bot.core.runtime.new_conversation("main", "chat"),
            )

    assert captured["agent"] == "main"
    assert captured["content"].startswith("hello agent")
    assert "[Attachments" in captured["content"]
    assert "hi.txt" in captured["content"]
    # Written under the instance's home, not /tmp
    assert (bot.core.runtime.layout.attachments_dir / "main" / "555" / "hi.txt").read_bytes() == b"hello"
    assert bot.core.runtime.layout.attachments_dir.is_relative_to(tmp_path)


# --- _deliver_result: resilient Discord delivery (timeout + retry + no silent loss) ---
# Regression: during the 2026-07-16 Discord API incident, a webhook send hung
# forever inside discord.py with no timeout; the agent's reply was silently
# discarded and the handler task stayed parked. Delivery must be bounded,
# retried once, and loudly logged on total failure — never raised, never silent.


@pytest.mark.asyncio
async def test_deliver_result_sends_once_on_success(bot: DiscordConnector) -> None:
    channel = MagicMock()
    with patch.object(bot, "_send_chunked", new=AsyncMock()) as send:
        await bot._deliver_result(channel, "main", "hello")
    send.assert_awaited_once()
    assert send.await_args.args[:3] == (channel, "main", "hello")


@pytest.mark.asyncio
async def test_deliver_result_retries_once_after_failure(bot: DiscordConnector) -> None:
    channel = MagicMock()
    send = AsyncMock(side_effect=[RuntimeError("discord 500"), None])
    with patch.object(bot, "_send_chunked", new=send):
        await bot._deliver_result(channel, "main", "hello")
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_deliver_result_times_out_hung_send_and_retries(bot: DiscordConnector) -> None:
    channel = MagicMock()
    calls = []

    async def hang_then_succeed(*args: Any) -> None:
        calls.append(args)
        if len(calls) == 1:
            await asyncio.sleep(60)  # simulates webhook call wedged in discord.py

    with patch.object(bot, "_send_chunked", new=hang_then_succeed):
        with patch.object(bot, "DELIVER_TIMEOUT_S", 0.05):
            await bot._deliver_result(channel, "main", "hello")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_deliver_result_logs_error_when_all_attempts_fail(
    bot: DiscordConnector, caplog: pytest.LogCaptureFixture
) -> None:
    channel = MagicMock()
    send = AsyncMock(side_effect=RuntimeError("discord down"))
    with patch.object(bot, "_send_chunked", new=send):
        with caplog.at_level("ERROR"):
            # Must not raise — a lost reply is logged, not propagated
            await bot._deliver_result(channel, "main", "x" * 1790)
    assert send.await_count == 2
    assert any(
        "main" in r.message and "1790" in r.message
        for r in caplog.records if r.levelname == "ERROR"
    )


def _channel(channel_id: int) -> MagicMock:
    channel = MagicMock()
    channel.id = channel_id
    channel.send = AsyncMock()
    return channel


@pytest.mark.asyncio
async def test_handle_model_set(bot: DiscordConnector) -> None:
    mock_process = _live_process()
    place(bot.core.runtime, thread_conv(bot, 300), mock_process)

    ch = _channel(100)
    await bot._handle_model(ch, "opus", ch.send)

    # The channel's model is the agent topic's default.
    assert store(bot).topics.by_agent("main").settings["channel_model"] == "opus"
    assert bot.core.runtime.models.agent_model("main") == "opus"
    reply = ch.send.call_args.args[0]
    assert "`opus`" in reply
    assert "next message" in reply
    # The restart is lazy (_process_for), so the command tears nothing down.
    mock_process.stop.assert_not_called()
    assert bot.core.runtime.process_of(thread_conv(bot, 300)) is mock_process


@pytest.mark.asyncio
async def test_handle_model_while_busy_leaves_the_turn_alone(bot: DiscordConnector) -> None:
    """Regression: /model used to stop() mid-turn *and* mark the agent reaped, so
    run_turn re-raised instead of retrying — the in-flight reply was lost."""
    mock_process = _live_process(busy=True)
    place(bot.core.runtime, thread_conv(bot, 300), mock_process, running="chat")

    ch = _channel(100)
    await bot._handle_model(ch, "opus", ch.send)

    assert bot.core.runtime.models.agent_model("main") == "opus"
    mock_process.stop.assert_not_called()
    assert bot.core.runtime.process_of(thread_conv(bot, 300)) is mock_process
    reply = ch.send.call_args.args[0]
    assert "after the current turn" in reply


@pytest.fixture
def real_sessions_bot(config: AssistantConfig, tmp_path: Path) -> DiscordConnector:
    _FakeProcess.made = []
    return make_discord(config, tmp_path)


@pytest.mark.asyncio
async def test_handle_model_reset(bot: DiscordConnector) -> None:
    bot.core.runtime.models.set_agent_model("main", "opus")
    ch = _channel(100)
    await bot._handle_model(ch, "reset", ch.send)
    assert bot.core.runtime.models.agent_model("main") is None
    assert "reset to `CLI default` (was `opus`)" in ch.send.call_args.args[0]


@pytest.mark.asyncio
async def test_handle_model_show_override(bot: DiscordConnector) -> None:
    bot.core.runtime.models.set_agent_model("main", "opus")
    ch = _channel(100)
    await bot._handle_model(ch, "", ch.send)
    assert bot.core.runtime.models.agent_model("main") == "opus"
    reply = ch.send.call_args.args[0]
    assert "`opus`" in reply and "channel override" in reply


@pytest.mark.asyncio
async def test_handle_model_in_a_thread_is_the_conversations_own(bot: DiscordConnector) -> None:
    bot.core.runtime.models.set_agent_model("main", "sonnet")
    thread = _thread(300, parent_id=100)
    await bot._handle_model(thread, "", thread.send)
    assert thread.send.call_args.args[0] == "Model: `sonnet` (channel override)"
    await bot._handle_model(thread, "opus", thread.send)
    conversation = thread_conv(bot, 300)
    assert store(bot).conversations.get(conversation).model_override == "opus"
    assert bot.core.runtime.models.agent_model("main") == "sonnet"
    assert bot.core.runtime.models.effective_model("main", conversation) == "opus"
    await bot._handle_model(thread, "reset", thread.send)
    assert "reset to `sonnet` (was `opus`)" in thread.send.call_args.args[0]
    assert bot.core.runtime.models.effective_model("main", conversation) == "sonnet"


@pytest.mark.asyncio
async def test_handle_model_show_default(bot: DiscordConnector) -> None:
    ch = _channel(100)
    await bot._handle_model(ch, "", ch.send)
    reply = ch.send.call_args.args[0]
    assert "CLI default" in reply


@pytest.mark.asyncio
async def test_handle_model_unknown_channel(bot: DiscordConnector) -> None:
    ch = _channel(999)
    await bot._handle_model(ch, "opus", ch.send)
    models = bot.core.runtime.models
    assert models.agent_model("main") is None and models.agent_model("journalist") is None
    ch.send.assert_not_called()


@pytest.mark.asyncio
async def test_typed_command_text_is_an_ordinary_agent_message(bot: DiscordConnector) -> None:
    """Commands are Discord slash commands; typed "/model opus" is just chat."""
    bot._handle_agent_message = AsyncMock()
    thread = _thread(300, parent_id=100)
    msg = MagicMock()
    msg.channel = thread
    msg.type = discord.MessageType.default
    msg.content = "/model opus"
    await bot._handle_message(msg)
    bot._handle_agent_message.assert_awaited_once_with(
        msg, "main", "/model opus", channel=thread, conv=thread_conv(bot, 300),
    )
    assert store(bot).conversations.get(thread_conv(bot, 300)).model_override is None


def _channel_msg(content: str = "plan a trip to Lisbon", channel_id: int = 100) -> MagicMock:
    msg = MagicMock()
    msg.channel.id = channel_id
    msg.channel.send = AsyncMock()
    msg.type = discord.MessageType.default
    msg.content = content
    msg.attachments = []
    return msg


@pytest.mark.asyncio
async def test_message_in_the_channel_starts_a_conversation_thread(bot: DiscordConnector) -> None:
    bot._handle_agent_message = AsyncMock()
    thread = _thread(400, parent_id=100)
    msg = _channel_msg()
    msg.create_thread = AsyncMock(return_value=thread)
    with patch.object(bot, "_retitle", new=AsyncMock()) as retitle:
        await bot._handle_message(msg)
        await asyncio.gather(*bot._tasks)

    kwargs = msg.create_thread.await_args.kwargs
    assert kwargs["name"] == "plan a trip to Lisbon"
    assert kwargs["auto_archive_duration"] == 10080
    retitle.assert_awaited_once_with(thread, "plan a trip to Lisbon")
    bot._handle_agent_message.assert_awaited_once_with(
        msg, "main", "plan a trip to Lisbon", channel=thread, conv=thread_conv(bot, 400),
    )


@pytest.mark.asyncio
async def test_with_titles_off_threads_keep_the_name_cut_from_the_message(tmp_path: Path) -> None:
    """``titles.enabled: false``: no one-shot model call names a thread, here or for a turn Claub started."""
    bot = make_discord(AssistantConfig(titles_enabled=False), tmp_path)
    thread = _thread(400)
    with patch("claude_assistant.discord.connector.generate_title", new=AsyncMock(return_value="Lisbon Trip")) as title:
        await bot._retitle(thread, "plan a trip to Lisbon")
        assert await bot._title("plan a trip to Lisbon") == "plan a trip to Lisbon"
    title.assert_not_awaited()
    thread.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_thread_is_titled_while_its_first_turn_runs(bot: DiscordConnector) -> None:
    titled = asyncio.Event()

    async def turn(*args: Any, **kwargs: Any) -> None:
        # Times out if the title waits for the turn to end.
        await asyncio.wait_for(titled.wait(), timeout=1)

    async def retitle(thread: Any, source: str) -> None:
        titled.set()

    bot._handle_agent_message = AsyncMock(side_effect=turn)
    msg = _channel_msg()
    msg.create_thread = AsyncMock(return_value=_thread(400))
    with patch.object(bot, "_retitle", side_effect=retitle):
        await bot._handle_message(msg)


@pytest.mark.asyncio
async def test_request_thread_is_titled_while_its_turn_runs(bot: DiscordConnector) -> None:
    titled: list[str] = []
    title_started = asyncio.Event()
    shown = MagicMock()
    shown.create_thread = AsyncMock(return_value=_thread())
    channel = _text_channel()
    channel.send = AsyncMock(return_value=shown)
    bot._deliver_result = AsyncMock()

    async def send(*args: Any, **kwargs: Any) -> str:
        await asyncio.wait_for(title_started.wait(), timeout=1)
        return TurnResult("ok")

    async def retitle(thread: Any, source: str) -> None:
        titled.append(source)
        title_started.set()

    bot.core.runtime.run_turn = send
    with patch.object(bot, "_retitle", side_effect=retitle), \
            patch.object(bot._client, "get_channel", return_value=channel):
        await bot.run_request("main", _request("dinner plans"))
    assert titled == ["dinner plans"]


@pytest.mark.asyncio
async def test_message_routes_by_the_threads_parent_channel(bot: DiscordConnector) -> None:
    bot._handle_agent_message = AsyncMock()
    msg = _channel_msg()
    msg.channel = _thread(401, parent_id=200)
    await bot._handle_message(msg)
    assert bot._handle_agent_message.await_args.kwargs["conv"] == thread_conv(bot, 401, "journalist")

    msg.channel = _thread(402, parent_id=999)  # another instance's channel
    await bot._handle_message(msg)
    assert bot._handle_agent_message.await_count == 1


@pytest.mark.asyncio
async def test_messages_racing_for_a_new_thread_share_one_conversation(bot: DiscordConnector) -> None:
    """Review focus 2: the message that opens a thread and two more in it at once -> one conversation, one link."""
    thread = _thread(450, parent_id=100)
    opener = _channel_msg("start here")
    opener.create_thread = AsyncMock(return_value=thread)
    in_thread = []
    for text in ("one", "two"):
        msg = _channel_msg(text)
        msg.channel = thread
        in_thread.append(msg)
    seen: list[str] = []
    both = asyncio.Event()

    async def turn(agent, conv, content, **kwargs):
        seen.append(conv)
        if len(seen) == 3:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        return TurnOutcome(status="replied", text="ok", raw="ok")

    with patch.object(bot.core, "run_conversation_turn", side_effect=turn), \
            patch.object(bot, "_retitle", new=AsyncMock()), \
            patch.object(bot, "_deliver_result", new=AsyncMock()):
        await asyncio.gather(*(bot._handle_message(m) for m in (opener, *in_thread)))
    assert len(seen) == 3 and len(set(seen)) == 1
    assert store(bot).conversations.count() == 1
    assert store(bot).conversations.links(seen[0]) == {"discord": "450"}
    assert store(bot).db.one("SELECT COUNT(*) FROM connector_links WHERE conversation_id IS NOT NULL")[0] == 1


@pytest.mark.asyncio
async def test_system_messages_are_ignored(bot: DiscordConnector) -> None:
    bot._handle_agent_message = AsyncMock()
    msg = _channel_msg()
    msg.type = discord.MessageType.pins_add
    msg.create_thread = AsyncMock()
    await bot._handle_message(msg)
    msg.create_thread.assert_not_awaited()
    bot._handle_agent_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_thread_open_failure_is_reported_in_the_channel(bot: DiscordConnector) -> None:
    bot._handle_agent_message = AsyncMock()
    msg = _channel_msg()
    msg.create_thread = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Permissions"))
    await bot._handle_message(msg)
    bot._handle_agent_message.assert_not_awaited()
    assert "Could not open a thread" in msg.channel.send.await_args.args[0]


@pytest.mark.asyncio
async def test_retitle_renames_the_thread_with_the_short_title(bot: DiscordConnector) -> None:
    thread = _thread()
    thread.edit = AsyncMock()
    with patch("claude_assistant.discord.connector.generate_title", new=AsyncMock(return_value="Lisbon Trip")):
        await bot._retitle(thread, "plan a trip to Lisbon")
    thread.edit.assert_awaited_once_with(name="Lisbon Trip")

    thread.edit.reset_mock()
    await bot._retitle(thread, "anything")  # no title: the provisional name stays
    thread.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_compact_sends_raw_command_and_two_messages(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    with patch.object(
        bot.core.runtime, "run_turn", new=AsyncMock(return_value=TurnResult(""))
    ) as mock_send:
        await bot._handle_compact(thread, thread.send)
    # Sends the literal slash command with raw=True so the time prefix
    # doesn't corrupt it.
    mock_send.assert_awaited_once_with("main", "/compact", raw=True, conv=thread_conv(bot, 300))
    # Two channel messages: a start notice and a completion notice.
    sent = [c.args[0] for c in thread.send.await_args_list]
    assert any("Compacting" in s for s in sent)
    assert "Compaction complete." in sent


@pytest.mark.asyncio
async def test_handle_compact_in_the_channel_explains_threads(bot: DiscordConnector) -> None:
    ch = _channel(100)
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock()) as mock_send:
        await bot._handle_compact(ch, ch.send)
    mock_send.assert_not_awaited()
    assert "inside a thread" in ch.send.await_args.args[0]


@pytest.mark.asyncio
async def test_handle_compact_surfaces_cli_noop_message(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    with patch.object(
        bot.core.runtime, "run_turn",
        new=AsyncMock(return_value=TurnResult("Not enough messages to compact.")),
    ):
        await bot._handle_compact(thread, thread.send)
    sent = [c.args[0] for c in thread.send.await_args_list]
    assert "Not enough messages to compact." in sent


@pytest.mark.asyncio
async def test_handle_compact_reports_queued_when_busy(bot: DiscordConnector) -> None:
    """Mid-turn /compact queues on the FIFO turn lock — say so rather than
    posting "Compacting…" and going silent for the length of the turn."""
    place(bot.core.runtime, thread_conv(bot, 300), _live_process(busy=True), running="chat")
    thread = _thread(300, parent_id=100)
    with patch.object(
        bot.core.runtime, "run_turn", new=AsyncMock(return_value=TurnResult(""))
    ) as mock_send:
        await bot._handle_compact(thread, thread.send)

    sent = [c.args[0] for c in thread.send.await_args_list]
    assert any("mid-turn" in s for s in sent)
    assert not any("Compacting" in s for s in sent)
    mock_send.assert_awaited_once_with("main", "/compact", raw=True, conv=thread_conv(bot, 300))


@pytest.mark.asyncio
async def test_handle_compact_unknown_channel(bot: DiscordConnector) -> None:
    msg = MagicMock()
    msg.channel.id = 999
    msg.channel.send = AsyncMock()
    msg.content = "/compact"
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock()) as mock_send:
        await bot._handle_compact(msg.channel, msg.channel.send)
    mock_send.assert_not_awaited()
    msg.channel.send.assert_not_called()


def _interaction(channel_id: int = 100, user_id: int = 1, channel: Any = None) -> MagicMock:
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.channel = channel or _channel(channel_id)
    interaction.response.defer = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    return interaction


def test_slash_commands_registered(bot: DiscordConnector) -> None:
    assert {c.name for c in bot._tree.get_commands()} == {"clear", "stop", "compact", "model"}


@pytest.mark.asyncio
async def test_slash_command_leaves_other_channels_to_their_instance(bot: DiscordConnector) -> None:
    """Instances share the bot token, so an unrouted channel may be another's."""
    interaction = _interaction(channel_id=999)
    handler = AsyncMock()
    await bot._run_slash_command(interaction, handler)
    interaction.response.defer.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_command_ignores_disallowed_user(tmp_path: Path) -> None:
    bot = make_discord(AssistantConfig(allowed_user_ids=["1"]), tmp_path, {"main": "100"})
    interaction = _interaction(user_id=2)
    handler = AsyncMock()
    await bot._run_slash_command(interaction, handler)
    interaction.response.defer.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_command_first_reply_answers_the_interaction(bot: DiscordConnector) -> None:
    interaction = _interaction()

    async def handler(channel: Any, reply: Any) -> None:
        await reply("first")
        await reply("second")

    await bot._run_slash_command(interaction, handler)
    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once_with(content="first")
    interaction.channel.send.assert_awaited_once_with("second")
    interaction.delete_original_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_command_without_reply_clears_thinking_state(bot: DiscordConnector) -> None:
    interaction = _interaction()
    with pytest.raises(RuntimeError):
        await bot._run_slash_command(interaction, AsyncMock(side_effect=RuntimeError("boom")))
    interaction.delete_original_response.assert_awaited_once()


@pytest.mark.asyncio
async def test_slash_compact_notice_answers_and_result_goes_to_channel(bot: DiscordConnector) -> None:
    interaction = _interaction(channel=_thread(300, parent_id=100))
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock(return_value=TurnResult(""))) as send:
        await bot._tree.get_command("compact").callback(interaction)
    send.assert_awaited_once_with("main", "/compact", raw=True, conv=thread_conv(bot, 300))
    interaction.edit_original_response.assert_awaited_once_with(content="Compacting this conversation…")
    interaction.channel.send.assert_awaited_once_with("Compaction complete.")


@pytest.mark.asyncio
async def test_slash_model_passes_its_argument(bot: DiscordConnector) -> None:
    interaction = _interaction()
    await bot._tree.get_command("model").callback(interaction, name=" opus ")
    assert bot.core.runtime.models.agent_model("main") == "opus"
    assert "`opus`" in interaction.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_slash_clear_resets_the_threads_conversation(bot: DiscordConnector) -> None:
    interaction = _interaction(channel=_thread(301, parent_id=200))
    await bot._tree.get_command("clear").callback(interaction)
    assert store(bot).conversations.generation(thread_conv(bot, 301, "journalist")) == 1
    assert "cleared" in interaction.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_slash_model_in_a_thread_sets_the_threads_model(bot: DiscordConnector) -> None:
    interaction = _interaction(channel=_thread(301, parent_id=200))
    await bot._tree.get_command("model").callback(interaction, name="opus")
    assert bot.core.runtime.models.conversation_model(thread_conv(bot, 301, "journalist")) == "opus"
    assert bot.core.runtime.models.agent_model("journalist") is None
    assert "this thread" in interaction.edit_original_response.await_args.kwargs["content"]


def test_model_choices_filter_backend_models_and_offer_reset(bot: DiscordConnector) -> None:
    bot._model_options = [
        ModelOption("opus", "Opus 5.5 — Most capable"),
        ModelOption("sonnet", "Sonnet 5 — Most efficient"),
    ]
    assert [o.value for o in bot._model_choices("")] == ["opus", "sonnet", "reset"]
    assert [o.value for o in bot._model_choices("SON")] == ["sonnet"]
    # Display names match too, not just values.
    assert [o.value for o in bot._model_choices("capable")] == ["opus"]


def test_model_choices_respect_discord_limit(bot: DiscordConnector) -> None:
    bot._model_options = [ModelOption(f"m{i}", f"Model {i}") for i in range(40)]
    assert len(bot._model_choices("")) == 25


@pytest.mark.asyncio
async def test_model_options_load_failure_leaves_reset_only(bot: DiscordConnector) -> None:
    with patch("claude_assistant.discord.connector.list_models", new=AsyncMock(side_effect=RuntimeError("no cli"))):
        await bot._load_model_options()
    assert [o.value for o in bot._model_choices("")] == ["reset"]


@pytest.mark.asyncio
async def test_slash_command_sync_failure_is_logged_not_raised(bot: DiscordConnector) -> None:
    bot._tree.sync = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "down"))
    await bot._sync_slash_commands()


# --- Webhook username model tag: "Journalist [opus]" ---


def _webhook_bot(tmp_path: Path, *, agent_model: str | None = None,
                 global_model: str | None = None) -> DiscordConnector:
    return make_discord(AssistantConfig(model=global_model), tmp_path, {"main": "100"},
                        titles={"main": "Journalist"}, settings={"model": agent_model} if agent_model else None)


async def _webhook_username(bot: DiscordConnector) -> str:
    """The username of a message posted in thread 300."""
    webhook = MagicMock()
    webhook.send = AsyncMock()
    with patch.object(bot, "_get_or_create_webhook", new=AsyncMock(return_value=webhook)):
        await bot._webhook_send(_thread(300, parent_id=100), "main", "hi")
    return webhook.send.call_args.kwargs["username"]


@pytest.mark.asyncio
async def test_webhook_username_tags_session_override(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, agent_model="sonnet")
    bot.core.runtime.models.set_agent_model("main", "opus")
    assert await _webhook_username(bot) == "Journalist [opus]"
    bot.core.runtime.models.set_conversation_model(thread_conv(bot, 300), "haiku")
    assert await _webhook_username(bot) == "Journalist [haiku]"


@pytest.mark.asyncio
async def test_webhook_username_tags_config_model_verbatim(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, agent_model="claude-opus-4-8")
    assert await _webhook_username(bot) == "Journalist [claude-opus-4-8]"


@pytest.mark.asyncio
async def test_webhook_username_tags_global_model(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, global_model="haiku")
    assert await _webhook_username(bot) == "Journalist [haiku]"


@pytest.mark.asyncio
async def test_webhook_username_plain_when_no_model_anywhere(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path)
    assert await _webhook_username(bot) == "Journalist"


def _with_context(bot: DiscordConnector, pct: float | None) -> DiscordConnector:
    process = MagicMock()
    process.context_pct = pct
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    return bot


@pytest.mark.asyncio
async def test_webhook_send_in_a_thread_uses_the_parent_webhook(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, agent_model="opus")
    process = MagicMock()
    process.context_pct = 20.4
    place(bot.core.runtime, bot.core.runtime.new_conversation("main", "schedule"), process)
    thread = _thread(300, parent_id=100)
    webhook = MagicMock()
    webhook.send = AsyncMock()
    with patch.object(bot, "_get_or_create_webhook", new=AsyncMock(return_value=webhook)) as get:
        await bot._webhook_send(thread, "main", "hi")
        get.assert_awaited_once_with(thread.parent)
        assert webhook.send.call_args.kwargs["thread"] is thread
        # The process runs another conversation, not this thread: no stale %.
        assert webhook.send.call_args.kwargs["username"] == "Journalist [opus]"

        place(bot.core.runtime, thread_conv(bot, 300), process)
        await bot._webhook_send(thread, "main", "hi")
        assert webhook.send.call_args.kwargs["username"] == "Journalist [opus · 20%]"


@pytest.mark.asyncio
async def test_webhook_username_tags_context_pct(tmp_path: Path) -> None:
    bot = _with_context(_webhook_bot(tmp_path, agent_model="opus"), 20.4)
    assert await _webhook_username(bot) == "Journalist [opus · 20%]"


@pytest.mark.asyncio
async def test_webhook_username_context_pct_without_model(tmp_path: Path) -> None:
    bot = _with_context(_webhook_bot(tmp_path), 73.6)
    assert await _webhook_username(bot) == "Journalist [74%]"


@pytest.mark.asyncio
async def test_webhook_username_omits_context_before_first_turn(tmp_path: Path) -> None:
    """No reading yet must show as absent, not as a misleading 0%."""
    bot = _with_context(_webhook_bot(tmp_path, agent_model="opus"), None)
    assert await _webhook_username(bot) == "Journalist [opus]"


@pytest.mark.asyncio
async def test_webhook_username_no_live_process(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, agent_model="opus")
    assert await _webhook_username(bot) == "Journalist [opus]"


# Regression: with discord.py's default wait=False the API 204s on accepting the
# webhook execution rather than on creating the message, so consecutive chunks of
# one reply race and can be persisted out of order. On 2026-07-29 a 2-chunk reply
# reached Discord tail-first, reading as an unrelated message.
@pytest.mark.asyncio
async def test_webhook_send_waits_for_message_creation(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path)
    webhook = MagicMock()
    webhook.send = AsyncMock()
    with patch.object(bot, "_get_or_create_webhook", new=AsyncMock(return_value=webhook)):
        await bot._webhook_send(MagicMock(), "main", "hi")
    assert webhook.send.call_args.kwargs["wait"] is True
    assert "silent" not in webhook.send.call_args.kwargs


@pytest.mark.asyncio
async def test_silent_webhook_send_suppresses_the_notification(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path)
    webhook = MagicMock()
    webhook.send = AsyncMock()
    with patch.object(bot, "_get_or_create_webhook", new=AsyncMock(return_value=webhook)):
        await bot._send_response(MagicMock(), "main", "hi", silent=True)
    assert webhook.send.call_args.kwargs["silent"] is True


@pytest.mark.asyncio
async def test_webhook_username_truncated_to_discord_limit(tmp_path: Path) -> None:
    bot = _webhook_bot(tmp_path, agent_model="m" * 100)
    username = await _webhook_username(bot)
    assert len(username) == 80
    assert username.startswith("Journalist [m")


def _request(text: str) -> Request:
    """A request nobody typed in Discord, shown under a header (as voice requests are)."""
    return Request(shown=f"**Request:**\n{text}", prompt=f"[request] {text}", label="request",
                   kind="voice", said=text, title_source=text)


def _two_agent_bot(tmp_path: Path) -> DiscordConnector:
    return make_discord(AssistantConfig(), tmp_path, {"main": "1", "journalist": "2"})


@pytest.mark.asyncio
async def test_run_request_opens_a_thread_in_the_agents_channel(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    channel = _text_channel()
    channel.id = 2
    thread = _thread(700, parent_id=2)
    bot._open_thread = AsyncMock(return_value=thread)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("the reply"))
    bot._deliver_result = AsyncMock()
    opened: list[str] = []

    with patch.object(bot._client, "get_channel", return_value=channel):
        result = await bot.run_request("journalist", _request("hi"), on_conversation=opened.append)

    assert result == "the reply" and opened == [thread_conv(bot, 700, "journalist")]
    shown = channel.send.await_args.args[0]
    assert shown == "**Request:**\nhi"
    assert bot._open_thread.await_args.args[1] == "hi"
    assert bot.core.runtime.run_turn.await_args.args[1] == "[request] hi"
    assert bot.core.runtime.run_turn.await_args.kwargs["conv"] == thread_conv(bot, 700, "journalist")
    assert bot.core.runtime.run_turn.await_args.kwargs["steerable"] is False
    bot._deliver_result.assert_awaited_once_with(thread, "journalist", "the reply")


@pytest.mark.asyncio
async def test_run_request_continues_an_agents_thread(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    channel = _text_channel()
    channel.id = 2
    thread = _thread(700, parent_id=2)
    bot._find_thread = AsyncMock(return_value=thread)
    bot._open_thread = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("more"))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=channel):
        result = await bot.run_request(
            "journalist", _request("and?"), conversation_id=thread_conv(bot, 700, "journalist"),
        )
    assert result == "more"
    bot._find_thread.assert_awaited_once_with(700)
    bot._open_thread.assert_not_awaited()
    channel.send.assert_not_awaited()
    assert thread.send.await_args.args[0].endswith("and?")
    assert bot.core.runtime.run_turn.await_args.kwargs["conv"] == thread_conv(bot, 700, "journalist")


@pytest.mark.asyncio
async def test_run_request_rejects_another_agents_thread(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    channel = _text_channel()
    channel.id = 2
    bot._find_thread = AsyncMock(return_value=_thread(800, parent_id=1))  # main's thread
    bot.core.runtime.run_turn = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=channel):
        with pytest.raises(ValueError, match="not one of journalist's threads"):
            await bot.run_request("journalist", _request("x"), conversation_id=thread_conv(bot, 800))
    bot.core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_alert_is_posted_in_the_agents_channel(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    channel = _text_channel()
    with patch.object(bot._client, "get_channel", return_value=channel) as get_channel:
        await bot.alert("journalist", "Claub test: backup is failing: disk full")
    channel.send.assert_awaited_once_with("Claub test: backup is failing: disk full")
    assert get_channel.call_args.args[0] == int(bot.core.runtime.channel_of("journalist", "discord"))


@pytest.mark.asyncio
async def test_run_request_needs_the_agents_channel(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    bot.core.runtime.run_turn = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=None):
        with pytest.raises(RuntimeError, match="The Discord channel for main is unavailable."):
            await bot.run_request("main", _request("hi"))
    bot.core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_request_failure_is_posted_in_its_thread(tmp_path: Path) -> None:
    bot = _two_agent_bot(tmp_path)
    channel = _text_channel()
    channel.id = 2
    thread = _thread(700, parent_id=2)
    bot._open_thread = AsyncMock(return_value=thread)
    bot.core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("stalled"))
    opened: list[str] = []
    with patch.object(bot._client, "get_channel", return_value=channel):
        assert await bot.run_request("journalist", _request("x"), on_conversation=opened.append) is None
    assert opened == [thread_conv(bot, 700, "journalist")]
    assert "stalled" in thread.send.await_args.args[0]


@pytest.mark.asyncio
async def test_find_thread_fetches_threads_missing_from_the_cache(bot: DiscordConnector) -> None:
    thread = _thread(900)
    with patch.object(bot._client, "get_channel", return_value=None), \
            patch.object(bot._client, "fetch_channel", new=AsyncMock(return_value=thread)):
        assert await bot._find_thread(900) is thread
    with patch.object(bot._client, "get_channel", return_value=None), \
            patch.object(bot._client, "fetch_channel", new=AsyncMock(
                side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))):
        assert await bot._find_thread(901) is None


def _call_in(bot: DiscordConnector, thread: MagicMock) -> str:
    """Make *thread* the ended voice call's thread; returns its conversation, for the handoff."""
    bot._find_thread = AsyncMock(return_value=thread)
    conv = thread_conv(bot, thread.id)
    if bot.core.voice._voice_session is not None:
        bot.core.voice._voice_session.conversation_id = conv
    return conv


@pytest.mark.asyncio
async def test_voice_handoff_posts_in_the_calls_thread(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    conv = _call_in(bot, thread)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Here's what I took away."))
    bot._deliver_result = AsyncMock()
    result = await bot.core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=conv)

    assert result == "Here's what I took away."
    prompt = bot.core.runtime.run_turn.await_args.args[1]
    assert bot.core.runtime.run_turn.await_args.kwargs["conv"] == thread_conv(bot, 300)
    assert "Decision" in prompt
    assert "Your reply will be posted there" in prompt
    assert "[NO_POST]" not in prompt
    bot._deliver_result.assert_awaited_once_with(thread, "main", result)


@pytest.mark.asyncio
async def test_voice_handoff_without_a_call_thread_opens_one(bot: DiscordConnector) -> None:
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Noted."))
    bot.post_new_conversation = AsyncMock()
    await bot.core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision")
    conv = bot.core.runtime.run_turn.await_args.kwargs["conv"]
    assert store(bot).conversations.get(conv).origin == "voice"
    agent, posted_conv, text = bot.post_new_conversation.await_args.args
    assert (agent, posted_conv, text) == ("main", conv, "Noted.")
    assert bot.post_new_conversation.await_args.kwargs["kind"] == "voice"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["[NO_POST]", "[SILENCE]", "", "  "])
async def test_voice_handoff_always_posts_even_without_a_reply(bot: DiscordConnector, reply: str) -> None:
    thread = _thread()
    conv = _call_in(bot, thread)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult(reply))
    bot._deliver_result = AsyncMock()
    await bot.core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=conv)
    bot._deliver_result.assert_awaited_once_with(thread, "main", VOICE_DEBRIEF_EMPTY)


@pytest.mark.asyncio
async def test_voice_handoff_posts_a_notice_when_the_agent_fails(bot: DiscordConnector) -> None:
    thread = _thread()
    conv = _call_in(bot, thread)
    bot.core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("agent crashed"))
    bot._deliver_result = AsyncMock()
    with pytest.raises(RuntimeError):
        await bot.core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=conv)
    bot._deliver_result.assert_awaited_once_with(thread, "main", VOICE_DEBRIEF_FAILED)
    saved = list((bot.core.runtime.layout.agent_dir("main") / "voice-debriefs").glob("*.md"))
    assert len(saved) == 1, "the debrief is kept even when delivery fails"
    assert "Decision" in saved[0].read_text()


@pytest.mark.asyncio
async def test_voice_handoff_saves_the_debrief_and_reply_to_the_workspace(bot: DiscordConnector) -> None:
    conv = _call_in(bot, _thread())
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Got it: practice two pointers."))
    bot._deliver_result = AsyncMock()
    await bot.core.voice.deliver_voice_handoff("main", "[Voice session handoff]\nDecision", conversation_id=conv)

    saved = list((bot.core.runtime.layout.agent_dir("main") / "voice-debriefs").glob("*.md"))
    assert len(saved) == 1
    text = saved[0].read_text()
    assert "Decision" in text
    assert "Got it: practice two pointers." in text
    prompt = bot.core.runtime.run_turn.await_args.args[1]
    assert f"voice-debriefs/{saved[0].name}" in prompt


@pytest.mark.asyncio
async def test_voice_call_continues_the_thread_that_joined(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    bot.core.runtime._touch("main", thread_conv(bot, 300))
    with patch.object(bot._client, "get_channel", return_value=thread):
        assert await bot._voice_call_thread("main", "let's talk") is thread


@pytest.mark.asyncio
async def test_voice_call_from_a_background_turn_opens_a_thread(bot: DiscordConnector) -> None:
    channel = _text_channel()
    starter = MagicMock(id=55)
    new_thread = _thread(301)
    bot.core.runtime._touch("main", bot.core.runtime.new_conversation("main", "schedule"))
    bot._send_response = AsyncMock(return_value=starter)
    bot._open_thread = AsyncMock(return_value=new_thread)
    with patch.object(bot._client, "get_channel", return_value=channel):
        assert await bot._voice_call_thread("main", "let's talk") is new_thread
    assert "Voice call" in bot._send_response.await_args.args[2]
    channel.get_partial_message.assert_called_once_with(55)
    assert bot._open_thread.await_args.args[1] == "let's talk"


@contextmanager
def _voice_join(bot: DiscordConnector, start) -> Iterator[MagicMock]:
    """A voice channel with one user in it, where ``start`` runs as VoiceSession.start.

    Yields the call's thread.
    """
    from dataclasses import replace
    from types import SimpleNamespace

    channel = MagicMock(spec=discord.VoiceChannel)
    channel.members = [SimpleNamespace(id=7, bot=False)]
    thread = _thread(300)
    bot._voice_call_thread = AsyncMock(return_value=thread)

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            self.agent_name = kwargs["agent_name"]
            self.endpoint = kwargs["endpoint"]
            self.conversation_id = kwargs["conversation_id"]

        async def start(self, initial_prompt: str) -> None:
            await start(self)

    with (
        patch.object(bot.core, "config", replace(bot.core.config, voice_channel_id="900")),
        patch.object(bot._client, "get_channel", return_value=channel),
        patch("claude_assistant.process_builder.build_agent_process", return_value=MagicMock()),
        patch("claude_assistant.voice_calls.VoiceSession", FakeSession),
    ):
        yield thread


@pytest.mark.asyncio
async def test_voice_copy_reaches_its_call_thread_before_the_bot_joins(bot: DiscordConnector) -> None:
    seen = {}

    async def start(session) -> None:
        # The opening turn runs here, before the bot joins the channel.
        seen["session"], seen["thread"] = bot.core.voice.voice_session, bot.core.voice.voice_session.conversation_id

    with _voice_join(bot, start) as thread:
        result = await bot.core.voice.join_voice("main", "Say hi")
        assert bot.core.voice.voice_session.endpoint.channel is bot._client.get_channel.return_value
    assert result.startswith("Joined voice channel as main")
    assert seen["session"] is not None and seen["session"] is bot.core.voice.voice_session
    assert bot.core.voice.voice_session.endpoint.allowed_user_ids == {7}
    assert seen["thread"] == thread_conv(bot, thread.id)


@pytest.mark.asyncio
async def test_failed_voice_join_clears_the_call(bot: DiscordConnector) -> None:
    async def start(session) -> None:
        raise TimeoutError

    with _voice_join(bot, start):
        result = await bot.core.voice.join_voice("main", "Say hi")
    assert result == "Could not join voice channel: TimeoutError"
    assert bot.core.voice.voice_session is None


@pytest.mark.asyncio
async def test_finished_voice_session_is_logged_for_deploy_checks(bot: DiscordConnector, caplog) -> None:
    from types import SimpleNamespace

    session = SimpleNamespace(agent_name="main", hang_up=AsyncMock(), hand_off=AsyncMock())
    bot.core.voice._voice_session = session
    with caplog.at_level(logging.INFO, logger="claude_assistant.voice_calls"):
        await bot.core.voice.finish_voice(session)
    assert bot.core.voice.voice_session is None
    assert "Voice session ended for main" in caplog.text


def _text_channel(channel_id: int = 100) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.send = AsyncMock()
    channel.typing = MagicMock(return_value=AsyncMock())
    return channel


@pytest.mark.asyncio
async def test_voice_request_runs_in_the_text_session_and_posts_the_reply(bot: DiscordConnector) -> None:
    from types import SimpleNamespace

    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    channel = _text_channel()
    thread = _thread(300, parent_id=100)
    bot._open_thread = AsyncMock(return_value=thread)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Here is your doc. [FILE:/w/notes.md]"))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=channel) as get_channel:
        result = await bot.core.voice.voice_request("main", "  Write up the interview notes  ")
        await asyncio.gather(*bot.core.voice._voice_requests)

    get_channel.assert_called_with(100)
    assert "text channel" in result
    shown = channel.send.await_args_list[0].args[0]
    assert shown.endswith("Write up the interview notes")
    assert "voice call" in shown
    # The shown request starts the thread, titled from the request itself.
    assert bot._open_thread.await_args.args[1] == "Write up the interview notes"
    agent, prompt = bot.core.runtime.run_turn.await_args.args
    assert agent == "main"
    assert "voice-channel self" in prompt and "Write up the interview notes" in prompt
    bot._deliver_result.assert_awaited_once_with(
        thread, "main", "Here is your doc. [FILE:/w/notes.md]",
    )
    assert bot.core.runtime.run_turn.await_args.kwargs["steerable"] is True
    assert bot.core.runtime.run_turn.await_args.kwargs["conv"] == thread_conv(bot, 300)


@pytest.mark.asyncio
async def test_voice_request_during_a_turn_steers_into_it(bot: DiscordConnector) -> None:
    """A second request while the first (or a chat turn) runs joins that turn."""
    from types import SimpleNamespace

    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    thread = _thread(300, parent_id=100)
    _call_in(bot, thread)
    shown = MagicMock()
    shown.add_reaction = AsyncMock()
    thread.send = AsyncMock(return_value=shown)
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    bot.core.runtime.run_turn = AsyncMock()
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=_text_channel()):
        await bot.core.voice.voice_request("main", "Also add the action items")
        await asyncio.gather(*bot.core.voice._voice_requests)

    steered = process.steer.await_args.args[0]
    assert "voice-channel self" in steered and "Also add the action items" in steered
    assert "Also add the action items" in thread.send.await_args_list[0].args[0]
    shown.add_reaction.assert_awaited_once()
    bot.core.runtime.run_turn.assert_not_awaited()
    bot._deliver_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_request_does_not_steer_into_another_threads_turn(bot: DiscordConnector) -> None:
    from types import SimpleNamespace

    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    thread = _thread(300, parent_id=100)
    _call_in(bot, thread)
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 999), process, running="chat" if process.busy is True else None)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=_text_channel()):
        await bot.core.voice.voice_request("main", "Write it up")
        await asyncio.gather(*bot.core.voice._voice_requests)

    process.steer.assert_not_awaited()
    bot._deliver_result.assert_awaited_once_with(thread, "main", "done")


@pytest.mark.asyncio
async def test_voice_request_queues_when_turn_refuses_steer(bot: DiscordConnector) -> None:
    from types import SimpleNamespace

    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    thread = _thread(300, parent_id=100)
    _call_in(bot, thread)
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=False)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("done"))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=_text_channel()):
        await bot.core.voice.voice_request("main", "Write it up")
        await asyncio.gather(*bot.core.voice._voice_requests)

    process.steer.assert_awaited_once()
    bot.core.runtime.run_turn.assert_awaited_once()
    bot._deliver_result.assert_awaited_once_with(thread, "main", "done")


@pytest.mark.asyncio
async def test_voice_request_needs_that_agents_voice_session(bot: DiscordConnector) -> None:
    from types import SimpleNamespace

    bot.core.runtime.run_turn = AsyncMock()
    assert "No voice session" in await bot.core.voice.voice_request("main", "Write it up")
    bot.core.voice._voice_session = SimpleNamespace(agent_name="journalist", conversation_id=None)
    assert "No voice session" in await bot.core.voice.voice_request("main", "Write it up")
    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    assert "characters" in await bot.core.voice.voice_request("main", "   ")
    assert not bot.core.voice._voice_requests
    bot.core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_request_failure_is_reported_in_the_text_channel(bot: DiscordConnector) -> None:
    from types import SimpleNamespace

    bot.core.voice._voice_session = SimpleNamespace(agent_name="main", conversation_id=None)
    thread = _thread()
    _call_in(bot, thread)
    bot.core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("stalled"))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=_text_channel()):
        await bot.core.voice.voice_request("main", "Write it up")
        await asyncio.gather(*bot.core.voice._voice_requests)

    assert "stalled" in thread.send.await_args_list[-1].args[0]
    bot._deliver_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_request_long_text_continues_inside_the_thread(bot: DiscordConnector) -> None:
    channel = _text_channel()
    thread = _thread()
    bot._open_thread = AsyncMock(return_value=thread)
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("ok"))
    bot._deliver_result = AsyncMock()
    long = "word " * 900  # over one Discord message
    with patch.object(bot._client, "get_channel", return_value=channel):
        await bot.run_request("main", _request(long.strip()))
    channel.send.assert_awaited_once()
    thread.send.assert_awaited()


@pytest.mark.asyncio
async def test_voice_channel_chat_routes_text_and_files_only_to_voice_copy(bot: DiscordConnector) -> None:
    from types import SimpleNamespace
    from claude_assistant.discord.voice import DiscordVoiceEndpoint

    session = SimpleNamespace(
        agent_name="main", queue_chat_message=MagicMock(return_value=True),
        endpoint=DiscordVoiceEndpoint(SimpleNamespace(id=999), {7}),
    )
    bot.core.voice._voice_session = session
    bot._handle_agent_message = AsyncMock()
    message = MagicMock()
    message.id = 555
    message.channel.id = 999
    message.author.id = 7
    message.content = "What is on my screen?"
    message.attachments = [object()]
    base = bot.core.runtime.layout.attachments_dir
    footer = f"\n- {base}/main/555/screen.png (image/png)"
    with patch("claude_assistant.discord.connector.download_attachments", new=AsyncMock(
        return_value=footer,
    )) as download:
        await bot._handle_message(message)
    download.assert_awaited_once_with(message, "main", base, voice=True)
    session.queue_chat_message.assert_called_once_with(
        message.content + footer, base / "main" / "555",
        [base / "main" / "555" / "screen.png"],
    )
    bot._handle_agent_message.assert_not_awaited()

    message.attachments = []
    message.content = "One more question"
    await bot._handle_message(message)
    session.queue_chat_message.assert_called_with("One more question", None, [])

    message.author.id = 8
    await bot._handle_message(message)
    assert session.queue_chat_message.call_count == 2
    bot._handle_agent_message.assert_not_awaited()


def _wire_schedule_state(bot: DiscordConnector, tmp_path: Path) -> None:
    from claude_assistant.scheduler import Scheduler
    bot.core._scheduler = Scheduler(bot.core.schedule_store, AsyncMock(), history=bot.core.firing_history)


@pytest.mark.asyncio
async def test_handle_scheduled_runs_in_a_fresh_conversation_posted_as_a_thread(
    bot: DiscordConnector, tmp_path: Path
) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.post_new_conversation = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Markets are up."))
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=discord.TextChannel)
    await bot.core.scheduled_turns.handle_scheduled("main", "[scheduled] check markets")
    conv = bot.core.runtime.run_turn.await_args.kwargs["conv"]
    assert store(bot).conversations.get(conv).origin == "schedule"
    agent, posted_conv, result = bot.post_new_conversation.await_args.args
    assert (agent, posted_conv, result) == ("main", conv, "Markets are up.")
    title_source = bot.post_new_conversation.await_args.kwargs["title_source"]
    assert "check markets" in title_source and "Markets are up." in title_source
    assert bot.post_new_conversation.await_args.kwargs["kind"] == "schedule"


@pytest.mark.asyncio
async def test_handle_scheduled_no_post_opens_no_thread(bot: DiscordConnector, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.post_new_conversation = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("[NO_POST]"))
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=discord.TextChannel)
    await bot.core.scheduled_turns.handle_scheduled("main", "[scheduled] check")
    bot.post_new_conversation.assert_not_awaited()
    conv = bot.core.runtime.run_turn.await_args.kwargs["conv"]
    assert store(bot).conversations.links(conv) == {}  # kept, without a thread


@pytest.mark.asyncio
async def test_post_in_new_thread_links_the_conversation_to_the_thread(real_sessions_bot: DiscordConnector) -> None:
    """The conversation keeps its id and session; the thread is a link to it (nothing is re-keyed)."""
    bot = real_sessions_bot
    conversation = bot.core.runtime.new_conversation("main", "schedule")
    store(bot).sessions.set(conversation, "sess-1")
    bot.core.runtime._touch("main", conversation)
    channel = _text_channel()
    starter = MagicMock(id=77)
    thread = _thread(600, parent_id=100)
    channel.get_partial_message.return_value.create_thread = AsyncMock(return_value=thread)
    bot._send_response = AsyncMock(return_value=starter)
    bot._deliver_result = AsyncMock()
    with patch("claude_assistant.discord.connector.generate_title", new=AsyncMock(return_value="Market Check")), \
            patch.object(bot._client, "get_channel", return_value=channel):
        assert await bot.post_new_conversation(
            "main", conversation, "Up 2%.", kind="schedule", title_source="src",
        ) == conversation

    assert bot._send_response.await_args.args[2] == "\N{ALARM CLOCK} **Market Check**"
    channel.get_partial_message.assert_called_once_with(77)
    assert channel.get_partial_message.return_value.create_thread.await_args.kwargs["name"] == "Market Check"
    assert thread_conv(bot, 600) == conversation
    assert store(bot).sessions.current_id(conversation) == "sess-1"
    assert store(bot).conversations.get(conversation).title == "Market Check"
    assert bot.core.runtime.last_active("main", "discord") == conversation, "a reply in the thread needs no switch"
    bot._deliver_result.assert_awaited_once_with(thread, "main", "Up 2%.")


@pytest.mark.asyncio
async def test_post_in_new_thread_falls_back_to_the_channel(real_sessions_bot: DiscordConnector) -> None:
    bot = real_sessions_bot
    conversation = bot.core.runtime.new_conversation("main", "heartbeat")
    channel = _text_channel()
    channel.get_partial_message.return_value.create_thread = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403), "Missing Permissions"),
    )
    bot._send_response = AsyncMock(return_value=MagicMock(id=78))
    bot._deliver_result = AsyncMock()
    with patch.object(bot._client, "get_channel", return_value=channel):
        assert await bot.post_new_conversation(
            "main", conversation, "Hi.", kind="heartbeat", title_source="src",
        ) is None
    bot._deliver_result.assert_awaited_once_with(channel, "main", "Hi.")
    assert store(bot).conversations.links(conversation) == {}


@pytest.mark.asyncio
async def test_heartbeat_escalation_prefixes_and_delivers(bot: DiscordConnector, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.post_new_conversation = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("on it"))
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=discord.TextChannel)
    await bot.core.scheduled_turns.handle_heartbeat_escalation("main", "chain is dead")
    sent = bot.core.runtime.run_turn.await_args.args[1]
    assert sent.startswith("[heartbeat — current time:")
    assert "chain is dead" in sent
    assert store(bot).conversations.get(bot.core.runtime.run_turn.await_args.kwargs["conv"]).origin == "heartbeat"
    bot.post_new_conversation.assert_awaited_once()
    assert bot.post_new_conversation.await_args.kwargs["kind"] == "heartbeat"


@pytest.mark.asyncio
async def test_heartbeat_escalation_respects_no_post(bot: DiscordConnector, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.post_new_conversation = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("[NO_POST] nothing to say"))
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=discord.TextChannel)
    await bot.core.scheduled_turns.handle_heartbeat_escalation("main", "reason")
    bot.post_new_conversation.assert_not_awaited()


def _chat_msg(channel_id: int = 100) -> MagicMock:
    msg = MagicMock()
    msg.channel.id = channel_id
    msg.channel.send = AsyncMock()
    typing_cm = AsyncMock()
    typing_cm.__aenter__ = AsyncMock(return_value=None)
    typing_cm.__aexit__ = AsyncMock(return_value=None)
    msg.channel.typing = MagicMock(return_value=typing_cm)
    msg.attachments = []
    msg.add_reaction = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_chat_message_during_chat_turn_steers_into_it(bot: DiscordConnector) -> None:
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    msg = _chat_msg()
    thread = _thread(300)
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock()) as send:
        await bot._handle_agent_message(
            msg, "main", "actually, use the other file", channel=thread, conv=thread_conv(bot, 300),
        )
    process.steer.assert_awaited_once_with("actually, use the other file")
    send.assert_not_called()
    msg.add_reaction.assert_awaited_once()
    thread.send.assert_not_called()


@pytest.mark.asyncio
async def test_a_steer_splits_the_running_turns_tool_progress(bot: DiscordConnector) -> None:
    """The steering message's own (unused) progress must not replace the running turn's."""
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    running, other = MagicMock(), MagicMock()
    bot._tool_progress[thread_conv(bot, 300)] = running
    bot._tool_progress[thread_conv(bot, 301)] = other  # another thread's turn
    await bot._handle_agent_message(
        _chat_msg(), "main", "actually, use the other file", channel=_thread(300), conv=thread_conv(bot, 300),
    )
    running.split.assert_called_once()
    other.split.assert_not_called()
    assert bot._tool_progress[thread_conv(bot, 300)] is running


def _hung_typing_thread(thread_id: int = 300) -> MagicMock:
    """A thread whose typing call never returns, like a hung /typing request."""
    thread = _thread(thread_id)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(side_effect=asyncio.Event().wait)
    cm.__aexit__ = AsyncMock(return_value=None)
    thread.typing = MagicMock(return_value=cm)
    return thread


@pytest.mark.asyncio
async def test_a_chat_steer_does_not_wait_for_the_typing_call(bot: DiscordConnector) -> None:
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    msg = _chat_msg()
    thread = _hung_typing_thread()
    with patch("claude_assistant.discord.connector._TYPING_TIMEOUT", 60):
        await asyncio.wait_for(
            bot._handle_agent_message(msg, "main", "also this", channel=thread, conv=thread_conv(bot, 300)),
            timeout=1,
        )
    process.steer.assert_awaited_once_with("also this")
    msg.add_reaction.assert_awaited_once()
    thread.typing.return_value.__aexit__.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_request_steer_does_not_wait_for_the_typing_call(bot: DiscordConnector) -> None:
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    shown = MagicMock()
    shown.add_reaction = AsyncMock()
    with patch("claude_assistant.discord.connector._TYPING_TIMEOUT", 60):
        result = await asyncio.wait_for(
            bot._run_request_turn(
                _hung_typing_thread(), thread_conv(bot, 300), "main", shown, prompt="also this",
                label="request from the voice call",
                steerable=True, kind="voice", said="also this",
            ),
            timeout=1,
        )
    assert result is None
    process.steer.assert_awaited_once_with("also this")
    shown.add_reaction.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_clear_during_the_attachment_download_drops_the_message(bot: DiscordConnector) -> None:
    async def download_then_clear(message, agent_name, base_dir):
        store(bot).conversations.bump_generation(thread_conv(bot, 300))
        return "\n\n[attachments: /tmp/a.png]"

    thread = _thread(300)
    with patch("claude_assistant.discord.connector.download_attachments", side_effect=download_then_clear), \
            patch.object(bot, "_deliver_result", new=AsyncMock()) as deliver, \
            patch("claude_assistant.process_builder.build_agent_process") as build:
        await bot._handle_agent_message(_chat_msg(), "main", "look at this", channel=thread, conv=thread_conv(bot, 300))
    deliver.assert_not_awaited()
    thread.send.assert_not_called()
    build.assert_not_called()


@pytest.mark.asyncio
async def test_chat_message_in_another_thread_waits_instead_of_steering(bot: DiscordConnector) -> None:
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=True)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    thread = _thread(301)
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock(return_value=TurnResult("ok"))) as send, \
            patch.object(bot, "_deliver_result", new=AsyncMock()) as deliver:
        await bot._handle_agent_message(_chat_msg(), "main", "new topic", channel=thread, conv=thread_conv(bot, 301))
    process.steer.assert_not_awaited()
    assert send.await_args.kwargs["conv"] == thread_conv(bot, 301)
    deliver.assert_awaited_once_with(thread, "main", "ok")


@pytest.mark.asyncio
async def test_chat_message_queues_when_turn_refuses_steer(bot: DiscordConnector) -> None:
    """A scheduled or agent-message turn is not steerable; chat waits for it."""
    process = _live_process(busy=True)
    process.steer = AsyncMock(return_value=False)
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat")
    msg = _chat_msg()
    with patch.object(bot.core.runtime, "run_turn", new=AsyncMock(return_value=TurnResult("ok"))) as send, \
            patch.object(bot, "_deliver_result", new=AsyncMock()) as deliver:
        await bot._handle_agent_message(msg, "main", "hello", channel=_thread(300), conv=thread_conv(bot, 300))
    assert send.await_args.kwargs["steerable"] is True
    deliver.assert_awaited_once()
    msg.add_reaction.assert_not_called()


@pytest.mark.asyncio
async def test_clear_drops_chat_turns_from_before_it(bot: DiscordConnector) -> None:
    """A chat turn killed or queued behind /clear is dropped, not retried in the new session."""
    process = _live_process()
    process.session_id = None
    place(bot.core.runtime, thread_conv(bot, 300), process, running="chat" if process.busy is True else None)
    started, killed = asyncio.Event(), asyncio.Event()

    async def send_message(content: str, **kwargs: Any) -> str:
        started.set()
        await killed.wait()
        raise RuntimeError("Claude process ended unexpectedly")

    process.send_message = send_message
    msg = _chat_msg()
    thread = _thread(300)
    in_thread = {"channel": thread, "conv": thread_conv(bot, 300)}
    with patch.object(bot.core.runtime, "_process_for", new=AsyncMock(return_value=process)), \
            patch.object(bot.core.runtime, "_restart", new=AsyncMock()) as restart, \
            patch.object(bot, "_deliver_result", new=AsyncMock()) as deliver:
        running = asyncio.create_task(bot._handle_agent_message(msg, "main", "long job", **in_thread))
        queued = asyncio.create_task(bot._handle_agent_message(msg, "main", "queued", **in_thread))
        await started.wait()
        reply = AsyncMock()
        await bot._handle_reset(thread, reply)
        killed.set()
        await asyncio.wait_for(asyncio.gather(running, queued), 1)
        # A message sent after /clear goes to the new session as usual.
        process.send_message = AsyncMock(return_value=TurnResult("fresh"))
        await bot._handle_agent_message(msg, "main", "after", **in_thread)
    restart.assert_not_called()
    deliver.assert_awaited_once()
    assert deliver.await_args.args[2] == "fresh"
    thread.send.assert_not_called()


def _progress_bot(tmp_path: Path) -> DiscordConnector:
    return make_discord(AssistantConfig(), tmp_path, {"main": "100"})


@pytest.mark.asyncio
async def test_chat_turn_shows_tool_calls_before_the_reply(tmp_path: Path) -> None:
    bot = _progress_bot(tmp_path)
    events: list[str] = []
    activity = MagicMock()
    activity.edit = AsyncMock(side_effect=lambda content: events.append(f"edit:{content}"))

    async def send_response(channel, agent_name, content, files=None, silent=False):
        # Silent, so the reply is the turn's only notification.
        assert silent
        events.append(f"send:{content}")
        return activity

    async def send_with_restart(agent_name, content, **kwargs):
        workspace = bot.core.runtime.layout.agent_dir("main").absolute()
        kwargs["on_event"](ToolUse("Read", {"file_path": f"{workspace}/notes.md"}))
        await asyncio.sleep(0)
        kwargs["on_event"](ToolUse("mcp__hass__get_state", {"entity_id": "light.desk"}))
        return TurnResult("done")

    async def deliver(channel, agent_name, result):
        events.append(f"reply:{result}")

    with patch.object(bot, "_send_response", side_effect=send_response), \
            patch.object(bot.core.runtime, "run_turn", side_effect=send_with_restart), \
            patch.object(bot, "_deliver_result", side_effect=deliver):
        await bot._handle_agent_message(_chat_msg(), "main", "check the lights", conv=thread_conv(bot, 300))

    read = "-# \N{OPEN BOOK} Read `notes.md`"
    hass = "-# \N{WRENCH} hass.get_state `light.desk`"
    # The calls collapse to a summary line before the reply posts.
    summary = "-# \N{OPEN BOOK} Read \N{MIDDLE DOT} \N{WRENCH} hass.get_state"
    assert events == [f"send:{read}", f"edit:{read}\n{hass}", f"edit:{summary}", "reply:done"]
    assert bot._tool_progress == {}


@pytest.mark.asyncio
async def test_chat_turn_interleaves_narration_and_tool_calls(tmp_path: Path) -> None:
    bot = _progress_bot(tmp_path)
    events: list[str] = []

    async def send_response(channel, agent_name, content, files=None, silent=False):
        assert silent
        events.append(f"send:{content}")
        message = MagicMock()
        message.edit = AsyncMock(side_effect=lambda content: events.append(f"edit:{content}"))
        return message

    async def send_with_restart(agent_name, content, **kwargs):
        kwargs["on_event"](Narration("Checking the lights."))
        kwargs["on_event"](ToolUse("mcp__hass__get_state", {"entity_id": "light.desk"}))
        await asyncio.sleep(0)
        kwargs["on_event"](Narration("It's on; turning it off."))
        kwargs["on_event"](ToolUse("mcp__hass__turn_off", {"entity_id": "light.desk"}))
        return TurnResult("Done.")

    async def deliver(channel, agent_name, result):
        events.append(f"reply:{result}")

    with patch.object(bot, "_send_response", side_effect=send_response), \
            patch.object(bot.core.runtime, "run_turn", side_effect=send_with_restart), \
            patch.object(bot, "_deliver_result", side_effect=deliver):
        await bot._handle_agent_message(_chat_msg(), "main", "turn off the desk light", conv=thread_conv(bot, 300))

    # One silent activity message, edited as the turn runs; only the reply is new.
    first = "Checking the lights.\n-# \N{WRENCH} hass.get_state `light.desk`"
    assert events == [
        f"send:{first}",
        f"edit:{first}\nIt's on; turning it off.\n-# \N{WRENCH} hass.turn_off `light.desk`",
        "reply:Done.",
    ]


# --- Conversation archive ---


@pytest.mark.asyncio
async def test_a_conversation_keeps_its_messages_when_it_gets_its_thread(real_sessions_bot: DiscordConnector) -> None:
    """Nothing moves when a scheduled conversation gets its thread: it only gains a link."""
    bot = real_sessions_bot
    conversation = bot.core.runtime.new_conversation("main", "schedule")
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_fake_build):
        await bot.core.runtime.run_turn("main", "[scheduled] deals", conv=conversation, kind="schedule")
    archive = bot.core.runtime.archives.get("main")
    assert archive.conversation(conversation).message_count == 2
    bot.core.runtime.link("main", conversation, "discord", "777")
    bot._save_title(_thread(777, parent_id=100), "Deal scan")

    c = archive.conversation("777")
    assert c is not None and c.id == conversation and c.title == "Deal scan" and c.message_count == 2
    assert c.thread_id == "777" and archive.conversation(conversation) == c
    assert bot.core.runtime.last_active("main") == conversation
    # A Discord turn's messages are said only: Discord keeps its own record of what it showed.
    assert {m.shown for m in store(bot).messages.said_in(conversation)} == {None}


@pytest.mark.asyncio
async def test_memory_tidy_runs_a_turn_nobody_sees(bot: DiscordConnector) -> None:
    said = Said(store(bot))
    said.record("777", "chat", "user", "remember I moved to Boston")
    said.set_title("777", "Moving")
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Updated memory/profile.md"))

    await bot.core.scheduled_turns.handle_memory_tidy("main")

    prompt = bot.core.runtime.run_turn.await_args.args[1]
    kwargs = bot.core.runtime.run_turn.await_args.kwargs
    assert prompt.startswith("[memory tidy-up") and '"Moving"' in prompt
    assert "in the last week" in prompt
    assert kwargs["kind"] == "memory"
    tidy = store(bot).conversations.get(kwargs["conv"])
    assert tidy.origin == "memory" and tidy.hidden and store(bot).conversations.links(tidy.id) == {}


@pytest.mark.asyncio
async def test_memory_tidy_with_nothing_new_does_nothing(bot: DiscordConnector) -> None:
    bot.core.runtime.run_turn = AsyncMock()
    await bot.core.scheduled_turns.handle_memory_tidy("main")
    bot.core.runtime.run_turn.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_scheduled_failure_reports_in_the_channel(bot: DiscordConnector, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.core.runtime.run_turn = AsyncMock(side_effect=RuntimeError("agent crashed"))
    bot._client = MagicMock()
    channel = MagicMock(spec=discord.TextChannel)
    bot._client.get_channel.return_value = channel
    await bot.core.scheduled_turns.handle_scheduled("main", "[scheduled] prompt")
    channel.send.assert_awaited_once()
    assert bot.core.schedule_store.list("main") == []  # no fallback schedule any more


@pytest.mark.asyncio
async def test_heartbeat_upkeep_wake_titles_its_thread_from_the_reply_only(bot: DiscordConnector, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot.post_new_conversation = AsyncMock()
    bot.core.runtime.run_turn = AsyncMock(return_value=TurnResult("Markets are up."))
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=discord.TextChannel)
    await bot.core.scheduled_turns.handle_heartbeat_escalation("main", "Your schedule chain ended", upkeep=True)
    title_source = bot.post_new_conversation.await_args.kwargs["title_source"]
    assert title_source == "Markets are up."
    await bot.core.scheduled_turns.handle_heartbeat_escalation("main", "Thursday: check the deals")
    title_source = bot.post_new_conversation.await_args.kwargs["title_source"]
    assert "check the deals" in title_source


# --- Idle compaction: the runtime compacts, the thread gets a note ---


@pytest.mark.asyncio
async def test_idle_compaction_notes_the_thread_silently(real_sessions_bot: DiscordConnector) -> None:
    bot = real_sessions_bot
    bot._find_thread = AsyncMock(return_value=_thread(300))
    bot._send_response = AsyncMock()
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_compacting_build):
        await bot.core.runtime.run_turn("main", "hello", conv=thread_conv(bot, 300))
        idle = bot.core.runtime._idle_convs.pop(thread_conv(bot, 300))
        await bot.core._compact_and_note(thread_conv(bot, 300), idle)

    bot._find_thread.assert_awaited_with(300)
    thread, agent, note = bot._send_response.await_args.args
    assert (thread.id, agent) == (300, "main")
    assert note == "-# Compacted while idle · context 50% → 3%"
    assert bot._send_response.await_args.kwargs == {"silent": True}


@pytest.mark.asyncio
async def test_idle_compaction_skips_a_conversation_without_its_thread(bot: DiscordConnector) -> None:
    from claude_assistant.idle_compaction import IdleConversation
    bot._find_thread = AsyncMock(return_value=None)
    bot._send_response = AsyncMock()
    bot.core.runtime.compact_idle = AsyncMock(return_value="note")
    await bot.core._compact_and_note(thread_conv(bot, 300), IdleConversation("main", "s", 50.0, 0.0))
    bot.core.runtime.compact_idle.assert_not_awaited()
    bot._send_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_compaction_without_a_note_posts_nothing(bot: DiscordConnector) -> None:
    from claude_assistant.idle_compaction import IdleConversation
    bot._find_thread = AsyncMock(return_value=_thread(300))
    bot._send_response = AsyncMock()
    bot.core.runtime.compact_idle = AsyncMock(return_value=None)
    await bot.core._compact_and_note(thread_conv(bot, 300), IdleConversation("main", "s", 50.0, 0.0))
    bot._send_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_compaction_loop_starts_one_task_per_due_conversation(bot: DiscordConnector, monkeypatch) -> None:
    from claude_assistant.idle_compaction import IdleConversation
    due = [(thread_conv(bot, 300), IdleConversation("main", "s", 50.0, 0.0))]
    bot.core.runtime.due_idle_compactions = MagicMock(side_effect=[due, []])
    bot.core._compact_and_note = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", _ticks(2))
    await bot.core._compact_idle_conversations()
    await asyncio.gather(*list(bot.core._idle_compactions))
    bot.core._compact_and_note.assert_awaited_once_with(*due[0])


@pytest.mark.asyncio
async def test_a_dead_process_is_reported_in_its_thread(bot: DiscordConnector) -> None:
    thread = _thread(300, parent_id=100)
    bot._send_response = AsyncMock()
    with patch.object(bot, "_find_thread", new=AsyncMock(return_value=thread)):
        await bot.core._on_agent_death("main", thread_conv(bot, 300))
    [call] = bot._send_response.await_args_list
    assert call.args[0] is thread and "stopped unexpectedly in this conversation" in call.args[2]
    assert call.args[2].startswith("Agent `main` stopped")  # plain text: only a passing remark is subtext
    assert call.kwargs == {"silent": True}


@pytest.mark.asyncio
async def test_two_threads_of_one_agent_run_at_once_each_with_its_own_progress(
    real_sessions_bot: DiscordConnector,
) -> None:
    """Review focus 1: two processes, two replies, each tool-progress line in its own thread."""
    bot = real_sessions_bot
    gates = {"a": asyncio.Event(), "b": asyncio.Event()}
    both_running = asyncio.Event()

    class Tooling(_FakeProcess):
        async def send_message(self, content: str, **kwargs: Any) -> str:
            kwargs["on_event"](ToolUse("Read", {"file_path": f"/notes/{content}.md"}))
            if all(p.is_alive for p in _FakeProcess.made) and len(_FakeProcess.made) == 2:
                both_running.set()
            await gates[content].wait()
            return TurnResult(f"reply to {content}")

    def build(**kwargs: Any) -> _FakeProcess:
        process = Tooling()
        _FakeProcess.made.append(process)
        return process

    posted: list[tuple[int, str]] = []

    async def send_response(channel, agent, text, **kwargs):
        posted.append((channel.id, text))
        return MagicMock(edit=AsyncMock())

    bot._send_response = send_response
    bot._deliver_result = AsyncMock()
    threads = {"a": _thread(300, parent_id=100), "b": _thread(301, parent_id=100)}
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=build):
        turns = [
            asyncio.create_task(bot._handle_agent_message(
                _chat_msg(), "main", content, channel=thread, conv=thread_conv(bot, thread.id),
            ))
            for content, thread in threads.items()
        ]
        await asyncio.wait_for(both_running.wait(), 1)
        assert {live.conversation for live in bot.core.runtime.live() if live.busy} == {
            thread_conv(bot, 300), thread_conv(bot, 301),
        }
        gates["b"].set()
        gates["a"].set()
        await asyncio.wait_for(asyncio.gather(*turns), 5)
    assert len(_FakeProcess.made) == 2
    delivered = {(c.args[0].id, c.args[2]) for c in bot._deliver_result.await_args_list}
    assert delivered == {(300, "reply to a"), (301, "reply to b")}
    assert posted and all(f"{content}.md" in text for channel, text in posted
                          for content, thread in threads.items() if thread.id == channel)
    assert {channel for channel, _ in posted} == {300, 301}


def test_main_probes_auth_in_the_loaded_configs_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _auth_accepted,
) -> None:
    from claude_assistant.config import AssistantConfig
    monkeypatch.setattr("claude_assistant.main.asyncio.run", lambda coro: coro.close())
    _main_with_minimal_instance(monkeypatch, tmp_path)
    (config,), _ = _auth_accepted.call_args
    assert isinstance(config, AssistantConfig)


def test_main_refuses_to_start_on_a_damaged_harness_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog,
) -> None:
    monkeypatch.setattr("claude_assistant.main.asyncio.run", lambda coro: coro.close())
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "harness.key").write_text("not a key")
    with pytest.raises(SystemExit) as exited:
        _main_with_minimal_instance(monkeypatch, tmp_path)
    assert exited.value.code == 2
    assert "Not starting" in caplog.text and "harness.key" in caplog.text


@pytest.mark.asyncio
async def test_send_chunked_posts_a_summary_ahead_of_its_report(bot: DiscordConnector) -> None:
    channel = MagicMock()
    with patch.object(bot, "_send_response", new=AsyncMock()) as send:
        await bot._send_chunked(channel, "main", "[SUMMARY]Done.[/SUMMARY]\nThe long report.", _Progress())
    send.assert_awaited_once_with(channel, "main", "Done.\n\nThe long report.", files=[])


# --- allowed_user_ids fails closed: an empty list allows nobody ---


def _author_message(author_id: int) -> MagicMock:
    message = MagicMock()
    message.author.id = author_id
    message.author.bot = False
    return message


@pytest.mark.asyncio
async def test_an_empty_allowed_list_ignores_every_message(tmp_path: Path) -> None:
    bot = make_discord(AssistantConfig(allowed_user_ids=set()), tmp_path, {"main": "100"})
    bot._handle_message = AsyncMock()
    await bot._client.on_message(_author_message(1))
    bot._handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_allowed_user_reaches_the_bot_and_others_do_not(tmp_path: Path) -> None:
    bot = make_discord(AssistantConfig(allowed_user_ids={"1"}), tmp_path, {"main": "100"})
    bot._handle_message = AsyncMock()
    await bot._client.on_message(_author_message(2))
    bot._handle_message.assert_not_awaited()
    await bot._client.on_message(_author_message(1))
    bot._handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_empty_allowed_list_ignores_slash_commands(tmp_path: Path) -> None:
    bot = make_discord(AssistantConfig(allowed_user_ids=set()), tmp_path, {"main": "100"})
    interaction = _interaction(user_id=1)
    handler = AsyncMock()
    await bot._run_slash_command(interaction, handler)
    interaction.response.defer.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_allowed_list_starts_no_discord_voice_call(tmp_path: Path) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    bot = make_discord(AssistantConfig(allowed_user_ids=set()), tmp_path, {"main": "100"})
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.members = [SimpleNamespace(id=7, bot=False)]
    with (
        patch.object(bot.core, "config", replace(bot.core.config, voice_channel_id="900")),
        patch.object(bot._client, "get_channel", return_value=channel),
    ):
        result = await bot.core.voice.join_voice("main", "Say hi")
    assert "allowed_user_ids" in result
    assert bot.core.voice.voice_session is None


def test_main_logs_an_error_for_discord_with_no_allowed_users(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("claude_assistant.main.asyncio.run", lambda coro: coro.close())
    with caplog.at_level(logging.ERROR, logger="claude_assistant.main"):
        _main_with_minimal_instance(monkeypatch, tmp_path)
    assert any(r.levelno == logging.ERROR and "allowed_user_ids" in r.getMessage() for r in caplog.records)


# --- a retried reply resumes from its first unsent chunk ---


@pytest.mark.asyncio
async def test_a_retried_reply_does_not_repost_sent_chunks(bot: DiscordConnector) -> None:
    channel = MagicMock()
    posted: list[str] = []
    failed = []  # the second chunk's first try fails

    async def send_response(channel, agent_name, content, files=None, silent=False):
        if len(posted) == 1 and not failed:
            failed.append(True)
            raise RuntimeError("discord 500")
        posted.append(content)

    text = "\n\n".join(f"paragraph {n} " + "x" * 1500 for n in range(3))
    with patch.object(bot, "_send_response", new=send_response):
        await bot._deliver_result(channel, "main", text)
    assert len(posted) == 3
    assert [p.split()[1] for p in posted] == ["0", "1", "2"]


@pytest.mark.asyncio
async def test_a_reply_that_timed_out_resumes_after_its_sent_chunks(bot: DiscordConnector) -> None:
    channel = MagicMock()
    posted: list[str] = []
    hung = []

    async def send_response(channel, agent_name, content, files=None, silent=False):
        if len(posted) == 2 and not hung:
            hung.append(True)
            await asyncio.sleep(60)
        posted.append(content)

    text = "\n\n".join(f"paragraph {n} " + "x" * 1500 for n in range(3))
    with patch.object(bot, "_send_response", new=send_response), patch.object(bot, "DELIVER_TIMEOUT_S", 0.05):
        await bot._deliver_result(channel, "main", text)
    assert [p.split()[1] for p in posted] == ["0", "1", "2"]


# --- finish_voice tasks are kept and their failures logged ---


@pytest.mark.asyncio
async def test_finish_voice_tasks_are_kept_and_their_failures_logged(
    bot: DiscordConnector, caplog: pytest.LogCaptureFixture
) -> None:
    from claude_assistant.discord.voice import DiscordVoiceEndpoint
    from types import SimpleNamespace

    voice_channel = SimpleNamespace(id=999, members=[])
    session = SimpleNamespace(agent_name="main", endpoint=DiscordVoiceEndpoint(voice_channel, {7}))
    bot.core.voice._voice_session = session
    gate = asyncio.Event()

    async def finish(s) -> None:
        await gate.wait()
        raise RuntimeError("hang-up failed")

    bot.core.voice.finish_voice = finish
    member = SimpleNamespace(id=7)
    await bot._client.on_voice_state_update(member, SimpleNamespace(channel=voice_channel), SimpleNamespace(channel=None))
    assert len(bot._tasks) == 1
    with caplog.at_level(logging.ERROR, logger="claude_assistant.discord.connector"):
        gate.set()
        await asyncio.gather(*bot._tasks, return_exceptions=True)
        await asyncio.sleep(0)
    assert not bot._tasks
    assert "hang-up failed" in caplog.text
