"""The instance database: one connection, its pragmas, migrations and transactions.

One ``Database`` owns the only connection to ``data/claub.sqlite3`` and is
both the writer and the reader (the volumes are tiny). Every statement runs
under one re-entrant lock, so a ``transaction()`` is never interleaved with
another caller's statements, whichever thread they come from.

Durability: WAL, ``synchronous=FULL``, foreign keys on, ``busy_timeout``
for the rare outside reader (backups, integrity checks).

A commit listener (``set_commit_listener``) is told after every write that
reached the file: each outermost ``transaction()`` that commits, and each
write run outside one. The app's event sockets use it to read the feed
without waiting for their poll.
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from claude_assistant.store.crypto import PrivacyGuard, PrivateCipher
from claude_assistant.store.schema import BASE_VERSION, MIGRATIONS, SCHEMA

log = logging.getLogger(__name__)

BUSY_TIMEOUT_MS = 5000


class SchemaTooNew(RuntimeError):
    """The database was written by a newer Claub than this one."""


class SchemaTooOld(RuntimeError):
    """The database is older than this caller may open: it needs a migration only the bot runs, or predates the base schema."""


class Database:
    """The connection, guarded by a lock; statements run in autocommit unless in ``transaction()``."""

    def __init__(
        self, path: Path, migrations: Sequence[str] = MIGRATIONS, *, migrate: bool = True,
        cipher: PrivateCipher | None = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self._on_commit: Callable[[], None] | None = None
        self.privacy = PrivacyGuard(self, cipher=cipher)
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            mode = self._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                raise sqlite3.OperationalError(f"could not switch {self.path} to WAL (got {mode})")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            if not migrate and self.schema_version < BASE_VERSION + len(migrations):
                raise SchemaTooOld(
                    f"{self.path} is at schema version {self.schema_version}; this Claub needs "
                    f"{BASE_VERSION + len(migrations)}: start the bot on this image first"
                )
            self._migrate(migrations)
        except BaseException:
            self._conn.close()
            raise

    # --- Schema ---

    @property
    def schema_version(self) -> int:
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            if not exists:
                return 0
            row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            return int(row[0]) if row else 0

    def _migrate(self, migrations: Sequence[str]) -> None:
        """Create a new database at the base schema, then apply every migration past the stored version.

        Each step runs in its own transaction. Foreign keys are off while
        they run (a table rebuild must not cascade into the tables that
        reference it) and checked before each commit.
        """
        with self._lock:
            current, latest = self.schema_version, BASE_VERSION + len(migrations)
            if current > latest:
                raise SchemaTooNew(f"{self.path} is at schema version {current}; this Claub knows {latest}")
            if 0 < current < BASE_VERSION:
                raise SchemaTooOld(
                    f"{self.path} is at schema version {current}, older than the base schema ({BASE_VERSION}) "
                    "this Claub starts from"
                )
            if current == latest:
                return
            steps = [(BASE_VERSION, SCHEMA)] if current == 0 else []
            steps += [(BASE_VERSION + n + 1, script) for n, script in enumerate(migrations)
                      if BASE_VERSION + n + 1 > current]
            self._conn.execute("PRAGMA foreign_keys=OFF")
            try:
                for version, script in steps:
                    # executescript commits any open transaction first, so the
                    # BEGIN is part of the script; the COMMIT follows the checks.
                    try:
                        self._conn.executescript(
                            "BEGIN IMMEDIATE;\n" + script
                            + f"\nINSERT INTO meta(key, value) VALUES ('schema_version', '{version}')"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value;"
                        )
                        broken = self._conn.execute("PRAGMA foreign_key_check").fetchall()
                        if broken:
                            raise sqlite3.IntegrityError(
                                f"migration to version {version} breaks {len(broken)} foreign key(s): {broken[:5]}")
                        self._conn.execute("COMMIT")
                    except BaseException:
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK")
                        raise
                    log.info("%s is at schema version %d", self.path.name, version)
            finally:
                self._conn.execute("PRAGMA foreign_keys=ON")

    # --- Statements ---

    @contextlib.contextmanager
    def transaction(self) -> Iterator[Database]:
        """Run the block's statements as one transaction (``BEGIN IMMEDIATE``).

        Nested calls join the outermost transaction. An exception rolls the
        whole of it back and propagates.
        """
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield self
                finally:
                    self._depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield self
            except BaseException:
                self._depth = 0
                self._rollback()
                raise
            self._depth = 0
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                self._rollback()  # never leave it open for the next BEGIN or statement to join
                raise
            self._committed()

    def set_commit_listener(self, listener: Callable[[], None] | None) -> None:
        """Call *listener* after each outermost commit and each write outside a transaction (None: stop).

        It runs on the writer's thread, possibly still holding the
        database's lock; it must be quick, must not use the database, and
        should not raise (an exception is logged and dropped).
        """
        self._on_commit = listener

    def _committed(self) -> None:
        listener = self._on_commit
        if listener is None:
            return
        try:
            listener()
        except Exception:
            log.exception("The commit listener failed")

    def _rollback(self) -> None:
        """Roll back what is still open; SQLite may already have (a full disk), and its error is the one to keep."""
        if self._conn.in_transaction:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            if self._depth:
                return self._conn.execute(sql, params)
            before = self._conn.total_changes
            cursor = self._conn.execute(sql, params)
            wrote = self._conn.total_changes != before
        if wrote:
            self._committed()
        return cursor

    def one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # --- Sequence ---

    def next_seq(self, kind: str, ref: str | None = None, *, at: float | None = None) -> int:
        """Draw the next number of the one change sequence (*kind*, *ref* and *at* name what it numbers).

        The row is deleted as soon as it is drawn, as a stamp's is (``schema``): nothing reads it, and
        ``sqlite_sequence`` keeps the count. Both happen in one transaction (the caller's, when in one).
        """
        with self.transaction():
            seq = int(self._conn.execute(
                "INSERT INTO changes(kind, ref, at) VALUES (?, ?, ?)",
                (kind, ref, time.time() if at is None else at),
            ).lastrowid)
            self._conn.execute("DELETE FROM changes WHERE seq = ?", (seq,))
        return seq

    def last_seq(self) -> int:
        """The highest sequence number drawn so far (0 when none was)."""
        row = self.one("SELECT seq FROM sqlite_sequence WHERE name='changes'")
        return int(row[0]) if row else 0

    def vacuum(self) -> None:
        """Rewrite the database file and truncate the WAL so freed plaintext pages do not linger on disk."""
        with self._lock:
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        with self._lock:
            self.privacy.close()
            self._conn.close()
