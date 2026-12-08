"""Hosted pages (schema 5): an agent's published HTML page, one row per page.

``agent`` is the top-level topic's id, ``source`` the real path it was
published from (unique with ``agent``: publishing the same path again
replaces that page's files and keeps its id), ``conversation`` the one
that published it last. The files are in ``data/pages/<id>/``
(``claude_assistant.pages``). Not in the change feed: no client lists pages.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from claude_assistant.store.db import Database


@dataclass(frozen=True)
class Page:
    id: str
    agent: str
    source: str
    title: str
    conversation: str | None
    version: int
    bytes: int
    created_at: float
    updated_at: float


def _page(row: sqlite3.Row) -> Page:
    return Page(**{key: row[key] for key in row.keys()})


class Pages:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, page_id: str) -> Page | None:
        row = self._db.one("SELECT * FROM pages WHERE id=?", (page_id,))
        return _page(row) if row else None

    def by_source(self, agent: str, source: str) -> Page | None:
        row = self._db.one("SELECT * FROM pages WHERE agent=? AND source=?", (agent, source))
        return _page(row) if row else None

    def total_bytes(self, *, excluding: str | None = None) -> int:
        """The size of every page's current files together, leaving out *excluding*."""
        row = self._db.one("SELECT coalesce(sum(bytes), 0) FROM pages WHERE id IS NOT ?", (excluding,))
        return int(row[0])

    def versions(self) -> dict[str, int]:
        """Every page's current version, by id."""
        return {r["id"]: int(r["version"]) for r in self._db.all("SELECT id, version FROM pages")}

    def put(self, page_id: str, agent: str, source: str, *, title: str, conversation: str, size: int) -> Page:
        """Record a publish of *page_id*: a new row at version 1, or the next version of the existing one."""
        now = time.time()
        with self._db.transaction():
            self._db.execute(
                "INSERT INTO pages(id, agent, source, title, conversation, version, bytes, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET title=excluded.title, conversation=excluded.conversation,"
                " version=version + 1, bytes=excluded.bytes, updated_at=excluded.updated_at",
                (page_id, agent, source, title, conversation, size, now, now))
        page = self.get(page_id)
        assert page is not None
        return page
