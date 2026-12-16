"""Model listing against the real CLI. Listing starts no turn and uses no quota.

The test skips where the Claude Code CLI is not installed; inside the Claub
container, where it is installed and signed in (the image has no dev group), run:
  uv run --with pytest pytest tests/test_model_catalog.py -v
"""
import shutil

import pytest

from claude_assistant.model_catalog import list_models
from claude_assistant.providers import PROVIDERS

pytestmark = pytest.mark.asyncio


def _check(options):
    values = [o.value for o in options]
    assert values and len(values) == len(set(values))
    assert all(o.label and len(o.label) <= 100 for o in options)
    return values


@pytest.mark.skipif(shutil.which("claude") is None, reason="requires the Claude Code CLI")
async def test_claude_lists_its_model_picker():
    values = _check(await list_models())
    # An entry can name a variant, such as "opus[1m]" for the 1M-context Opus.
    assert {"opus", "sonnet", "haiku"} <= {v.split("[")[0] for v in values}
    # The CLI's own default is left to /model reset.
    assert "default" not in values


async def test_list_models_asks_claude_code(monkeypatch):
    """Without a CLI: the listing queries `claude` and drops the CLI's own default."""
    import claude_assistant.providers.claude as claude_provider
    from claude_assistant.providers import AGY, CODEX

    async def fake_query(cmd, requests, pick, timeout):
        assert cmd[0] == "claude"
        assert requests[0]["request"] == {"subtype": "initialize"}
        return pick({"type": "control_response", "response": {
            "request_id": "models", "response": {"models": [
                {"value": "default", "displayName": "Default"},
                {"value": "sonnet", "displayName": "Sonnet", "description": "Everyday"},
            ]}}})

    async def no_agy(timeout):
        return []

    monkeypatch.setattr(claude_provider, "_query", fake_query)
    monkeypatch.setattr(AGY, "list_models", no_agy)
    monkeypatch.setattr(CODEX, "list_models", no_agy)
    assert [(o.value, o.label) for o in await list_models()] == [("sonnet", "Sonnet — Everyday")]


async def test_parse_agy_models_deduplicates_efforts_and_prefixes_non_gemini():
    from claude_assistant.providers.agy import parse_agy_models

    sample = (
        "\r⠋ Fetching available models...\r"
        "gemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-4-neon-low              Gemini 4 Neon (Low)\n"
        "gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)\n"
        "gemini-pro-orchestrator-neon   Orchestrator (Neon)\n"
        "claude-opus-5-5-high           Claude Opus 5.5 (High)\n"
        "claude-opus-5-5-low            Claude Opus 5.5 (Low)\n"
    )
    assert [(o.value, o.label) for o in parse_agy_models(sample)] == [
        ("gemini-4-neon", "Gemini 4 Neon"),
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
        ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
        ("agy/claude-opus-5-5", "Claude Opus 5.5 (agy)"),
    ]


async def test_list_models_merges_claude_and_agy(monkeypatch):
    from claude_assistant.providers import AGY, CLAUDE, CODEX, ModelOption

    async def fake_claude(timeout):
        return [ModelOption("sonnet", "Sonnet")]

    async def fake_agy(timeout):
        return [ModelOption("gemini-4-neon", "Gemini 4 Neon"), ModelOption("agy/claude-opus-5-5", "Claude Opus 5.5 (agy)")]

    async def fake_codex(timeout):
        return [ModelOption("gpt-6.3-astra", "GPT-6.3 Astra"), ModelOption("sonnet", "duplicate")]

    monkeypatch.setattr(CLAUDE, "list_models", fake_claude)
    monkeypatch.setattr(AGY, "list_models", fake_agy)
    monkeypatch.setattr(CODEX, "list_models", fake_codex)
    assert [o.value for o in await list_models()] == ["sonnet", "gemini-4-neon", "agy/claude-opus-5-5", "gpt-6.3-astra"]


