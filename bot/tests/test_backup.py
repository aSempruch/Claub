import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_assistant import backup as backup_module
from claude_assistant.backup import database_count, dated_directories, prune, run_backup
from claude_assistant.integrity import check_database
from claude_assistant.store import Store
from claude_assistant.store.schema import BASE_VERSION, MIGRATIONS
from tests.fakes import damage_archive

NOW = datetime(2026, 11, 14, 4, 12)


def _instance(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "data"
    for name in ("main", "bookworm"):
        (data / "archive").mkdir(parents=True, exist_ok=True)
        archive = sqlite3.connect(data / "archive" / f"{name}.sqlite3")
        archive.execute("PRAGMA journal_mode=WAL")
        archive.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, text TEXT)")
        archive.execute("INSERT INTO messages (text) VALUES (?)", (f"hello from {name}",))
        archive.commit()
        archive.close()
    db = sqlite3.connect(data / "app.sqlite3")
    db.execute("CREATE TABLE t (x)")
    db.execute("INSERT INTO t VALUES ('app')")
    db.commit()
    db.close()
    # The instance's store; the other databases stand for any an MCP keeps under data/.
    store = Store.open(data / "claub.sqlite3")
    store.next_seq("x")
    store.close()
    (data / "browser-tools.json").write_text("{}")  # not backed up
    legacy = data / "legacy-2026-11-01"
    legacy.mkdir()
    (legacy / "archive").mkdir()
    (legacy / "app.sqlite3").write_bytes((data / "app.sqlite3").read_bytes())  # never backed up
    (legacy / "sessions.json").write_text("{}")
    page = data / "pages" / "11111111-1111-4111-8111-111111111111" / "1"
    page.mkdir(parents=True)
    (page / "agent.sqlite3").write_bytes((data / "app.sqlite3").read_bytes())  # a hosted page's file: never backed up
    backups = tmp_path / "backups"
    backups.mkdir()
    return data, backups


def _names(backups: Path) -> list[str]:
    """What a backup directory holds, without its lock file."""
    return sorted(p.name for p in backups.iterdir() if p.name != ".lock")


def _rows(path: Path, sql: str) -> list:
    db = sqlite3.connect(path)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def test_backup_writes_a_dated_directory_of_checked_copies(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    result = run_backup(data, backups, now=NOW)
    target = backups / "2026-11-14"
    assert result.path == target and result.unchecked == []
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()) == [
        "app.sqlite3", "archive/bookworm.sqlite3", "archive/main.sqlite3", "claub.sqlite3",
    ]
    assert check_database(target / "archive" / "main.sqlite3") == "ok"
    assert _rows(target / "archive" / "main.sqlite3", "SELECT text FROM messages") == [("hello from main",)]
    assert _rows(target / "app.sqlite3", "SELECT x FROM t") == [("app",)]
    assert _rows(target / "claub.sqlite3", "SELECT value FROM meta WHERE key='schema_version'") == [(str(BASE_VERSION + len(MIGRATIONS)),)]
    assert _names(backups) == ["2026-11-14"]


