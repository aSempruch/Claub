"""A schedule's summary in protocol v2 (computed by the server; the fake keeps a copy of the same words)."""
from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from claude_assistant import schedule_words
from claude_assistant.schedule_words import summary


@pytest.mark.parametrize("cron,words", [
    ("30 9 * * 1-5", "Weekdays 9:30"), ("0 7 * * *", "Daily 7:00"), ("0 10 * * 0,6", "Weekends 10:00"),
    ("15 18 * * 1", "Mondays 18:15"), ("0 8 * * 1,3,5", "Mon, Wed, Fri 8:00"), ("0 9 1 * *", "Monthly on the 1st, 9:00"),
    ("0 9 22 * *", "Monthly on the 22nd, 9:00"), ("5 * * * *", "Hourly at :05"), ("*/15 * * * *", "Every 15 minutes"),
    ("0 */4 * * *", "Every 4 hours"), ("5 4 * 2 *", "Cron 5 4 * 2 *"),
])
def test_cron_summaries(cron, words) -> None:
    assert summary("cron", cron, None) == words


def test_a_one_shot_names_its_local_time() -> None:
    at = time.mktime((2026, 11, 20, 16, 5, 0, 0, 0, -1))
    assert summary("once", None, at) == f"Once, {time.strftime('%a %d %b', time.localtime(at))} 16:05"


def test_the_fake_has_the_same_words() -> None:
    fake = (Path(__file__).resolve().parents[2] / "protocol" / "v2" / "fake" / "fake_claub.py").read_text()
    ours = Path(schedule_words.__file__).read_text().split("DAYS = (", 1)[1]
    assert ours.replace("def summary(", "def schedule_summary(") in fake
    assert re.search(r"def schedule_summary\(kind", fake)
