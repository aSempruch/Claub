from datetime import datetime
from pathlib import Path

import pytest

from claude_assistant.schedule_store import ScheduleStore
from tests.fakes import schedule_state


@pytest.fixture
def store(tmp_path: Path) -> ScheduleStore:
    return schedule_state(tmp_path / "claub.sqlite3")[0]


def test_list_empty(store: ScheduleStore) -> None:
    assert store.list("main") == []


def test_create_schedule(store: ScheduleStore) -> None:
    entry = store.create("main", cron="0 9 * * *", prompt="morning check", one_shot=False)
    assert entry["cron"] == "0 9 * * *"
    assert entry["prompt"] == "morning check"
    assert entry["one_shot"] is False
    assert len(entry["id"]) == 6


def test_list_returns_created(store: ScheduleStore) -> None:
    store.create("main", cron="0 9 * * *", prompt="morning", one_shot=False)
    store.create("main", cron="0 17 * * *", prompt="evening", one_shot=True)
    entries = store.list("main")
    assert len(entries) == 2


def test_delete_schedule(store: ScheduleStore) -> None:
    entry = store.create("main", cron="0 9 * * *", prompt="morning", one_shot=False)
    assert store.delete("main", entry["id"]) is True
    assert store.list("main") == []


def test_delete_nonexistent(store: ScheduleStore) -> None:
    assert store.delete("main", "aaaaaa") is False


def test_delete_wrong_agent(store: ScheduleStore) -> None:
    entry = store.create("main", cron="0 9 * * *", prompt="test", one_shot=False)
    assert store.delete("journalist", entry["id"]) is False
    assert len(store.list("main")) == 1


def test_persistence(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    store1 = schedule_state(path)[0]
    store1.create("main", cron="0 9 * * *", prompt="test", one_shot=False)
    store1.store.close()
    store2 = schedule_state(path)[0]
    assert len(store2.list("main")) == 1


def test_all_schedules(store: ScheduleStore) -> None:
    store.create("main", cron="0 9 * * *", prompt="m1", one_shot=False)
    store.create("journalist", cron="0 10 * * *", prompt="j1", one_shot=True)
    all_entries = store.all()
    assert "main" in all_entries
    assert "journalist" in all_entries
    assert len(all_entries["main"]) == 1
    assert len(all_entries["journalist"]) == 1


def test_id_uniqueness(store: ScheduleStore) -> None:
    ids = set()
    for i in range(50):
        entry = store.create("main", cron="0 9 * * *", prompt=f"test {i}", one_shot=False)
        ids.add(entry["id"])
    assert len(ids) == 50


def test_a_new_store_is_empty(store: ScheduleStore) -> None:
    assert store.all() == {}


def test_a_one_shot_gets_an_absolute_time_and_stays_after_firing(store: ScheduleStore) -> None:
    now = datetime(2026, 11, 14, 12, 0).timestamp()
    entry = store.create("main", cron="30 9 20 11 *", prompt="once", one_shot=True, now=now)
    s = store.store.schedules.get(entry["id"])
    assert (s.kind, s.fire_at, s.state, s.skip_chance) == ("once", datetime(2026, 11, 20, 9, 30).timestamp(), "active", 0)
    store.store.schedules.set_state(entry["id"], "done")
    assert store.list("main") == [] and store.store.schedules.get(entry["id"]) is not None
    assert store.delete("main", entry["id"]) is False  # only active ones are the agent's to delete


def test_entries_keep_the_shape_agents_see(store: ScheduleStore) -> None:
    entry = store.create("main", cron="0 9 * * 1", prompt="weekly", one_shot=False, skip_chance=0.36)
    assert set(entry) == {"id", "cron", "prompt", "one_shot"}
    assert store.store.schedules.get(entry["id"]).skip_chance == 0.36


def test_missed_one_shots_are_listed_until_reported(store: ScheduleStore) -> None:
    entry = store.create("main", cron="30 9 20 11 *", prompt="once", one_shot=True)
    store.store.schedules.set_state(entry["id"], "missed")
    assert [s.id for s in store.missed("main")] == [entry["id"]] and store.list("main") == []
    store.mark_reported([entry["id"]])
    assert store.missed("main") == [] and store.store.schedules.get(entry["id"]).state == "done"