def test_a_second_backup_the_same_day_replaces_the_first(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    run_backup(data, backups, now=NOW)
    (backups / "2026-11-14" / "stray").write_text("x")
    db = sqlite3.connect(data / "app.sqlite3")
    db.execute("INSERT INTO t VALUES ('later')")
    db.commit()
    db.close()
    run_backup(data, backups, now=NOW + timedelta(hours=1))
    assert _rows(backups / "2026-11-14" / "app.sqlite3", "SELECT x FROM t") == [("app",), ("later",)]
    assert not (backups / "2026-11-14" / "stray").exists()
    assert _names(backups) == ["2026-11-14"]


def test_a_damaged_database_is_copied_unchecked_and_reported(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    damage_archive(data / "archive" / "main.sqlite3")
    result = run_backup(data, backups, now=NOW)
    target = backups / "2026-11-14" / "archive"
    assert result.unchecked == ["archive/main.sqlite3"]
    assert (target / "main.sqlite3.unchecked").read_bytes() == (data / "archive" / "main.sqlite3").read_bytes()
    assert not (target / "main.sqlite3").exists()
    assert (target / "bookworm.sqlite3").exists()


# --- Review focus 3: nothing partial under the final name ---


def test_a_missing_backup_directory_fails_and_writes_nothing(tmp_path: Path) -> None:
    data, _ = _instance(tmp_path)
    with pytest.raises(FileNotFoundError):
        run_backup(data, tmp_path / "not-mounted", now=NOW)
    assert not (tmp_path / "not-mounted").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unwritable_backup_directory_fails_and_writes_nothing(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    backups.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            run_backup(data, backups, now=NOW)
        assert _names(backups) == []
    finally:
        backups.chmod(0o700)


def test_a_full_disk_mid_backup_leaves_no_partial_and_keeps_the_old_backup(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    run_backup(data, backups, now=NOW)
    before = sorted(p.relative_to(backups) for p in backups.rglob("*"))
    real = backup_module._vacuum_into
    calls = []

    def fills_up(source, target):
        calls.append(source.name)
        if len(calls) == 2:
            target.write_bytes(b"half")  # a partial file, as a full disk leaves
            raise sqlite3.OperationalError("database or disk is full")
        real(source, target)

    with patch.object(backup_module, "_vacuum_into", fills_up):
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            run_backup(data, backups, now=NOW + timedelta(hours=1))
    assert sorted(p.relative_to(backups) for p in backups.rglob("*")) == before
    assert check_database(backups / "2026-11-14" / "archive" / "main.sqlite3") == "ok"


def test_a_failed_first_backup_of_the_day_leaves_no_dated_directory(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    with patch.object(backup_module, "_vacuum_into", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(OSError):
            run_backup(data, backups, now=NOW)
    assert _names(backups) == []


# --- Consistency with live connections ---


def test_a_wal_database_with_open_readers_and_writers_backs_up_consistently(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    path = data / "archive" / "main.sqlite3"
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")  # committed rows stay in the WAL
    writer.execute("INSERT INTO messages (text) SELECT 'committed' FROM messages")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    assert len(reader.execute("SELECT * FROM messages").fetchall()) == 2  # a reader holding a snapshot
    pending = sqlite3.connect(path, isolation_level=None)
    pending.execute("BEGIN IMMEDIATE")
    pending.execute("INSERT INTO messages (text) SELECT 'uncommitted' FROM messages LIMIT 1")
    try:
        run_backup(data, backups, now=NOW)
        copy = backups / "2026-11-14" / "archive" / "main.sqlite3"
        assert check_database(copy) == "ok"
        assert sorted(t for (t,) in _rows(copy, "SELECT text FROM messages")) == ["committed", "hello from main"]
        # The backup held no lock: the pending writer still commits.
        pending.execute("COMMIT")
    finally:
        for db in (reader, pending, writer):
            db.close()


# --- Retention ---


def test_prune_keeps_seven_days_and_four_weeks_out_of_forty_days(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    today = date(2026, 11, 14)  # a Saturday
    for n in range(40):
        (backups / (today - timedelta(days=n)).isoformat()).mkdir()
    (backups / "2026-11-13.partial").mkdir()
    (backups / "notes.txt").write_text("not a backup")
    (backups / "lost+found").mkdir()
    prune(backups, datetime(2026, 11, 14, 4, 30))
    kept = _names(backups)
    daily = [(today - timedelta(days=n)).isoformat() for n in range(7)]  # 11-08 .. 11-14
    # Before those: the newest of ISO weeks 45 (11-02..11-08, after 11-08 left) ... 42.
    weekly = ["2026-11-07", "2026-11-01", "2026-10-25", "2026-10-18"]
    assert kept == sorted(daily + weekly + ["lost+found", "notes.txt"])


def test_prune_keeps_a_backup_dated_in_the_future(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    for name in ("2026-12-01", "2026-11-14"):
        (backups / name).mkdir()
    prune(backups, datetime(2026, 11, 14))
    assert _names(backups) == ["2026-11-14", "2026-12-01"]


def test_dated_directories_newest_first(tmp_path: Path) -> None:
    for name in ("2026-11-12", "2026-11-14", "2026-11-13.partial", "2026-99-99"):
        (tmp_path / name).mkdir()
    assert [p.name for _, p in dated_directories(tmp_path)] == ["2026-11-14", "2026-11-12"]
    assert dated_directories(tmp_path / "missing") == []


def test_the_command_line_backs_up_now(tmp_path: Path, monkeypatch, capsys) -> None:
    data, backups = _instance(tmp_path)
    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUB_BACKUP_DIR", str(backups))
    with pytest.raises(SystemExit) as exit_:
        backup_module.main()
    assert exit_.value.code == 0
    printed = Path(capsys.readouterr().out.strip())
    assert printed.parent == backups and (printed / "claub.sqlite3").exists()
    monkeypatch.delenv("CLAUB_BACKUP_DIR")
    with pytest.raises(SystemExit, match="backups are off"):
        backup_module.main()


# --- One backup at a time ---


def test_a_second_backup_while_one_runs_is_refused_and_touches_nothing(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    run_backup(data, backups, now=NOW)
    before = sorted(p.relative_to(backups) for p in backups.rglob("*"))
    with backup_module._locked(backups):  # the other runner
        with pytest.raises(backup_module.BackupBusy, match="another backup is running"):
            run_backup(data, backups, now=NOW + timedelta(hours=1))
        with pytest.raises(backup_module.BackupBusy):
            prune(backups, NOW)
    assert sorted(p.relative_to(backups) for p in backups.rglob("*")) == before


def test_the_partial_is_named_for_its_process_and_stale_ones_go_under_the_lock(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    seen = []
    real = backup_module._replace

    def watch(partial, final):
        seen.append(partial.name)
        real(partial, final)

    (backups / "2026-11-13.partial-99999").mkdir()  # left by a run that crashed
    (backups / "2026-11-13.partial").mkdir()
    with patch.object(backup_module, "_replace", watch):
        run_backup(data, backups, now=NOW)
    assert seen == [f"2026-11-14.partial-{os.getpid()}"]
    assert _names(backups) == ["2026-11-14"]


def test_the_command_line_exits_2_while_another_backup_runs(tmp_path: Path, monkeypatch, capsys) -> None:
    data, backups = _instance(tmp_path)
    monkeypatch.setenv("CLAUB_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUB_BACKUP_DIR", str(backups))
    with backup_module._locked(backups):
        with pytest.raises(SystemExit) as exit_:
            backup_module.main()
    assert exit_.value.code == 2
    assert "another backup is running" in capsys.readouterr().err


# --- Never losing the last good copy ---


def test_prune_keeps_the_newest_backup_without_unchecked_files(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    today = date(2026, 11, 14)
    for n in range(40):
        day = backups / (today - timedelta(days=n)).isoformat()
        (day / "archive").mkdir(parents=True)
        if n < 30:  # the last 30 days all hold a damaged copy
            (day / "archive" / "main.sqlite3.unchecked").write_bytes(b"x")
    prune(backups, datetime(2026, 11, 14, 4, 30))
    assert (today - timedelta(days=30)).isoformat() in _names(backups)


def test_a_backup_with_fewer_databases_skips_pruning(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    for n in range(1, 40):
        old = backups / (NOW.date() - timedelta(days=n)).isoformat()
        (old / "archive").mkdir(parents=True)
        (old / "claub.sqlite3").write_bytes(b"x")
        for name in ("a", "b", "c", "d"):
            (old / "archive" / f"{name}.sqlite3").write_bytes(b"x")
    result = run_backup(data, backups, now=NOW)  # 4 databases against 5
    assert result.warning and "4 databases, the one before it 5" in result.warning
    assert len(_names(backups)) == 40, "nothing was pruned"


def test_a_backup_that_finds_no_databases_skips_pruning(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    for n in range(1, 20):
        (backups / (NOW.date() - timedelta(days=n)).isoformat()).mkdir()
    for db in data.rglob("*.sqlite3"):
        db.unlink()
    result = run_backup(data, backups, now=NOW)
    assert result.warning and "no databases" in result.warning
    assert len(_names(backups)) == 20


def test_a_suspect_backup_never_replaces_a_fuller_one_from_the_same_day(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    run_backup(data, backups, now=NOW)
    (data / "archive" / "bookworm.sqlite3").unlink()
    result = run_backup(data, backups, now=NOW + timedelta(hours=1))
    assert result.warning and result.path.name.startswith("2026-11-14.suspect-")
    assert database_count(backups / "2026-11-14") == 4
    assert database_count(result.path) == 3


# --- Durability ---


def test_every_file_and_directory_is_fsynced_before_and_after_the_rename(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    events = []
    real_replace = backup_module._replace
    with patch.object(backup_module, "_fsync_file", lambda p: events.append(("file", p.name))), \
         patch.object(backup_module, "_fsync_dir", lambda p: events.append(("dir", p.name))), \
         patch.object(backup_module, "_replace", lambda a, b: (events.append(("rename", b.name)), real_replace(a, b))):
        run_backup(data, backups, now=NOW)
    files = {name for kind, name in events if kind == "file"}
    assert files == {"app.sqlite3", "main.sqlite3", "bookworm.sqlite3", "claub.sqlite3"}
    rename = events.index(("rename", "2026-11-14"))
    partial = f"2026-11-14.partial-{os.getpid()}"
    assert ("dir", "archive") in events[:rename] and ("dir", partial) in events[:rename]
    assert events[:rename].index(("dir", "archive")) < events[:rename].index(("dir", partial))
    assert events[rename + 1:] == [("dir", "backups")]


# --- The migration to claub.sqlite3 ---


def test_the_old_files_a_migration_kept_are_not_backed_up(tmp_path: Path) -> None:
    data, backups = _instance(tmp_path)
    result = run_backup(data, backups, now=NOW)
    assert not any("legacy" in p.as_posix() for p in result.path.rglob("*"))
    assert not list(result.path.glob("*.json"))
