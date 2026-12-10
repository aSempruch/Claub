"""Model listing against the real CLI. Listing starts no turn and uses no quota.

The test skips where the Claude Code CLI is not installed; inside the Claub
container, where it is installed and signed in (the image has no dev group), run:
  uv run --with pytest pytest tests/test_model_catalog.py -v
"""
import shutil

import pytest

from claude_assistant.model_catalog import list_models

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
    import claude_assistant.model_catalog as catalog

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

    monkeypatch.setattr(catalog, "_query", fake_query)
    monkeypatch.setattr(catalog, "_agy_models_safe", no_agy)
    assert [(o.value, o.label) for o in await list_models()] == [("sonnet", "Sonnet — Everyday")]


async def test_parse_agy_models_deduplicates_efforts_and_prefixes_non_gemini():
    from claude_assistant.model_catalog import parse_agy_models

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
    import claude_assistant.model_catalog as catalog
    from claude_assistant.model_catalog import ModelOption

    async def fake_claude(timeout):
        return [ModelOption("sonnet", "Sonnet")]

    async def fake_agy(timeout):
        return [ModelOption("gemini-4-neon", "Gemini 4 Neon"), ModelOption("agy/claude-opus-5-5", "Claude Opus 5.5 (agy)")]

    monkeypatch.setattr(catalog, "_claude_models", fake_claude)
    monkeypatch.setattr(catalog, "_agy_models_safe", fake_agy)
    assert [o.value for o in await list_models()] == ["sonnet", "gemini-4-neon", "agy/claude-opus-5-5"]


async def test_parse_agy_models_handles_tab_separated_piped_output():
    """Non-TTY `agy models` separates slug and display name with a single tab."""
    from claude_assistant.model_catalog import parse_agy_models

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
    from claude_assistant.model_catalog import ModelOption

    catalog.clear_cache()
    calls = 0
    token_mtime = [None]

    async def fake_list(timeout=30):
        nonlocal calls
        calls += 1
        if token_mtime[0] is None:
            return [ModelOption("opus", "Opus")]
        return [ModelOption("opus", "Opus"), ModelOption("gemini-4-neon", "Gemini 4 Neon")]

    monkeypatch.setattr(catalog, "list_models", fake_list)
    monkeypatch.setattr(catalog, "_agy_token_mtime", lambda: token_mtime[0])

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


async def test_list_models_puts_the_pinned_models_first(monkeypatch):
    """Opus, Sonnet and Gemini 4 Neon come first, in that order, marked pinned; the rest keep their order."""
    import claude_assistant.model_catalog as catalog
    from claude_assistant.model_catalog import ModelOption

    async def fake_claude(timeout):
        return [ModelOption("claude-fable-5-1", "Fable 5.1"), ModelOption("haiku", "Haiku"),
                ModelOption("sonnet", "Sonnet"), ModelOption("opus", "Opus")]

    async def fake_agy(timeout):
        return [ModelOption("gemini-4-carbon", "Gemini 4 Carbon"), ModelOption("gemini-4-neon", "Gemini 4 Neon")]

    monkeypatch.setattr(catalog, "_claude_models", fake_claude)
    monkeypatch.setattr(catalog, "_agy_models_safe", fake_agy)
    models = await list_models()
    assert [(o.value, o.pinned) for o in models] == [
        ("opus", True), ("sonnet", True), ("gemini-4-neon", True),
        ("claude-fable-5-1", False), ("haiku", False), ("gemini-4-carbon", False),
    ]
