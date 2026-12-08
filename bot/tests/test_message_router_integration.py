"""The real router against the real CLI (one short call). Skipped unless CLAUDE_INTEGRATION_TEST=1, as the
other integration tests."""
from __future__ import annotations

import asyncio
import os

import pytest

from claude_assistant.heartbeat import DEFAULT_TRIAGE_MODEL
from claude_assistant.message_router import ClaudeRouter, TopicCandidate

pytestmark = pytest.mark.skipif(os.environ.get("CLAUDE_INTEGRATION_TEST") != "1", reason="Set CLAUDE_INTEGRATION_TEST=1 to run")


def test_the_real_router_picks_the_topic_that_fits() -> None:
    topics = [TopicCandidate("t_shop", "Shopping", "groceries, things to buy"),
              TopicCandidate("t_money", "Investing", "index funds, the Roth IRA")]
    decision = asyncio.run(ClaudeRouter(DEFAULT_TRIAGE_MODEL, generated=True, timeout_s=30).decide(
        "Add paper towels and oat milk to the list", topics, []))
    assert decision.topic_id == "t_shop" and decision.conversation_id is None
