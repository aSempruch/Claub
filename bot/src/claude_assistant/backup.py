"""Daily backups of an instance's ``data/`` state.

``run_backup`` writes ``<backup_dir>/<YYYY-MM-DD>/``: every ``*.sqlite3``
under ``data/`` (``claub.sqlite3``, and any an MCP keeps there) as a
``VACUUM INTO`` copy at the same relative path (nothing under
``data/legacy-*`` or ``data/move-*``, what the 2026-11 migrations left, or ``data/pages``). It is built as
``<YYYY-MM-DD>.partial-<pid>/``, every file and directory fsynced, and
renamed into place only when complete, so a failure (a missing or
unwritable directory, a full disk, a crash) never leaves a partial backup
under a dated name. A database that fails ``quick_check`` is copied byte for
byte as ``<name>.unchecked`` instead, and named in the result.

One backup runs at a time per backup directory: ``run_backup`` holds an
exclusive ``flock`` on ``<backup_dir>/.lock`` throughout, and a second one
raises ``BackupBusy`` at once (the bot's own run and
``python -m claude_assistant.backup`` may meet).

``prune`` then keeps the 7 newest daily directories, the newest of each of
the 4 ISO weeks before them, and always the newest backup with no
``.unchecked`` file. It is skipped, and the result carries a warning, when
the new backup holds no databases or fewer than the one before it, so a
broken run never thins out the good copies; so is one without a checked
``claub.sqlite3``.

Restoring: stop the instance, copy a dated directory's files over
``data/`` (keeping their relative paths), start it.

Everything here blocks; ``DailyBackup`` runs it in a thread. ``VACUUM INTO``
reads through a read-only connection in one read transaction, so writers
of a WAL database are never blocked and the copy is a consistent snapshot.
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from claude_assistant.integrity import check_database

log = logging.getLogger(__name__)

# The instance database (store.DB_NAME).
STORE_DB = "claub.sqlite3"
# Never backed up: what the 2026-11 migrations left in data/ (the old state files, the move's reports), and
# hosted pages' files, which agents wrote (a .sqlite3 in a page is not the instance's; the source is in the
# workspace).
LEFTOVER_GLOBS = ("legacy-*", "move-*", "pages")
KEEP_DAILY = 7
KEEP_WEEKLY = 4
LOCK_NAME = ".lock"
_DATED = re.compile(r"\d{4}-\d{2}-\d{2}")
# Leftovers of an interrupted run: a backup being written, or the one it replaced.
# Only removed under the lock, when no run can be writing them.
_STALE = re.compile(r"\d{4}-\d{2}-\d{2}\.(partial(-\d+)?|replaced)")


class BackupBusy(RuntimeError):
    """Another backup holds the backup directory's lock."""


@dataclass
class Backup:
    path: Path
    # Databases that failed quick_check, copied byte for byte (relative paths).
    unchecked: list[str] = field(default_factory=list)
    # Why pruning was skipped, when it was.
    warning: str | None = None


@contextlib.contextmanager
def _locked(backup_dir: Path) -> Iterator[None]:
    fd = os.open(backup_dir / LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupBusy(f"another backup is running in {backup_dir}") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def database_count(backup: Path) -> int:
    """Databases in a backup directory, checked or not."""
    return sum(1 for _ in backup.rglob("*.sqlite3")) + sum(1 for _ in backup.rglob("*.sqlite3.unchecked"))


def run_backup(data_dir: Path, backup_dir: Path, *, now: datetime) -> Backup:
    """Back up *data_dir* into ``backup_dir/<date of now>/``, replacing one already there, then prune.

    *backup_dir* must exist: it is the instance's backup mount, and a backup
    written into the container instead would be lost with it. ``BackupBusy``
    when another backup is running there.
    """
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"backup directory {backup_dir} does not exist")
    with _locked(backup_dir):
        previous = dated_directories(backup_dir)
        before = database_count(previous[0][1]) if previous else 0
        result = _write(data_dir, backup_dir, now, before)
        if result.warning:
            log.error("Backup %s: %s", result.path, result.warning)
        else:
            _prune(backup_dir, now)
    return result


def _suspect(count: int, before: int) -> str | None:
    if count == 0:
        return "the backup found no databases; old backups were not pruned"
    if count < before:
        return f"the backup has {count} databases, the one before it {before}; old backups were not pruned"
    return None


