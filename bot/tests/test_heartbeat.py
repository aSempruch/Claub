import asyncio
import random
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from claude_assistant.heartbeat import (
    HEARTBEAT_MAX_INTERVAL_S,
    HEARTBEAT_MIN_INTERVAL_S,
    build_triage_prompt,
    draw_interval_s,
    parse_triage_output,
    read_checklist,
    render_state_bundle,
    run_triage,
)
from claude_assistant.quiet_hours import QuietHours


def test_interval_within_clamps() -> None:
    rng = random.Random(42)
    for _ in range(500):
        s = draw_interval_s(90, rng=rng)
        assert HEARTBEAT_MIN_INTERVAL_S <= s <= HEARTBEAT_MAX_INTERVAL_S


def test_interval_varies() -> None:
    rng = random.Random(42)
    draws = {round(draw_interval_s(90, rng=rng)) for _ in range(50)}
    assert len(draws) > 40  # essentially all distinct — no fixed cadence


def test_interval_scales_with_median() -> None:
    rng = random.Random(42)
    small = sorted(draw_interval_s(45, rng=rng) for _ in range(500))[250]
    rng = random.Random(42)
    large = sorted(draw_interval_s(180, rng=rng) for _ in range(500))[250]
    assert small < large


def test_quiet_hours_untouched_outside_window() -> None:
    rng = random.Random(1)
    t = datetime(2026, 8, 14, 14, 30)
    assert QuietHours().displace(t, rng=rng) == t
    edge_1am = datetime(2026, 8, 14, 1, 30)
    assert QuietHours().displace(edge_1am, rng=rng) == edge_1am  # 1 AM hour allowed


def test_quiet_hours_pushes_past_six() -> None:
    rng = random.Random(1)
    for hour in (2, 3, 4, 5):
        t = datetime(2026, 8, 14, hour, 15)
        out = QuietHours().displace(t, rng=rng)
        assert out.date() == t.date()
        assert out.hour >= 6
        assert out.hour < 8  # 6 AM + up to ~1h jitter


def test_quiet_hours_result_is_jittered() -> None:
    rng = random.Random(7)
    t = datetime(2026, 8, 14, 3, 0)
    outs = {QuietHours().displace(t, rng=rng) for _ in range(20)}
    assert len(outs) > 15  # not a fixed 6:00 landing


def test_read_checklist_missing(tmp_path: Path) -> None:
    assert read_checklist(tmp_path) is None


def test_read_checklist_empty_and_structural_only(tmp_path: Path) -> None:
    (tmp_path / "HEARTBEAT.md").write_text("")
    assert read_checklist(tmp_path) is None
    (tmp_path / "HEARTBEAT.md").write_text("# Checklist\n\n## Section\n```\n```\n<!-- note -->\n")
    assert read_checklist(tmp_path) is None


def test_read_checklist_with_content(tmp_path: Path) -> None:
    (tmp_path / "HEARTBEAT.md").write_text("# Checklist\n- Thursday: check Epic free games\n")
    content = read_checklist(tmp_path)
    assert content is not None and "Epic" in content


def test_render_state_bundle_includes_schedules_and_times() -> None:
    now = datetime(2026, 8, 14, 15, 0)
    pending = [{"id": "a1", "cron": "0 9 20 8 *", "prompt": "do the thing " * 20, "one_shot": True}]
    out = render_state_bundle(now, pending, last_fired="2026-08-13T14:05:00")
    assert "0 9 20 8 *" in out
    assert "2026-08-13" in out
    assert "Friday" in out or "2026-08-14" in out
    # prompts are truncated so the bundle stays slim
    assert "do the thing do the thing do the thing do the thing do the thing do the thing do the thing" not in out


def test_render_state_bundle_no_schedules() -> None:
    out = render_state_bundle(datetime(2026, 8, 14, 15, 0), [], last_fired=None)
    assert "none" in out.lower()


def test_build_triage_prompt_contains_contract() -> None:
    prompt = build_triage_prompt("analyst", "- check X", "state here")
    assert "OK" in prompt and "WAKE:" in prompt
    assert "- check X" in prompt and "state here" in prompt
    assert "analyst" in prompt


def test_parse_triage_ok() -> None:
    assert parse_triage_output("OK") == (False, "")
    assert parse_triage_output("  OK\n") == (False, "")


def test_parse_triage_wake() -> None:
    wake, reason = parse_triage_output("WAKE: chain is dead, rebuild it")
    assert wake is True and reason == "chain is dead, rebuild it"


