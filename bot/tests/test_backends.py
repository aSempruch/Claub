"""Backend routing, mid-conversation backend switching with recap, and idle-compaction gating."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.process_builder import build_agent_process
from claude_assistant.agy_process import AgyProcess
from claude_assistant.codex_process import CodexProcess
from claude_assistant.providers import AGY, CLAUDE, CODEX, backend_of, cli_model_of, parse_model
from claude_assistant.claude_process import AgentProcess
from claude_assistant.config import AssistantConfig, resolve_voice_model
from claude_assistant.store import Store
from claude_assistant.turn_events import TurnResult
from tests.fakes import _FakeProcess, make_topics


@pytest.mark.parametrize(("model", "expected"), [
    (None, (CLAUDE.name, None)),
    ("", (CLAUDE.name, None)),
    ("sonnet", (CLAUDE.name, "sonnet")),
    ("claude-opus-5-5", (CLAUDE.name, "claude-opus-5-5")),
    ("gemini-4-neon", (AGY.name, "gemini-4-neon")),
    ("Gemini-4-Hydrogen-Low", (AGY.name, "Gemini-4-Hydrogen-Low")),
    ("agy/gemini-4-carbon", (AGY.name, "gemini-4-carbon")),
    ("agy/claude-opus-5-5", (AGY.name, "claude-opus-5-5")),
    ("agy/", (AGY.name, None)),
    ("gpt-6.3-astra", (CODEX.name, "gpt-6.3-astra")),
    ("codex/gpt-6.2-sol", (CODEX.name, "gpt-6.2-sol")),
    ("codex/o9", (CODEX.name, "o9")),
    ("codex/", (CODEX.name, None)),
])
def test_parse_model_routes_backends(model, expected) -> None:
    assert parse_model(model) == expected
    assert backend_of(model) == expected[0]
    assert cli_model_of(model) == expected[1]


def test_build_agent_process_selects_backend_class(tmp_path: Path) -> None:
    cfg = AssistantConfig(model="sonnet")
    claude_proc = build_agent_process(
        name="main", workspace=tmp_path, config=cfg, mcp_configs=[], disallowed_skills=[],
    )
    assert isinstance(claude_proc, AgentProcess)
    assert claude_proc.backend == CLAUDE.name

    gemini_proc = build_agent_process(
        name="main", workspace=tmp_path, config=cfg, mcp_configs=[], disallowed_skills=[],
        model_override="gemini-4-neon",
    )
    assert isinstance(gemini_proc, AgyProcess)
    assert gemini_proc.backend == AGY.name

    codex_proc = build_agent_process(
        name="main", workspace=tmp_path, config=cfg, mcp_configs=[], disallowed_skills=[],
        model_override="gpt-6.3-astra",
    )
    assert isinstance(codex_proc, CodexProcess)
    assert codex_proc.backend == CODEX.name

    agy_claude_proc = build_agent_process(
        name="main", workspace=tmp_path, config=cfg, mcp_configs=[], disallowed_skills=[],
        model_override="agy/claude-opus-5-5",
    )
    assert isinstance(agy_claude_proc, AgyProcess)
    assert agy_claude_proc.backend == AGY.name


def test_resolve_voice_model_respects_backend() -> None:
    cfg = AssistantConfig(voice_models={"claude": "haiku", "gemini": "gemini-4-hydrogen"})
    assert resolve_voice_model(cfg, None, backend=CLAUDE.name) == "haiku"
    assert resolve_voice_model(cfg, None, backend=AGY.name) == "gemini-4-hydrogen"
    assert resolve_voice_model(cfg, None, "gemini-4-neon", backend=CLAUDE.name) == "gemini-4-neon"


class _BackendFakeProcess(_FakeProcess):
    def __init__(self, model: str | None = None, cwd: Path | None = None, *, backend: str, call_context: str = "") -> None:
        super().__init__(model, cwd)
        self.backend = backend
        self.supports_idle_compaction = backend == CLAUDE.name
        self.call_context = call_context
        self.context_pct = 55.0

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        self.started_with_session = session_id
        self.session_id = session_id or f"{self.backend}-sess-{len(_FakeProcess.made)}"
        self.is_alive = True

    async def send_message(self, content: str, **kwargs) -> TurnResult:
        return TurnResult(f"[{self.backend}] {content}")


@pytest.mark.asyncio
async def test_switching_backend_mid_conversation_recaps_and_skips_idle_compaction(tmp_path: Path) -> None:
    _FakeProcess.made = []
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    try:
        layout = make_topics(store, tmp_path, ("main",), channels={"main": "100"})
        config = AssistantConfig(model="sonnet")
        runtime = AgentRuntime(
            config=config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[],
        )
        conv = runtime.new_conversation("main", "chat")

        def make_proc(**kwargs):
            model = kwargs.get("model_override") or config.model
            proc = _BackendFakeProcess(
                model, kwargs.get("cwd"),
                backend=backend_of(model), call_context=kwargs.get("call_context", ""),
            )
            _FakeProcess.made.append(proc)
            return proc

        with patch("claude_assistant.process_builder.build_agent_process", side_effect=make_proc):
            # Turn 1 on Claude: session saved with backend='claude', tracked for idle compaction.
            store.messages.record(conv, "user", "chat", shown="remember zebra", said="remember zebra")
            await runtime.run_turn("main", "remember zebra", conv=conv, kind="chat", record_user=False)
            s1 = store.sessions.current(conv)
            assert s1 is not None and s1.backend == CLAUDE.name
            assert conv in runtime._idle_convs

            # Switch conversation to Gemini: old Claude session is cleared, Agy starts with recap and no session_id.
            runtime.models.set_conversation_model(conv, "gemini-4-neon")
            await runtime.run_turn("main", "what animal?", conv=conv, kind="chat")
            s2 = store.sessions.current(conv)
            assert s2 is not None and s2.backend == AGY.name
            assert s2.session_id != s1.session_id
            agy_proc = _FakeProcess.made[-1]
            assert agy_proc.started_with_session is None
            assert "remember zebra" in agy_proc.call_context
            # Agy turns do not queue for Anthropic idle compaction.
            assert conv not in runtime._idle_convs
        runtime.archives.close()
    finally:
        store.close()


def test_core_small_model_for_picks_agy_for_gemini_conversations(tmp_path: Path, monkeypatch) -> None:
    from claude_assistant.claub_core import ClaubCore
    monkeypatch.delenv("CLAUB_HEARTBEAT_MODEL", raising=False)
    store = Store.open(tmp_path / "data" / "claub.sqlite3")
    try:
        layout = make_topics(store, tmp_path, ("main",), channels={"main": "100"})
        config = AssistantConfig(model="sonnet")
        runtime = AgentRuntime(
            config=config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[],
        )
        core = ClaubCore(config=config, runtime=runtime)
        claude_conv = runtime.new_conversation("main", "chat")
        gemini_conv = runtime.new_conversation("main", "chat")
        runtime.models.set_conversation_model(gemini_conv, "gemini-4-neon")
        with patch.object(AGY, "available", return_value=True):
            assert core.small_model_for("main", claude_conv) == CLAUDE.triage_model
            assert core.small_model_for("main", gemini_conv) == AGY.triage_model
        with patch.object(AGY, "available", return_value=False):
            assert core.small_model_for("main", gemini_conv) == CLAUDE.triage_model
        runtime.archives.close()
    finally:
        store.close()
