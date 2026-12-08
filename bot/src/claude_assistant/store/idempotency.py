"""Kept answers: what a request did, by key, so its retry gets the same answer (``idempotency``, schema 3).

Routing keeps its decision here (``route:<client_id>``, for as long as
its message: a retry is answered from it); task 14's ``Idempotency-Key``
keeps whole responses (``key:<key>``) for a day: older ones are ignored
and swept (``prune``).
"""
from __future__ import annotations

import json
import time
from typing import Any

from claude_assistant.store.db import Database


class Idempotency:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, key: str, *, max_age_s: float | None = None) -> tuple[str, int, Any] | None:
        """(path, status, body) kept for *key* (with *max_age_s*, no older than that), or None."""
        row = self._db.one("SELECT path, status, body, at FROM idempotency WHERE key=?", (key,))
        if row is None or (max_age_s is not None and row["at"] < time.time() - max_age_s):
            return None
        return row["path"], int(row["status"]), json.loads(row["body"])

    def prune(self, prefix: str, max_age_s: float) -> int:
        """Delete the rows under *prefix* older than *max_age_s*; how many."""
        return self._db.execute("DELETE FROM idempotency WHERE key LIKE ? AND at < ?",
                                (prefix + "%", time.time() - max_age_s)).rowcount

    def put(self, key: str, path: str, status: int, body: Any) -> None:
        self._db.execute(
            "INSERT INTO idempotency(key, path, status, body, at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET path=excluded.path, status=excluded.status, body=excluded.body,"
            " at=excluded.at",
            (key, path, status, json.dumps(body), time.time()))