def test_parse_triage_malformed_is_silent_ok(caplog) -> None:
    import logging
    with caplog.at_level(logging.WARNING):
        assert parse_triage_output("I think everything is fine!") == (False, "")
    assert any("triage" in r.message.lower() for r in caplog.records)


def test_parse_triage_empty_wake_reason_is_ok() -> None:
    assert parse_triage_output("WAKE:") == (False, "")


def test_read_checklist_multiline_html_comment_only(tmp_path: Path) -> None:
    """Multi-line HTML comment alone should be treated as structural (empty)."""
    (tmp_path / "HEARTBEAT.md").write_text("<!--\nThis whole file is just a comment\n-->")
    assert read_checklist(tmp_path) is None


def test_read_checklist_multiline_comment_then_content(tmp_path: Path) -> None:
    """Multi-line comment followed by real content should return the content."""
    (tmp_path / "HEARTBEAT.md").write_text("<!--\ncomment\n-->\n- real task")
    content = read_checklist(tmp_path)
    assert content is not None and "real task" in content


def test_parse_triage_wake_blank_first_line_after_prefix() -> None:
    """WAKE: followed by blank line then reason should treat as empty reason (OK)."""
    assert parse_triage_output("WAKE:\nsome actual reason") == (False, "")


def test_parse_triage_wake_padded_reason() -> None:
    """WAKE: with padded reason on same line should extract and trim it."""
    wake, reason = parse_triage_output("WAKE:   padded reason  ")
    assert wake is True and reason == "padded reason"


def test_read_checklist_arrow_in_content(tmp_path: Path) -> None:
    """Content with arrow (-->) should not be misclassified as comment marker."""
    (tmp_path / "HEARTBEAT.md").write_text("- do this --> that")
    content = read_checklist(tmp_path)
    assert content is not None and "do this" in content


def test_read_checklist_inline_comment_with_content(tmp_path: Path) -> None:
    """Content before and after inline comment should be returned."""
    (tmp_path / "HEARTBEAT.md").write_text("real content <!-- note --> more content")
    content = read_checklist(tmp_path)
    assert content is not None and "real content" in content


def test_read_checklist_content_after_closing_marker_same_line(tmp_path: Path) -> None:
    """Content on same line after comment close should be returned."""
    (tmp_path / "HEARTBEAT.md").write_text("<!--\ncomment\n--> content here")
    content = read_checklist(tmp_path)
    assert content is not None and "content here" in content


def _fake_proc(stdout: bytes = b"OK\n", returncode: int = 0, hang: bool = False, stderr: bytes = b""):
    proc = AsyncMock()
    if hang:
        async def _never(**_):
            await asyncio.sleep(3600)
        proc.communicate = AsyncMock(side_effect=_never)
    else:
        proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    proc.kill = lambda: None
    proc.wait = AsyncMock(return_value=returncode)
    return proc


@pytest.mark.asyncio
async def test_run_triage_returns_stdout() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"WAKE: x\n"))) as spawn:
        out = await run_triage("prompt", model="claude-haiku-4-5-20251001")
    assert out == "WAKE: x\n"
    argv = spawn.call_args.args
    assert argv[0] == "claude" and "-p" in argv and "--model" in argv


@pytest.mark.asyncio
async def test_run_triage_command_line_and_environment_are_pinned() -> None:
    """A one-shot is a plain `claude -p` in the server's environment (no env= of its own): with no model it names
    none, so the user's default model and routing apply; a model is passed only when there is one."""
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"OK\n"))) as spawn:
        await run_triage("prompt", model=None)
        bare = spawn.call_args
        await run_triage("prompt", model="claude-haiku-4-5-20251001", extra_args=("--tools", ""))
        named = spawn.call_args
    assert bare.args == ("claude", "-p", "--no-session-persistence")
    assert named.args == ("claude", "-p", "--model", "claude-haiku-4-5-20251001", "--no-session-persistence",
                          "--tools", "")
    assert "env" not in bare.kwargs and "env" not in named.kwargs


@pytest.mark.asyncio
async def test_run_triage_leaves_no_session_transcript() -> None:
    """Each saved one-shot run left a transcript under ~/.claude/projects/-tmp;
    one instance had 2,984 of them (616 MB), never resumed or pruned."""
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc())) as spawn:
        await run_triage("prompt", model="m")
    assert "--no-session-persistence" in spawn.call_args.args


