"""The providers: the routing table and looking a provider up by model or by name."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from claude_assistant.agy_process import AgyProcess
from claude_assistant.claude_process import AgentProcess
from claude_assistant.codex_process import CodexProcess
from claude_assistant.local_process import LocalClaudeProcess
from claude_assistant.config import AssistantConfig, resolve_voice_model
from claude_assistant.providers import (
    AGY,
    CLAUDE,
    CODEX,
    FALLBACK,
    LOCAL,
    PROVIDERS,
    authentication_message,
    listing_order,
    named,
    provider_for,
    route,
    triage_argv,
    triage_fallback_model,
)


@pytest.mark.parametrize(("model", "provider", "cli_model"), [
    # No model, or a blank one: the fallback with the CLI's own default.
    (None, CLAUDE, None),
    ("", CLAUDE, None),
    ("   ", CLAUDE, None),
    # agy's prefix: the rest is the CLI model, stripped; the prefix alone is agy's default.
    ("agy/gemini-4-carbon", AGY, "gemini-4-carbon"),
    ("AGY/ claude-opus-5-5 ", AGY, "claude-opus-5-5"),
    ("agy/", AGY, None),
    # agy's family: passed on as it is (case kept).
    ("gemini-4-neon", AGY, "gemini-4-neon"),
    ("Gemini-4-Hydrogen-Low", AGY, "Gemini-4-Hydrogen-Low"),
    # Codex's prefix and family.
    ("codex/o9", CODEX, "o9"),
    ("Codex/gpt-6.2-sol", CODEX, "gpt-6.2-sol"),
    ("codex/", CODEX, None),
    ("gpt-6.3-astra", CODEX, "gpt-6.3-astra"),
    ("GPT-6.3-astra", CODEX, "GPT-6.3-astra"),
    # A local model: the rest is its id on the instance's own model server.
    ("local/qwen4-35b-a3b-iq4xs-108k", LOCAL, "qwen4-35b-a3b-iq4xs-108k"),
    # Anything else is Claude's, stripped.
    ("opus", CLAUDE, "opus"),
    (" claude-opus-5-5 ", CLAUDE, "claude-opus-5-5"),
    ("gemini", CLAUDE, "gemini"),
    ("gpt", CLAUDE, "gpt"),
    ("my-agy/x", CLAUDE, "my-agy/x"),
])
def test_routing_table(model, provider, cli_model) -> None:
    assert route(model) == (provider, cli_model)
    assert provider_for(model) is provider


def test_claude_is_last_and_the_fallback() -> None:
    assert PROVIDERS[-1] is CLAUDE is FALLBACK
    assert CLAUDE.prefix is None and CLAUDE.families == ()
    assert listing_order() == (CLAUDE, AGY, CODEX, LOCAL)
    assert len({p.name for p in PROVIDERS}) == len(PROVIDERS)


def test_register_adds_a_provider_before_claude(monkeypatch, tmp_path) -> None:
    """An entry point's own CLI: routed, named, listed and allowed by default; Claude Code stays last."""
    import dataclasses

    from claude_assistant import providers
    from claude_assistant.config import load_config
    from claude_assistant.subscription_usage import _label

    monkeypatch.setattr(providers, "PROVIDERS", PROVIDERS)  # put back after the test
    mine = dataclasses.replace(CODEX, name="mine", cli="mine", prefix="mine/", families=("mine-",),
                               usage_key="mine", usage_label="Mine")
    providers.register(mine)
    assert providers.PROVIDERS == (AGY, CODEX, LOCAL, mine, CLAUDE)
    assert route("mine-2") == (mine, "mine-2") and route("mine/x") == (mine, "x") and route("opus")[0] is CLAUDE
    assert named("mine") is mine and listing_order() == (CLAUDE, AGY, CODEX, LOCAL, mine)
    assert AssistantConfig().providers == providers.PROVIDERS and _label("mine") == "Mine"
    (tmp_path / "agents.yaml").write_text("model: mine-2\n")
    assert load_config(tmp_path / "agents.yaml").providers == providers.PROVIDERS
    with pytest.raises(ValueError, match="mine"):
        providers.register(mine)


def test_named_looks_up_the_stored_backend() -> None:
    assert [named(name) for name in ("claude", "agy", "codex", "local")] == [CLAUDE, AGY, CODEX, LOCAL]
    assert named("gemini") is None and named(None) is None


def test_each_provider_names_its_process_class() -> None:
    assert CLAUDE.process_class() is AgentProcess
    assert AGY.process_class() is AgyProcess
    assert CODEX.process_class() is CodexProcess
    assert LOCAL.process_class() is LocalClaudeProcess
    for provider in PROVIDERS:
        assert provider.process_class().backend == provider.name


def test_credential_messages_by_name_with_the_fallback_for_any_other() -> None:
    assert "agy acp --login" in authentication_message("agy")
    assert "codex login --device-auth" in authentication_message("codex")
    assert authentication_message("claude") == authentication_message() == authentication_message("other")
    assert "claude auth status" in authentication_message()


def test_codex_one_shots_run_on_claude_and_fall_back_nowhere() -> None:
    assert triage_argv("gpt-6.3-astra", "p", ()) == [
        "claude", "-p", "--model", "gpt-6.3-astra", "--no-session-persistence",
    ]
    assert triage_argv("agy/x", " ", ()) is None
    with patch.object(AGY, "available", return_value=True):
        assert triage_fallback_model("gpt-6.3-astra", PROVIDERS) is None
        assert triage_fallback_model("haiku", PROVIDERS) == AGY.triage_model


def test_voice_models_by_provider_keys() -> None:
    cfg = AssistantConfig(voice_models={"claude": "haiku", "agy": "gemini-4-carbon", "gemini": "gemini-4-hydrogen"})
    assert resolve_voice_model(cfg, None, backend="agy") == "gemini-4-carbon"
    assert resolve_voice_model(cfg, None, backend="codex") == "haiku"
    assert resolve_voice_model(cfg, None, backend=None) == "haiku"
    assert resolve_voice_model(AssistantConfig(voice_models={"claude": "haiku"}), None, backend="agy") is None
