from datetime import datetime
from pathlib import Path

import pytest

from claude_assistant.archive import ArchiveRegistry, ConversationArchive
from tests.fakes import make_topics
from claude_assistant.memory_tidy import IDLE_S, MIN_GAP_S, MIN_NEW_CHARS, tidy_due, tidy_prompt, tidy_since

NOW = 10_000_000.0


class _Archive:
    """The memory view, plus recording what was said (labels name conversations)."""

    def __init__(self, store) -> None:
        from tests.fakes import Said
        self.view = ArchiveRegistry(store).get("main")
        self.said = Said(store)
        self.record, self.set_title = self.said.record, self.said.set_title

    def __getattr__(self, name):
        return getattr(self.view, name)


@pytest.fixture
def archive(store, tmp_path) -> ConversationArchive:
    make_topics(store, tmp_path, ("main",), channels={"main": "1"})
    return _Archive(store)


def _talk(archive, at: float, chars: int = MIN_NEW_CHARS) -> None:
    archive.record("111", "chat", "user", "x" * chars, at=at)


def test_not_due_without_conversation(archive) -> None:
    assert not tidy_due(archive, NOW)


def test_due_after_enough_talk_and_a_lull(archive) -> None:
    _talk(archive, NOW - IDLE_S - 60)
    assert tidy_due(archive, NOW)


def test_not_due_while_the_agent_is_busy(archive) -> None:
    _talk(archive, NOW - 60)
    assert not tidy_due(archive, NOW)


def test_not_due_for_small_talk(archive) -> None:
    _talk(archive, NOW - IDLE_S - 60, chars=MIN_NEW_CHARS - 1)
    assert not tidy_due(archive, NOW)


def test_waits_out_the_gap_since_the_last_tidy_up(archive) -> None:
    archive.record("new-t", "memory", "user", "tidy", at=NOW - MIN_GAP_S + 3600)
    _talk(archive, NOW - IDLE_S - 60)
    assert not tidy_due(archive, NOW)


def test_counts_only_talk_since_the_last_tidy_up(archive) -> None:
    _talk(archive, NOW - MIN_GAP_S - 7200)
    archive.record("new-t", "memory", "user", "tidy", at=NOW - MIN_GAP_S - 3600)
    assert not tidy_due(archive, NOW)
    _talk(archive, NOW - IDLE_S - 60)
    assert tidy_due(archive, NOW)


def test_wakeups_alone_never_make_a_tidy_up_due(archive) -> None:
    archive.record("new-s", "schedule", "assistant", "x" * MIN_NEW_CHARS * 5, at=NOW - IDLE_S - 60)
    assert not tidy_due(archive, NOW)
    archive.record("new-s", "chat", "user", "x" * MIN_NEW_CHARS, at=NOW - IDLE_S - 30)
    assert tidy_due(archive, NOW)  # a reply in the schedule's thread counts


def test_the_first_tidy_up_looks_back_a_week(archive) -> None:
    assert tidy_since(archive, NOW) == NOW - 7 * 86400
    archive.record("new-t", "memory", "user", "tidy", at=NOW - 100)
    assert tidy_since(archive, NOW) == NOW - 100


def test_prompt_lists_conversations_and_asks_for_a_record(archive) -> None:
    _talk(archive, NOW - 5000, chars=10)
    archive.set_title("111", "Kyoto stay")
    prompt = tidy_prompt(archive.conversations_since(0), NOW - 86400, first=False,
                         now=datetime.fromtimestamp(NOW))
    assert prompt.startswith("[memory tidy-up — current time:")
    assert '"Kyoto stay" · chat' in prompt and f"conversation {archive.said.ids['111']}" in prompt
    assert "since your last tidy-up" in prompt and "Nobody sees this turn" in prompt