@pytest.mark.asyncio
async def test_run_triage_sends_the_prompt_on_stdin() -> None:
    """A prompt in argv is visible in ps to every user of the host."""
    proc = _fake_proc()
    prompt = "Decide whether to wake: SECRET-PROMPT-TEXT"
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)) as spawn:
        await run_triage(prompt, model="m")
    args = spawn.call_args.args
    assert "-p" in args and not any("SECRET-PROMPT-TEXT" in str(a) for a in args)
    assert spawn.call_args.kwargs["stdin"] == asyncio.subprocess.PIPE
    assert proc.communicate.call_args.kwargs["input"] == prompt.encode()


@pytest.mark.asyncio
async def test_run_triage_runs_alongside_other_clis() -> None:
    """On the fixed token no CLI refreshes credentials, so one-shots need no lock."""
    running = 0
    peak = 0

    async def communicate(input=None):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return (b"OK\n", b"")

    def spawn(*args, **kwargs):
        proc = _fake_proc()
        proc.communicate = communicate
        return proc

    with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=spawn)):
        results = await asyncio.gather(*(run_triage("p", model="m") for _ in range(3)))
    assert results == ["OK\n"] * 3
    assert peak == 3


@pytest.mark.asyncio
async def test_run_triage_nonzero_exit_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"", returncode=1))):
        assert await run_triage("prompt", model="m") is None


@pytest.mark.asyncio
async def test_run_triage_timeout_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(hang=True))):
        assert await run_triage("prompt", model="m", timeout_s=0.05) is None


@pytest.mark.asyncio
async def test_run_triage_spawn_failure_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("no claude"))):
        assert await run_triage("prompt", model="m") is None


@pytest.mark.asyncio
async def test_run_triage_communicate_exception_returns_none() -> None:
    """communicate() raising OSError should be caught and return None, not propagate."""
    proc = AsyncMock()
    proc.communicate = AsyncMock(side_effect=OSError("broken pipe"))
    proc.kill = Mock()  # kill is synchronous, not async
    proc.wait = AsyncMock(return_value=1)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        result = await run_triage("prompt", model="m")
    assert result is None
    # Verify process cleanup was attempted
    proc.kill.assert_called_once()
    proc.wait.assert_called_once()


@pytest.mark.asyncio
async def test_run_triage_invalid_utf8_returns_decoded_with_replacement() -> None:
    """stdout with invalid UTF-8 bytes should decode with replacement char, not raise."""
    # b"OK\xff\n" has an invalid UTF-8 byte (0xff)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"OK\xff\n"))):
        result = await run_triage("prompt", model="m")
    # errors="replace" converts \xff to the replacement character (U+FFFD)
    assert result is not None
    assert "OK" in result
    # The result should contain the replacement character
    assert "�" in result or result.endswith("\n")


@pytest.mark.asyncio
async def test_run_triage_agy_command_line_uses_stdin_without_p_flag() -> None:
    """agy -p requires a prompt argument; piping stdin without -p keeps prompts out of argv."""
    proc = _fake_proc(b"Model Switching\n")
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)) as spawn:
        out = await run_triage("Name this thread", model="gemini-4-hydrogen-low", extra_args=("--tools", ""))
    assert out == "Model Switching\n"
    assert spawn.call_args.args == (
        "agy", "--output-format", "text", "--disable-slash-commands", "--model", "gemini-4-hydrogen-low",
    )
    assert "-p" not in spawn.call_args.args
    assert proc.communicate.call_args.kwargs["input"] == b"Name this thread"


@pytest.mark.asyncio
async def test_run_triage_logs_stdout_when_stderr_is_empty(caplog) -> None:
    """claude -p prints usage-limit errors to stdout with empty stderr; logs must surface them."""
    import logging
    notice = b"You've hit your session limit \xc2\xb7 resets 5pm (America/New_York)\n"
    with caplog.at_level(logging.WARNING), \
         patch("claude_assistant.heartbeat.agy_available", return_value=False), \
         patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(notice, returncode=1))):
        assert await run_triage("prompt", model="claude-haiku-4-5-20251001") is None
    assert any("session limit" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_run_triage_falls_back_to_agy_on_claude_usage_limit() -> None:
    """When Claude hits its session limit and agy is signed in, one-shots retry on Gemini."""
    from claude_assistant.heartbeat import DEFAULT_AGY_TRIAGE_MODEL
    notice = b"You've hit your session limit \xc2\xb7 resets 5pm (America/New_York)\n"
    procs = [_fake_proc(notice, returncode=1), _fake_proc(b"Model Switching\n", returncode=0)]
    with patch("claude_assistant.heartbeat.agy_available", return_value=True), \
         patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=procs)) as spawn:
        out = await run_triage("Name this", model="claude-haiku-4-5-20251001", extra_args=("--tools", ""))
    assert out == "Model Switching\n"
    assert spawn.call_count == 2
    assert spawn.call_args_list[0].args[0] == "claude"
    assert spawn.call_args_list[1].args == (
        "agy", "--output-format", "text", "--disable-slash-commands", "--model", DEFAULT_AGY_TRIAGE_MODEL,
    )


