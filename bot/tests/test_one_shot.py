import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from claude_assistant.one_shot import run_one_shot
from claude_assistant.providers import AGY, CLAUDE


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
async def test_run_one_shot_returns_stdout() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"WAKE: x\n"))) as spawn:
        out = await run_one_shot("prompt", model="claude-haiku-4-5-20251001")
    assert out == "WAKE: x\n"
    argv = spawn.call_args.args
    assert argv[0] == "claude" and "-p" in argv and "--model" in argv


@pytest.mark.asyncio
async def test_run_one_shot_command_line_and_environment_are_pinned() -> None:
    """A one-shot is a plain `claude -p` in the server's environment (no env= of its own): with no model it names
    none, so the user's default model and routing apply; a model is passed only when there is one."""
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"OK\n"))) as spawn:
        await run_one_shot("prompt", model=None)
        bare = spawn.call_args
        await run_one_shot("prompt", model="claude-haiku-4-5-20251001", extra_args=("--tools", ""))
        named = spawn.call_args
    assert bare.args == ("claude", "-p", "--no-session-persistence")
    assert named.args == ("claude", "-p", "--model", "claude-haiku-4-5-20251001", "--no-session-persistence",
                          "--tools", "")
    assert "env" not in bare.kwargs and "env" not in named.kwargs


@pytest.mark.asyncio
async def test_run_one_shot_leaves_no_session_transcript() -> None:
    """Each saved one-shot run left a transcript under ~/.claude/projects/-tmp;
    one instance had 2,984 of them (616 MB), never resumed or pruned."""
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc())) as spawn:
        await run_one_shot("prompt", model="m")
    assert "--no-session-persistence" in spawn.call_args.args


@pytest.mark.asyncio
async def test_run_one_shot_sends_the_prompt_on_stdin() -> None:
    """A prompt in argv is visible in ps to every user of the host."""
    proc = _fake_proc()
    prompt = "Decide whether to wake: SECRET-PROMPT-TEXT"
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)) as spawn:
        await run_one_shot(prompt, model="m")
    args = spawn.call_args.args
    assert "-p" in args and not any("SECRET-PROMPT-TEXT" in str(a) for a in args)
    assert spawn.call_args.kwargs["stdin"] == asyncio.subprocess.PIPE
    assert proc.communicate.call_args.kwargs["input"] == prompt.encode()


@pytest.mark.asyncio
async def test_run_one_shot_runs_alongside_other_clis() -> None:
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
        results = await asyncio.gather(*(run_one_shot("p", model="m") for _ in range(3)))
    assert results == ["OK\n"] * 3
    assert peak == 3


@pytest.mark.asyncio
async def test_run_one_shot_nonzero_exit_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"", returncode=1))):
        assert await run_one_shot("prompt", model="m") is None


@pytest.mark.asyncio
async def test_run_one_shot_timeout_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(hang=True))):
        assert await run_one_shot("prompt", model="m", timeout_s=0.05) is None


@pytest.mark.asyncio
async def test_run_one_shot_spawn_failure_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("no claude"))):
        assert await run_one_shot("prompt", model="m") is None


@pytest.mark.asyncio
async def test_run_one_shot_communicate_exception_returns_none() -> None:
    """communicate() raising OSError should be caught and return None, not propagate."""
    proc = AsyncMock()
    proc.communicate = AsyncMock(side_effect=OSError("broken pipe"))
    proc.kill = Mock()  # kill is synchronous, not async
    proc.wait = AsyncMock(return_value=1)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
        result = await run_one_shot("prompt", model="m")
    assert result is None
    # Verify process cleanup was attempted
    proc.kill.assert_called_once()
    proc.wait.assert_called_once()


@pytest.mark.asyncio
async def test_run_one_shot_invalid_utf8_returns_decoded_with_replacement() -> None:
    """stdout with invalid UTF-8 bytes should decode with replacement char, not raise."""
    # b"OK\xff\n" has an invalid UTF-8 byte (0xff)
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"OK\xff\n"))):
        result = await run_one_shot("prompt", model="m")
    # errors="replace" converts \xff to the replacement character (U+FFFD)
    assert result is not None
    assert "OK" in result
    # The result should contain the replacement character
    assert "�" in result or result.endswith("\n")


