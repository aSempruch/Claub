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