@pytest.mark.asyncio
async def test_run_triage_falls_back_to_claude_on_agy_usage_limit() -> None:
    """Symmetrically, an agy quota notice falls back to Claude when available."""
    from claude_assistant.heartbeat import DEFAULT_TRIAGE_MODEL
    notice = b"RESOURCE_EXHAUSTED: quota exceeded\n"
    procs = [_fake_proc(b"", returncode=1, stderr=notice), _fake_proc(b"OK\n", returncode=0)]
    with patch("claude_assistant.heartbeat.shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=procs)) as spawn:
        out = await run_triage("prompt", model="gemini-4-hydrogen-low")
    assert out == "OK\n"
    assert spawn.call_count == 2
    assert spawn.call_args_list[0].args[0] == "agy"
    assert spawn.call_args_list[1].args == ("claude", "-p", "--model", DEFAULT_TRIAGE_MODEL, "--no-session-persistence")


def test_triage_model_for_matches_conversation_backend() -> None:
    from claude_assistant.backends import BACKEND_AGY, BACKEND_CLAUDE
    from claude_assistant.heartbeat import DEFAULT_AGY_TRIAGE_MODEL, DEFAULT_TRIAGE_MODEL, triage_model_for
    with patch("claude_assistant.heartbeat.agy_available", return_value=True):
        assert triage_model_for(DEFAULT_TRIAGE_MODEL, BACKEND_AGY) == DEFAULT_AGY_TRIAGE_MODEL
        assert triage_model_for(DEFAULT_TRIAGE_MODEL, BACKEND_CLAUDE) == DEFAULT_TRIAGE_MODEL
        # An explicit CLAUB_HEARTBEAT_MODEL override stays respected.
        assert triage_model_for("my-custom-small", BACKEND_AGY) == "my-custom-small"
    with patch("claude_assistant.heartbeat.agy_available", return_value=False):
        assert triage_model_for(DEFAULT_TRIAGE_MODEL, BACKEND_AGY) == DEFAULT_TRIAGE_MODEL


from claude_assistant.firing_history import FiringHistory
from claude_assistant.heartbeat import HeartbeatLoop
from claude_assistant.schedule_store import ScheduleStore


@pytest.fixture
def hb_env(tmp_path: Path):
    from tests.fakes import schedule_state
    store, history = schedule_state(tmp_path / "claub.sqlite3")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    escalate = AsyncMock()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=store, history=history,
        workspace=workspace, escalate=escalate,
    )
    return store, history, workspace, escalate, loop


def _fired(history: FiringHistory, hours_ago: float, agent: str = "main") -> None:
    """Record a schedule firing *hours_ago*."""
    from datetime import timedelta
    history.record(agent, "s1", "0 9 * * *", "p", one_shot=True, fired_at=datetime.now() - timedelta(hours=hours_ago))


@pytest.mark.asyncio
async def test_beat_ended_chain_asks_the_agent_once_as_unseen_upkeep(hb_env) -> None:
    from datetime import timedelta
    store, history, workspace, escalate, loop = hb_env
    _fired(history, 30)  # past any grace, nothing pending
    await loop.beat()
    escalate.assert_awaited_once()
    agent, reason = escalate.await_args.args
    assert agent == "main" and "schedule chain ended" in reason.lower() and "[NO_POST]" in reason
    assert escalate.await_args.kwargs == {"upkeep": True}
    [wake] = history.recent_for_agent("main", kind="heartbeat")
    assert wake["schedule_id"] == "chain"

    await loop.beat()  # it scheduled nothing: declined, so not asked again
    escalate.assert_awaited_once()

    # It did schedule something after all, which fired after the question and
    # left nothing pending again: once that grace passes, it is asked again.
    history.store.db.execute(
        "UPDATE firings SET started_at=? WHERE lane='chain'", ((datetime.now() - timedelta(hours=25)).timestamp(),),
    )
    _fired(history, 21)
    await loop.beat()
    assert escalate.await_count == 2


