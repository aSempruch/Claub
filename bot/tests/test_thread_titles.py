from unittest.mock import AsyncMock, patch

import pytest

from claude_assistant.thread_titles import (
    FALLBACK_TITLE,
    clean_title,
    generate_title,
    provisional_title,
)


def test_provisional_title_keeps_short_text() -> None:
    assert provisional_title("  plan   the trip  ") == "plan the trip"


def test_provisional_title_cuts_long_text_at_a_word() -> None:
    title = provisional_title("Can you help me compare three different standing desks for my office")
    assert title.endswith("…")
    assert len(title) <= 41
    assert not title[:-1].endswith(" ")
    assert "Can you help me compare" in title


def test_provisional_title_falls_back_when_empty() -> None:
    assert provisional_title("   ") == FALLBACK_TITLE


@pytest.mark.parametrize("raw, expected", [
    ("Standing Desk Comparison", "Standing Desk Comparison"),
    ('"Trip Planning."\n', "Trip Planning"),
    ("Title: Tax Questions", "Tax Questions"),
    ("**Garden Layout**\nextra commentary", "Garden Layout"),
    # Longer than asked for (2 to 4 words): kept, cut to its first seven words; refusing it left the provisional title.
    ("Migrate Claub to Mac Mini STT", "Migrate Claub to Mac Mini STT"),
    ("This is far too long to be a thread title at all", "This is far too long to be"),
    ("Plan the trip to Lisbon, then book flights home", "Plan the trip to Lisbon, then book"),
])
def test_clean_title_normalizes(raw: str, expected: str) -> None:
    assert clean_title(raw) == expected


@pytest.mark.parametrize("raw", ["", "   \n"])
def test_clean_title_rejects_unusable(raw: str) -> None:
    assert clean_title(raw) is None


@pytest.mark.asyncio
async def test_generate_title_uses_the_one_shot_model() -> None:
    with patch("claude_assistant.thread_titles.run_one_shot", new=AsyncMock(return_value="Desk Shopping\n")) as run:
        assert await generate_title("which desk should I buy?", "haiku") == "Desk Shopping"
    prompt, model = run.await_args.args
    assert "which desk should I buy?" in prompt
    assert model == "haiku"


@pytest.mark.asyncio
async def test_generate_title_returns_none_on_failure() -> None:
    with patch("claude_assistant.thread_titles.run_one_shot", new=AsyncMock(return_value=None)):
        assert await generate_title("hello", "haiku") is None
    assert await generate_title("   ", "haiku") is None
