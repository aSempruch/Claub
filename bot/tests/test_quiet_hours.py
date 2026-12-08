import random
import time
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

from claude_assistant.mcp_server import check_quiet_hours, create_mcp_server
from claude_assistant.quiet_hours import QuietHours
from tests.fakes import harness_auth, schedule_state

EASTERN = QuietHours(timezone="America/New_York")


@pytest.fixture
def pacific(monkeypatch):
    """Put the process clock on Pacific time, as in a container with TZ=America/Los_Angeles."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_default_window_is_two_to_six_local() -> None:
    quiet = QuietHours()
    assert not quiet.contains(datetime(2026, 10, 27, 1, 59))
    assert quiet.contains(datetime(2026, 10, 27, 2, 0))
    assert quiet.contains(datetime(2026, 10, 27, 5, 59))
    assert not quiet.contains(datetime(2026, 10, 27, 6, 0))


def test_window_can_wrap_past_midnight() -> None:
    quiet = QuietHours(start=22, end=6)
    assert not quiet.contains(datetime(2026, 10, 27, 21, 59))
    assert quiet.contains(datetime(2026, 10, 27, 23, 0))
    assert quiet.contains(datetime(2026, 10, 27, 0, 30))
    assert not quiet.contains(datetime(2026, 10, 27, 6, 0))
    out = quiet.displace(datetime(2026, 10, 27, 23, 30), rng=random.Random(1))
    assert datetime(2026, 10, 28, 6, 0) <= out < datetime(2026, 10, 28, 7, 0)


def test_zoned_window_follows_that_zones_clock(pacific) -> None:
    # 2-6 AM Eastern is 11 PM-3 AM Pacific.
    assert not EASTERN.contains(datetime(2026, 10, 26, 22, 59))
    assert EASTERN.contains(datetime(2026, 10, 26, 23, 0))
    assert EASTERN.contains(datetime(2026, 10, 27, 2, 59))
    assert not EASTERN.contains(datetime(2026, 10, 27, 3, 0))
    assert not EASTERN.contains(datetime(2026, 10, 27, 4, 45))


def test_zoned_displacement_returns_local_time_after_the_windows_end(pacific) -> None:
    rng = random.Random(3)
    for _ in range(20):
        out = EASTERN.displace(datetime(2026, 10, 27, 0, 30), rng=rng)
        assert out.tzinfo is None
        assert datetime(2026, 10, 27, 3, 0) <= out < datetime(2026, 10, 27, 4, 0)


def test_describe_gives_the_local_equivalent_of_a_zoned_window(pacific) -> None:
    assert QuietHours().describe() == "02:00-06:00"
    assert EASTERN.describe(datetime(2026, 10, 27, 12, 0)) == (
        "02:00-06:00 America/New_York, 23:00-03:00 local time"
    )


def test_one_shots_are_checked_against_the_zoned_window(pacific) -> None:
    with patch("claude_assistant.mcp_server._now", return_value=datetime(2026, 10, 26, 12, 0)):
        error = check_quiet_hours("22 0 27 10 *", one_shot=True, quiet=EASTERN)
        assert error is not None
        assert "America/New_York" in error and "23:00-03:00 local time" in error
        assert check_quiet_hours("45 4 27 10 *", one_shot=True, quiet=EASTERN) is None
        assert check_quiet_hours("45 4 27 10 *", one_shot=True) is not None


def test_recurring_schedules_are_checked_against_the_zoned_window(pacific) -> None:
    assert check_quiet_hours("30 23 * * *", quiet=EASTERN) is not None
    assert check_quiet_hours("0 4 * * *", quiet=EASTERN) is None
    assert check_quiet_hours("0 22 * * *", quiet=EASTERN) is None


@pytest.mark.asyncio
async def test_create_schedule_description_names_the_window(tmp_path) -> None:
    server = create_mcp_server(schedule_state(tmp_path / "claub.sqlite3")[0], MagicMock(), quiet=QuietHours(start=1, end=5),
                               auth=harness_auth())
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert "Schedules cannot fire during quiet hours (01:00-05:00)." in tools["create_schedule"].description
    assert "one_shot: When *True*" in tools["create_schedule"].description