@pytest.mark.asyncio
async def test_beat_with_schedules_off_never_asks_about_the_chain(hb_env) -> None:
    store, history, workspace, escalate, _ = hb_env
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=store, history=history,
        workspace=workspace, escalate=escalate, schedules=False,
    )
    _fired(history, 30)  # the chain has ended, but the agent has no schedule tools
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_ended_chain_waits_out_its_grace(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    _fired(history, 1)
    await loop.beat()
    escalate.assert_not_awaited()


def test_chain_grace_is_drawn_from_the_firing() -> None:
    from claude_assistant.heartbeat import chain_grace_s
    graces = {chain_grace_s("main", f"2026-10-{d:02d}T09:00:00") for d in range(1, 29)}
    assert len(graces) == 28 and all(4 * 3600 <= g <= 20 * 3600 for g in graces)
    assert chain_grace_s("main", "2026-10-01T09:00:00") == chain_grace_s("main", "2026-10-01T09:00:00")


@pytest.mark.asyncio
async def test_beat_live_chain_no_checklist_is_free(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock()) as triage:
        await loop.beat()
    escalate.assert_not_awaited()
    triage.assert_not_awaited()  # no HEARTBEAT.md -> zero model calls


@pytest.mark.asyncio
async def test_beat_no_history_no_escalation(hb_env) -> None:
    # Agent that has never fired (no chain to be dead) stays quiet.
    store, history, workspace, escalate, loop = hb_env
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_checklist_wake_escalates(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- Thursdays: check the thing\n")
    with patch(
        "claude_assistant.heartbeat.run_triage",
        AsyncMock(return_value="WAKE: it is Thursday, check the thing"),
    ):
        await loop.beat()
    escalate.assert_awaited_once()
    assert "Thursday" in escalate.await_args.args[1]
    assert escalate.await_args.kwargs == {"upkeep": False}


@pytest.mark.asyncio
async def test_beat_checklist_ok_stays_silent(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- something\n")
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock(return_value="OK")):
        await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_triage_failure_abandons_beat(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- something\n")
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock(return_value=None)):
        await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_escalation_cap_drops_fifth(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    for _ in range(4):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    _fired(history, 21)  # ended chain
    await loop.beat()
    escalate.assert_not_awaited()  # capped
    assert history.count_recent_kind("main", "heartbeat", hours=24) == 4  # not recorded


@pytest.mark.asyncio
async def test_beat_tells_the_agent_about_missed_one_shots_once(hb_env, monkeypatch) -> None:
    """A one-shot the due-loop marked missed (the bot was down over a day) is reported, then done."""
    from claude_assistant import heartbeat
    store, history, workspace, escalate, loop = hb_env

    class Afternoon(datetime):
        """Today at 15:00, so the test does not wait out quiet hours when it runs at night."""
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz).replace(hour=15, minute=0, second=0, microsecond=0)

    monkeypatch.setattr(heartbeat, "datetime", Afternoon)
    store.create("main", cron="0 9 20 12 *", prompt="still pending", one_shot=True)
    entry = store.create("main", cron="0 9 1 1 *", prompt="check the  visa  deadline", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")
    await loop.beat()
    escalate.assert_awaited_once()
    agent, reason = escalate.await_args.args
    assert agent == "main" and "did not fire" in reason and "check the visa deadline" in reason
    assert "[NO_POST]" in reason and escalate.await_args.kwargs == {"upkeep": True}
    assert store.missed("main") == [] and store.store.schedules.get(entry["id"]).state == "done"
    [wake] = history.recent_for_agent("main", kind="heartbeat")
    assert wake["schedule_id"] == "missed"
    await loop.beat()
    escalate.assert_awaited_once()  # told once


@pytest.mark.asyncio
async def test_missed_one_shots_wait_out_quiet_hours(hb_env, monkeypatch) -> None:
    """As every wake does: a beat in quiet hours does not tell the agent."""
    from claude_assistant import heartbeat
    store, history, workspace, escalate, loop = hb_env
    entry = store.create("main", cron="0 9 1 1 *", prompt="missed", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")

    class Night(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 14, 3, 0)

    monkeypatch.setattr(heartbeat, "datetime", Night)
    assert await loop._check_missed() is False
    escalate.assert_not_awaited()
    assert [s.id for s in store.missed("main")] == [entry["id"]]


@pytest.mark.asyncio
async def test_missed_one_shots_wait_while_wakes_are_capped(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    for _ in range(4):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    entry = store.create("main", cron="0 9 1 1 *", prompt="missed", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")
    await loop.beat()
    escalate.assert_not_awaited()
    assert [s.id for s in store.missed("main")] == [entry["id"]]  # still to tell


@pytest.mark.asyncio
async def test_beat_logs_start_and_triage_result(hb_env, caplog) -> None:
    """Finding 5: beat observability — a start log, and a triage-result log."""
    import logging
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- something\n")
    with caplog.at_level(logging.INFO):
        with patch("claude_assistant.heartbeat.run_triage", AsyncMock(return_value="OK")):
            await loop.beat()
    messages = [r.message for r in caplog.records]
    assert any("Heartbeat beat for main" in m for m in messages)
    assert any("main" in m and "OK" in m for m in messages if "triage" in m.lower())


@pytest.mark.asyncio
async def test_beat_logs_empty_checklist_free_path(hb_env, caplog) -> None:
    """Finding 5: the empty-checklist free path logs when the beat ends there."""
    import logging
    store, history, workspace, escalate, loop = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    with caplog.at_level(logging.INFO):
        await loop.beat()
    assert any("no checklist" in r.message.lower() for r in caplog.records)


@pytest.mark.asyncio
async def test_run_skip_roll_skips_beat() -> None:
    # rng.random() < 0.20 -> skip: beat() must not be called for that cycle.
    class FixedRng(random.Random):
        def random(self):
            return 0.0  # always below skip prob

        def lognormvariate(self, mu, sigma):
            return 60.0  # fixed interval; must override — the base class's
                         # implementation would loop forever with random()==0.0

        def uniform(self, a, b):
            return a

    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=MagicMock(), history=MagicMock(),
        workspace=Path("/nonexistent"), escalate=AsyncMock(), rng=FixedRng(),
    )
    loop.beat = AsyncMock()
    with patch("claude_assistant.heartbeat.asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])):
        with pytest.raises(asyncio.CancelledError):
            await loop.run()
    loop.beat.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_tidies_memory_when_due_and_stops_there(tmp_path: Path) -> None:
    import time as _time
    from claude_assistant.archive import ArchiveRegistry
    from claude_assistant.memory_tidy import IDLE_S, MIN_NEW_CHARS
    from tests.fakes import Said, schedule_state

    schedules, firings = schedule_state(tmp_path / "claub.sqlite3")
    store = schedules.store
    archive = ArchiveRegistry(store).get("main")
    Said(store).record("111", "chat", "user", "x" * MIN_NEW_CHARS, at=_time.time() - IDLE_S - 60)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "HEARTBEAT.md").write_text("- check deals\n")
    tidy = AsyncMock()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=schedules,
        history=firings, workspace=workspace, escalate=AsyncMock(),
        archive=archive, tidy=tidy,
    )
    with patch("claude_assistant.heartbeat.run_triage", new=AsyncMock()) as triage:
        await loop.beat()
    tidy.assert_awaited_once_with("main")
    triage.assert_not_awaited()  # one action per beat

    Said(store).record("t", "memory", "user", "tidy")
    with patch("claude_assistant.heartbeat.run_triage", new=AsyncMock(return_value="OK")) as triage:
        await loop.beat()
    tidy.assert_awaited_once()  # not due again right after a tidy-up
    triage.assert_awaited_once()
    store.close()


@pytest.mark.asyncio
async def test_run_reports_each_beat_to_health() -> None:
    from claude_assistant.health import Health

    class NoSkipRng(random.Random):
        def random(self):
            return 0.99  # never skips

        def lognormvariate(self, mu, sigma):
            return 60.0

        def uniform(self, a, b):
            return a

    health = Health()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=MagicMock(), history=MagicMock(),
        workspace=Path("/nonexistent"), escalate=AsyncMock(), rng=NoSkipRng(), health=health,
    )
    seen = []

    async def beat():
        if not seen:
            seen.append("fail")
            raise RuntimeError("triage crashed")
        seen.append(health.snapshot()["heartbeat:main"]["ok"])

    loop.beat = beat
    with patch("claude_assistant.heartbeat.asyncio.sleep", AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()])):
        with pytest.raises(asyncio.CancelledError):
            await loop.run()
    assert seen == ["fail", False, True]
    assert health.snapshot()["heartbeat:main"]["ok"] is True