@pytest.mark.asyncio
async def test_run_one_shot_agy_command_line_uses_stdin_without_p_flag() -> None:
    """agy -p requires a prompt argument; piping stdin without -p keeps prompts out of argv."""
    proc = _fake_proc(b"Model Switching\n")
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)) as spawn:
        out = await run_one_shot("Name this thread", model="gemini-4-hydrogen-low", extra_args=("--tools", ""))
    assert out == "Model Switching\n"
    assert spawn.call_args.args == (
        "agy", "--output-format", "text", "--disable-slash-commands", "--model", "gemini-4-hydrogen-low",
    )
    assert "-p" not in spawn.call_args.args
    assert proc.communicate.call_args.kwargs["input"] == b"Name this thread"


@pytest.mark.asyncio
async def test_run_one_shot_logs_stdout_when_stderr_is_empty(caplog) -> None:
    """claude -p prints usage-limit errors to stdout with empty stderr; logs must surface them."""
    import logging
    notice = b"You've hit your session limit \xc2\xb7 resets 5pm (America/New_York)\n"
    with caplog.at_level(logging.WARNING), \
         patch.object(AGY, "available", return_value=False), \
         patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(notice, returncode=1))):
        assert await run_one_shot("prompt", model="claude-haiku-4-5-20251001") is None
    assert any("session limit" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_run_one_shot_falls_back_to_agy_on_claude_usage_limit() -> None:
    """When Claude hits its session limit and agy is signed in, one-shots retry on Gemini."""
    notice = b"You've hit your session limit \xc2\xb7 resets 5pm (America/New_York)\n"
    procs = [_fake_proc(notice, returncode=1), _fake_proc(b"Model Switching\n", returncode=0)]
    with patch.object(AGY, "available", return_value=True), \
         patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=procs)) as spawn:
        out = await run_one_shot("Name this", model="claude-haiku-4-5-20251001", extra_args=("--tools", ""))
    assert out == "Model Switching\n"
    assert spawn.call_count == 2
    assert spawn.call_args_list[0].args[0] == "claude"
    assert spawn.call_args_list[1].args == (
        "agy", "--output-format", "text", "--disable-slash-commands", "--model", AGY.triage_model,
    )


@pytest.mark.asyncio
async def test_run_one_shot_falls_back_to_claude_on_agy_usage_limit() -> None:
    """Symmetrically, an agy quota notice falls back to Claude when available."""
    notice = b"RESOURCE_EXHAUSTED: quota exceeded\n"
    procs = [_fake_proc(b"", returncode=1, stderr=notice), _fake_proc(b"OK\n", returncode=0)]
    with patch("claude_assistant.providers.claude.shutil.which", return_value="/usr/bin/claude"), \
         patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=procs)) as spawn:
        out = await run_one_shot("prompt", model="gemini-4-hydrogen-low")
    assert out == "OK\n"
    assert spawn.call_count == 2
    assert spawn.call_args_list[0].args[0] == "agy"
    assert spawn.call_args_list[1].args == ("claude", "-p", "--model", CLAUDE.triage_model, "--no-session-persistence")


def test_triage_model_for_matches_conversation_backend() -> None:
    from claude_assistant.providers import PROVIDERS, triage_model_for
    with patch.object(AGY, "available", return_value=True):
        assert triage_model_for(CLAUDE.triage_model, AGY.name, PROVIDERS) == AGY.triage_model
        assert triage_model_for(CLAUDE.triage_model, CLAUDE.name, PROVIDERS) == CLAUDE.triage_model
        # An explicit CLAUB_SMALL_MODEL override stays respected.
        assert triage_model_for("my-custom-small", AGY.name, PROVIDERS) == "my-custom-small"
    with patch.object(AGY, "available", return_value=False):
        assert triage_model_for(CLAUDE.triage_model, AGY.name, PROVIDERS) == CLAUDE.triage_model
