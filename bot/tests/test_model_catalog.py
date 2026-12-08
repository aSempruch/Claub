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

    monkeypatch.setattr(catalog, "_query", fake_query)
    assert [(o.value, o.label) for o in await list_models()] == [("sonnet", "Sonnet — Everyday")]
