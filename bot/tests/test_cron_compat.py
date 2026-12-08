"""Cron expressions keep the semantics schedules had on main (croniter, day fields ANDed, on an explicit zone)."""
from datetime import datetime

import pytest

from claude_assistant.cron_compat import next_fire, next_fire_ts, validate_cron

MONDAY = datetime(2026, 1, 5, 0, 0)


def _weekday(cron: str) -> int:
    return next_fire(cron, MONDAY).weekday()


def test_numeric_monday_fires_monday() -> None:
    assert _weekday("0 9 * * 1") == 0


def test_numeric_sunday_fires_sunday() -> None:
    assert _weekday("0 9 * * 0") == 6


def test_seven_means_sunday() -> None:
    assert _weekday("0 9 * * 7") == 6


def test_named_days() -> None:
    assert _weekday("0 9 * * mon") == 0 and _weekday("0 9 * * fri") == 4


def test_ranges_lists_and_steps() -> None:
    fires = [next_fire("0 9 * * 0-4", datetime(2026, 1, d, 10)).weekday() for d in range(4, 11)]
    assert set(fires) == {6, 0, 1, 2, 3}  # Sun-Thu
    assert {next_fire("0 9 * * 1,3,5", datetime(2026, 1, d, 10)).weekday() for d in range(4, 11)} == {0, 2, 4}


def test_day_of_month_and_day_of_week_must_both_match_as_on_main() -> None:
    """MF4a: APScheduler's from_crontab ANDed them; the fields keep that meaning."""
    assert next_fire("0 9 13 * 1", datetime(2026, 1, 6)) == datetime(2026, 4, 13, 9)  # the next Monday the 13th
    assert next_fire("0 9 1 * 1", datetime(2026, 1, 1)) == datetime(2026, 6, 1, 9)
    assert next_fire("0 9 13 * *", datetime(2026, 1, 6)) == datetime(2026, 1, 13, 9)  # one field: as before
    assert next_fire("0 9 * * 1", datetime(2026, 1, 6)) == datetime(2026, 1, 12, 9)


def test_a_cron_that_never_fires_is_invalid() -> None:
    with pytest.raises(ValueError, match="fires"):
        validate_cron("0 0 31 2 *")


def test_times_are_computed_in_the_zone_not_the_process_clock() -> None:
    """MF1/SF1: the same instant gives the zone's wall time whatever the process TZ."""
    from zoneinfo import ZoneInfo
    after = datetime(2026, 11, 14, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    ny = next_fire_ts("0 15 20 11 *", after, ZoneInfo("America/New_York"))
    assert ny == datetime(2026, 11, 20, 20, 0, tzinfo=ZoneInfo("UTC")).timestamp()  # 3 PM EST


def test_the_fall_back_hour_is_not_fired_twice() -> None:
    from zoneinfo import ZoneInfo

    from claude_assistant.cron_compat import fires
    tz = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 0, 0, tzinfo=tz)
    it = fires("30 1 * * *", start, tz)
    assert [next(it).isoformat() for _ in range(2)] == ["2026-11-01T01:30:00-04:00", "2026-11-02T01:30:00-05:00"]
    it = fires("50 * * * *", start, tz)
    assert [next(it).strftime("%H:%M%z") for _ in range(3)] == ["00:50-0400", "01:50-0400", "02:50-0500"]


def test_next_fire_is_strictly_after() -> None:
    assert next_fire("0 9 * * *", datetime(2026, 1, 5, 9, 0)) == datetime(2026, 1, 6, 9, 0)
    assert next_fire_ts("0 9 * * *", datetime(2026, 1, 5, 8).timestamp()) == datetime(2026, 1, 5, 9).timestamp()


@pytest.mark.parametrize("cron", ["0 9 * * 8", "0 9 * *", "not a cron", "99 9 * * *", 5])
def test_invalid_expressions_raise_value_error(cron) -> None:
    with pytest.raises(ValueError):
        validate_cron(cron)