async def test_codex_options_become_codex_models():
    from claude_assistant.providers import CODEX
    from claude_assistant.providers.codex import parse_codex_options

    response = {"configOptions": [
        {"id": "reasoning_effort", "options": [{"value": "low", "name": "Low"}]},
        {"id": "model", "options": [
            {"value": "gpt-6.3-astra", "name": "6.3 Astra", "description": "Most capable."},
            {"value": "o9-mini", "name": "o9 mini"},
        ]},
    ]}
    options = parse_codex_options(response)
    assert [(o.value, o.label) for o in options] == [
        ("gpt-6.3-astra", "GPT-6.3 Astra — Most capable."), ("codex/o9-mini", "o9 mini"),
    ]
    assert {o.backend for o in options} == {CODEX.name}


async def test_parse_agy_models_handles_tab_separated_piped_output():
    """Non-TTY `agy models` separates slug and display name with a single tab."""
    from claude_assistant.providers.agy import parse_agy_models

    sample = (
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-neon-low\tGemini 4 Neon (Low)\n"
        "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    parsed = parse_agy_models(sample)
    assert [(o.value, o.label, o.backend) for o in parsed] == [
        ("gemini-4-neon", "Gemini 4 Neon", "agy"),
        ("gemini-4-carbon", "Gemini 4 Carbon", "agy"),
        ("agy/claude-opus-5-5", "Claude Opus 5.5 (agy)", "agy"),
    ]


async def test_get_models_caches_and_invalidates_when_agy_auth_appears(monkeypatch):
    import claude_assistant.model_catalog as catalog
    from claude_assistant.providers import ModelOption

    catalog.clear_cache()
    calls = 0
    token_mtime = [None]

    async def fake_list(timeout=30, providers=PROVIDERS):
        nonlocal calls
        calls += 1
        if token_mtime[0] is None:
            return [ModelOption("opus", "Opus")]
        return [ModelOption("opus", "Opus"), ModelOption("gemini-4-neon", "Gemini 4 Neon")]

    monkeypatch.setattr(catalog, "list_models", fake_list)
    monkeypatch.setattr(catalog, "_sign_in_mtime", lambda providers=PROVIDERS: token_mtime[0])

    first = await catalog.get_models()
    second = await catalog.get_models()
    assert [m.value for m in first] == ["opus"]
    assert [m.value for m in second] == ["opus"]
    assert calls == 1

    # Signing into agy invalidates the cache immediately.
    token_mtime[0] = 123456.0
    third = await catalog.get_models()
    assert [m.value for m in third] == ["opus", "gemini-4-neon"]
    assert calls == 2
    catalog.clear_cache()


async def test_with_pins_puts_the_pinned_models_first_in_their_order():
    """The pinned come first, in the setting's order, marked; the rest keep theirs; unknown pins are skipped."""
    from claude_assistant.model_catalog import DEFAULT_PINNED_MODELS, with_pins
    from claude_assistant.providers import ModelOption

    options = [ModelOption("claude-fable-5-1", "Fable 5.1"), ModelOption("haiku", "Haiku"), ModelOption("sonnet", "Sonnet"),
               ModelOption("opus", "Opus"), ModelOption("gemini-4-carbon", "Carbon"), ModelOption("gemini-4-neon", "Neon")]
    assert [(o.value, o.pinned) for o in with_pins(options, DEFAULT_PINNED_MODELS)] == [
        ("opus", True), ("sonnet", True), ("gemini-4-neon", True),
        ("claude-fable-5-1", False), ("haiku", False), ("gemini-4-carbon", False),
    ]
    assert [o.value for o in with_pins(options, ["gone", "haiku"])][:2] == ["haiku", "claude-fable-5-1"]


async def test_get_models_persists_across_restarts(monkeypatch):
    import claude_assistant.model_catalog as catalog
    from claude_assistant.providers import ModelOption

    catalog.clear_cache()
    saved: dict[str, str] = {}
    calls = 0

    async def fake_list(timeout=30, providers=PROVIDERS):
        nonlocal calls
        calls += 1
        return [ModelOption("opus", "Opus 5.5"), ModelOption("gemini-4-neon", "Gemini 4 Neon")]

    monkeypatch.setattr(catalog, "list_models", fake_list)
    monkeypatch.setattr(catalog, "_sign_in_mtime", lambda providers=PROVIDERS: 100.0)
    catalog.configure_cache(read=lambda: saved.get("k"), write=lambda v: saved.__setitem__("k", v))

    first = await catalog.get_models()
    assert [m.value for m in first] == ["opus", "gemini-4-neon"]
    assert calls == 1
    assert "k" in saved

    # Simulate restart: in-memory cache cleared, persistence reloads it without invoking CLIs.
    catalog.clear_cache(keep_persistence=True)
    reloaded = await catalog.get_models()
    assert [(m.value, m.label) for m in reloaded] == [("opus", "Opus 5.5"), ("gemini-4-neon", "Gemini 4 Neon")]
    assert calls == 1
    catalog.clear_cache()


async def test_get_models_stale_while_revalidate_returns_immediately(monkeypatch):
    import asyncio
    import time

    import claude_assistant.model_catalog as catalog
    from claude_assistant.providers import ModelOption

    catalog.clear_cache()
    now = [10_000.0]
    gate = asyncio.Event()
    calls = 0

    async def fake_list(timeout=30, providers=PROVIDERS):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [ModelOption("opus", "Opus")]
        await gate.wait()
        return [ModelOption("opus", "Opus"), ModelOption("sonnet", "Sonnet")]

    monkeypatch.setattr(catalog, "list_models", fake_list)
    monkeypatch.setattr(catalog, "_sign_in_mtime", lambda providers=PROVIDERS: None)
    monkeypatch.setattr(time, "time", lambda: now[0])

    first = await catalog.get_models(ttl=60.0)
    assert [m.value for m in first] == ["opus"]

    # Past TTL: returns the cached list immediately without waiting on gate, and refreshes in the background.
    now[0] += 120.0
    stale = await asyncio.wait_for(catalog.get_models(ttl=60.0), timeout=1.0)
    assert [m.value for m in stale] == ["opus"]

    gate.set()
    assert catalog._refresh_task is not None
    await catalog._refresh_task

    refreshed = await catalog.get_models(ttl=60.0)
    assert [m.value for m in refreshed] == ["opus", "sonnet"]
    assert calls == 2
    catalog.clear_cache()


async def test_get_models_keeps_last_good_cache_on_refresh_failure_or_agy_hiccup(monkeypatch):
    import claude_assistant.model_catalog as catalog
    from claude_assistant.providers import AGY, ModelOption

    catalog.clear_cache()
    monkeypatch.setattr(catalog, "_sign_in_mtime", lambda providers=PROVIDERS: 555.0)

    async def initial(timeout=30, providers=PROVIDERS):
        return [ModelOption("opus", "Opus"), ModelOption("gemini-4-neon", "Gemini 4 Neon")]

    monkeypatch.setattr(catalog, "list_models", initial)
    assert [m.value for m in await catalog.get_models()] == ["opus", "gemini-4-neon"]

    # Forced refresh failure keeps the cached catalog.
    async def broken(timeout=30, providers=PROVIDERS):
        raise RuntimeError("cli timeout")

    monkeypatch.setattr(catalog, "list_models", broken)
    assert [m.value for m in await catalog.get_models(force=True)] == ["opus", "gemini-4-neon"]

    # Transient agy failure while still signed in keeps the previously cached agy models.
    async def broken_agy(timeout):
        raise RuntimeError("agy transient failure")

    monkeypatch.setattr(AGY, "list_models", broken_agy)
    kept_agy = await catalog._listed(AGY, 5, PROVIDERS)
    assert [m.value for m in kept_agy] == ["gemini-4-neon"]
    catalog.clear_cache()
