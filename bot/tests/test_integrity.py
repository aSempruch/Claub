import sqlite3
from pathlib import Path

from claude_assistant.store import Store
from claude_assistant.integrity import check_database, check_databases, claub_databases, summary
from tests.fakes import damage_archive


def _wal_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(100)])
    db.commit()
    db.close()


def test_a_good_wal_database_is_ok_and_left_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "main.sqlite3"
    _wal_db(path)
    before = path.read_bytes()
    assert check_database(path) == "ok"
    assert path.read_bytes() == before


def test_an_open_store_is_ok(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "claub.sqlite3")
    store.next_seq("x")
    try:
        assert check_database(tmp_path / "claub.sqlite3") == "ok"
    finally:
        store.close()


def test_a_file_that_is_not_a_database_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "main.sqlite3"
    path.write_bytes(b"this is not sqlite" * 200)
    assert "not a database" in check_database(path)


def test_a_damaged_page_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "main.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t (x TEXT)")
    db.execute("CREATE INDEX ix ON t (x)")
    db.executemany("INSERT INTO t VALUES (?)", [(f"row {i} " * 20,) for i in range(500)])
    db.commit()
    db.close()
    data = bytearray(path.read_bytes())
    page = 4096
    for offset in range(3 * page + 100, 3 * page + 600):  # scribble inside a b-tree page
        data[offset] = 0xFF
    path.write_bytes(bytes(data))
    assert check_database(path) != "ok"


def test_a_missing_or_unreadable_file_is_an_error_not_an_exception(tmp_path: Path) -> None:
    assert check_database(tmp_path / "missing.sqlite3").startswith("cannot open")
    assert not (tmp_path / "missing.sqlite3").exists()  # read-only: nothing is created
    assert check_database(tmp_path) != "ok"  # a directory


def test_check_databases_and_summary(tmp_path: Path) -> None:
    good, bad = tmp_path / "a.sqlite3", tmp_path / "b.sqlite3"
    _wal_db(good)
    bad.write_bytes(b"x" * 4096)
    results = check_databases([good, bad])
    assert list(results) == [good, bad]
    assert results[good] == "ok"
    assert summary(results).startswith("b.sqlite3: ")
    assert summary({good: "ok"}) is None


def test_claub_databases_lists_the_store(tmp_path: Path) -> None:
    (tmp_path / "archive").mkdir()
    _wal_db(tmp_path / "archive" / "main.sqlite3")  # old per-agent archives are no longer read
    assert claub_databases(tmp_path) == []
    _wal_db(tmp_path / "app.sqlite3")  # nor is the app's old file
    assert claub_databases(tmp_path) == []
    _wal_db(tmp_path / "claub.sqlite3")
    assert [p.name for p in claub_databases(tmp_path)] == ["claub.sqlite3"]
    assert claub_databases(tmp_path / "nowhere") == []


def test_a_damaged_archive_fails_the_check_on_one_line(tmp_path: Path) -> None:
    path = tmp_path / "main.sqlite3"
    damage_archive(path)
    result = check_database(path)
    assert result != "ok" and "\n" not in result