def _write(data_dir: Path, backup_dir: Path, now: datetime, before: int) -> Backup:
    """Write the backup; one with fewer databases than *before* never replaces today's."""
    day = now.strftime("%Y-%m-%d")
    final = backup_dir / day
    partial = backup_dir / f"{day}.partial-{os.getpid()}"
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir()
    try:
        result = Backup(final)
        directories = {partial}
        legacy = [d for glob in LEFTOVER_GLOBS for d in data_dir.glob(glob)]
        for db in sorted(data_dir.rglob("*.sqlite3")):
            if db.is_relative_to(backup_dir) or not db.is_file() or any(db.is_relative_to(d) for d in legacy):
                continue
            rel = db.relative_to(data_dir)
            target = partial / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            directories.update(p for p in target.parents if p.is_relative_to(partial))
            check = check_database(db)
            if check == "ok":
                _vacuum_into(db, target)
            else:
                log.error("Backup: %s fails quick_check (%s); copied unchecked", rel, check)
                target = target.with_name(target.name + ".unchecked")
                shutil.copyfile(db, target)
                result.unchecked.append(str(rel))
            target.chmod(db.stat().st_mode & 0o777)  # a private database (``passwords``) stays private
            _fsync_file(target)
        # Deepest first, so each directory's entries are durable before its parent's.
        for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            _fsync_dir(directory)
        result.warning = _suspect(database_count(partial), before)
        if result.warning is None and (data_dir / STORE_DB).exists() and not (partial / STORE_DB).exists():
            result.warning = f"the backup has no checked {STORE_DB}; old backups were not pruned"
        if result.warning and final.exists():
            # Today's earlier backup holds more: keep it, and this one beside it (never pruned).
            result.path = backup_dir / f"{day}.suspect-{now:%H%M%S}-{os.getpid()}"
            partial.rename(result.path)
        else:
            _replace(partial, final)
        _fsync_dir(backup_dir)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return result


def _vacuum_into(source: Path, target: Path) -> None:
    db = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        db.execute("VACUUM INTO ?", (str(target),))
    finally:
        db.close()


def _replace(partial: Path, final: Path) -> None:
    """Move *partial* to *final*; an existing *final* is moved aside first and removed after."""
    old = final.with_name(final.name + ".replaced")
    if final.exists():
        shutil.rmtree(old, ignore_errors=True)
        final.rename(old)
    partial.rename(final)
    shutil.rmtree(old, ignore_errors=True)


def dated_directories(backup_dir: Path) -> list[tuple[date, Path]]:
    """The complete backups in *backup_dir*, newest first."""
    found = []
    try:
        entries = list(backup_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not (_DATED.fullmatch(entry.name) and entry.is_dir()):
            continue
        try:
            found.append((date.fromisoformat(entry.name), entry))
        except ValueError:
            continue
    return sorted(found, reverse=True)


def prune(backup_dir: Path, now: datetime) -> list[Path]:
    """``_prune`` under the backup directory's lock (``BackupBusy`` while a backup runs)."""
    with _locked(backup_dir):
        return _prune(backup_dir, now)


def _prune(backup_dir: Path, now: datetime) -> list[Path]:
    """Keep the ``KEEP_DAILY`` newest backups, the newest of each of the ``KEEP_WEEKLY``
    ISO weeks before them, and the newest backup with no ``.unchecked`` file; remove
    the rest and any stale ``.partial``. Returns what was removed. Called under the lock.

    Only dated directories and stale leftovers are touched. *now* is when the
    run started; a backup dated after it (a clock that went back) is kept.
    """
    backups = dated_directories(backup_dir)
    future = [path for day, path in backups if day > now.date()]
    dated = [(day, path) for day, path in backups if day <= now.date()]
    keep = {path for _, path in dated[:KEEP_DAILY]} | set(future)
    weeks: list[tuple[int, int]] = []
    for day, path in dated[KEEP_DAILY:]:
        week = day.isocalendar()[:2]
        if week in weeks:
            continue
        if len(weeks) == KEEP_WEEKLY:
            break
        weeks.append(week)
        keep.add(path)
    good = next((path for _, path in dated if not any(path.rglob("*.unchecked"))), None)
    if good is not None:
        keep.add(good)
    removed = [path for _, path in dated if path not in keep]
    removed += [p for p in backup_dir.iterdir() if _STALE.fullmatch(p.name) and p.is_dir()]
    for path in removed:
        shutil.rmtree(path, ignore_errors=True)
    return removed


def main() -> None:
    """``python -m claude_assistant.backup``: one backup now, as the running bot would make it.

    Uses ``$CLAUB_HOME/data`` (default ``/claub/data``) and ``$CLAUB_BACKUP_DIR``.
    Exits 0 when done, 1 when a database was copied unchecked or pruning was
    skipped, 2 when another backup is running.
    """
    import sys

    target = os.environ.get("CLAUB_BACKUP_DIR", "").strip()
    if not target:
        sys.exit("CLAUB_BACKUP_DIR is not set: backups are off")
    data = Path(os.environ.get("CLAUB_HOME", "/claub")) / "data"
    try:
        result = run_backup(data, Path(target), now=datetime.now().astimezone())
    except BackupBusy as exc:
        print(f"{exc}; try again when it has finished", file=sys.stderr)
        sys.exit(2)
    print(result.path)
    for rel in result.unchecked:
        print(f"unchecked (failed quick_check): {rel}", file=sys.stderr)
    if result.warning:
        print(f"warning: {result.warning}", file=sys.stderr)
    sys.exit(1 if result.unchecked or result.warning else 0)


if __name__ == "__main__":
    main()
