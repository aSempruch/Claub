"""The index of each topic's memory notes: ``memory/**/*.md`` split into sections.

It is only an index of files the agent owns, kept by ``(topic_id, path)``
with each file's mtime and size, so ``sync`` re-reads just the files that
changed (and the first ``sync`` on a new database reads them all). Paths are
relative to the topic's workspace, e.g. ``memory/profile.md``.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from claude_assistant.store.db import Database

MAX_NOTE_FILE_BYTES = 1_000_000
MAX_SECTION_CHARS = 2000


@dataclass(frozen=True)
class NoteHit:
    path: str
    heading: str
    snippet: str
    # The topic whose notes these are (its folder holds ``path``).
    topic_id: str | None = None
    topic: str | None = None
    # The whole section, for a note shown from another topic.
    text: str = ""


def sections(text: str) -> list[tuple[str, str]]:
    """Split Markdown into (heading, body) sections, long ones by paragraph."""
    found: list[tuple[str, list[str]]] = [("", [])]
    for line in text.splitlines():
        heading = re.match(r"^#{1,6}\s+(.*\S)\s*$", line)
        if heading:
            found.append((heading.group(1), []))
        else:
            found[-1][1].append(line)
    out: list[tuple[str, str]] = []
    for heading, lines in found:
        body = "\n".join(lines).strip()
        if not body and not heading:
            continue
        chunk = ""
        for paragraph in re.split(r"\n\s*\n", body) or [""]:
            if chunk and len(chunk) + len(paragraph) > MAX_SECTION_CHARS:
                out.append((heading, chunk))
                chunk = ""
            chunk = f"{chunk}\n\n{paragraph}" if chunk else paragraph
        out.append((heading, chunk))
    return out


class Notes:
    def __init__(self, db: Database) -> None:
        self._db = db

    def sync(self, topic_id: str, workspace: Path) -> None:
        """Re-index the workspace's ``memory/**/*.md`` files that changed, appeared or went away.

        Symlinks and files over ``MAX_NOTE_FILE_BYTES`` are skipped.
        """
        root = workspace / "memory"
        seen: dict[str, tuple[int, int]] = {}
        if root.is_dir() and not root.is_symlink():
            for path in root.rglob("*.md"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size <= MAX_NOTE_FILE_BYTES:
                    seen[path.relative_to(workspace).as_posix()] = (stat.st_mtime_ns, stat.st_size)
        known = {
            r["path"]: (r["mtime_ns"], r["size"])
            for r in self._db.all("SELECT * FROM note_files WHERE topic_id=?", (topic_id,))
        }
        changed = [p for p, sig in seen.items() if known.get(p) != sig]
        gone = [p for p in known if p not in seen]
        if not changed and not gone:
            return
        texts: dict[str, str] = {}
        for rel in changed:
            try:
                texts[rel] = (workspace / rel).read_text(errors="replace")
            except OSError:
                continue
        p = self._db.privacy
        priv = p.is_private_topic(topic_id)
        with self._db.transaction():
            for rel in gone + changed:
                self._db.execute("DELETE FROM notes WHERE topic_id=? AND path=?", (topic_id, rel))
                self._db.execute("DELETE FROM note_files WHERE topic_id=? AND path=?", (topic_id, rel))
            for rel, text in texts.items():
                for heading, body in sections(text):
                    self._db.execute(
                        "INSERT INTO notes(topic_id, path, heading, text) VALUES (?, ?, ?, ?)",
                        (topic_id, rel, p.encrypt(priv, heading), p.encrypt(priv, body)),
                    )
                self._db.execute(
                    "INSERT INTO note_files(topic_id, path, mtime_ns, size) VALUES (?, ?, ?, ?)",
                    (topic_id, rel, *seen[rel]),
                )
        if priv:
            p.search_index.invalidate_notes()

    def search(
        self, topic_id: str | None, expression: str, limit: int = 3, *, rank: Sequence[str] = (),
        topic_ids: Sequence[str] | None = None,
    ) -> list[NoteHit]:
        """Sections of the topic's notes (or every topic's) matching the FTS5 *expression*.

        *rank*'s topics first, in its order, then open topics before closed
        ones; within that, headings weighted double.
        """
        from claude_assistant.store.messages import rank_order  # noqa: PLC0415

        if topic_id is not None:
            topic_ids = [topic_id]
        where, params = ["notes_fts MATCH ?"], [expression]
        if topic_ids is not None:
            where.append(f"n.topic_id IN ({','.join('?' * len(topic_ids)) or 'NULL'})")
            params.extend(topic_ids)
        rows = self._db.all(
            "SELECT n.path, n.heading, n.topic_id, n.text, t.title, t.state AS _topic_state,"
            " snippet(notes_fts, 1, '«', '»', ' … ', 24) AS snippet, bm25(notes_fts, 2.0, 1.0) AS _score "
            "FROM notes_fts JOIN notes n ON n.id = notes_fts.rowid JOIN topics t ON t.id = n.topic_id "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY {rank_order('n.topic_id', rank)}, t.state = 'closed', bm25(notes_fts, 2.0, 1.0) LIMIT ?",
            (*params, *rank, limit),
        )
        p = self._db.privacy
        priv_ids = p.private_topic_ids()
        want_private = bool(priv_ids) and (topic_ids is None or any(tid in priv_ids for tid in topic_ids))
        if not want_private:
            return [NoteHit(r["path"], p.decrypt(r["heading"]), r["snippet"], r["topic_id"],
                            p.decrypt(r["title"]), p.decrypt(r["text"])) for r in rows]
        with self._db._lock:
            p.search_index.ensure_notes(self._db, p)
            priv_matches = p.search_index.search_notes(expression, max(limit * 4, 50))
        if not priv_matches:
            return [NoteHit(r["path"], p.decrypt(r["heading"]), r["snippet"], r["topic_id"],
                            p.decrypt(r["title"]), p.decrypt(r["text"])) for r in rows]
        priv_by_id = {nid: (snip, score) for nid, snip, score in priv_matches}
        priv_where, priv_params = [f"n.id IN ({','.join('?' * len(priv_by_id))})"], list(priv_by_id)
        if topic_ids is not None:
            priv_where.append(f"n.topic_id IN ({','.join('?' * len(topic_ids)) or 'NULL'})")
            priv_params.extend(topic_ids)
        priv_rows = self._db.all(
            "SELECT n.id, n.path, n.heading, n.topic_id, n.text, t.title, t.state AS _topic_state "
            "FROM notes n JOIN topics t ON t.id = n.topic_id "
            f"WHERE {' AND '.join(priv_where)}",
            priv_params,
        )
        rank_pos = {tid: i for i, tid in enumerate(rank)}
        combined: list[tuple[tuple[int, bool, float], NoteHit]] = []
        for r in rows:
            key = (rank_pos.get(r["topic_id"], len(rank)), r["_topic_state"] == "closed", float(r["_score"]))
            combined.append((key, NoteHit(r["path"], p.decrypt(r["heading"]), r["snippet"], r["topic_id"],
                                          p.decrypt(r["title"]), p.decrypt(r["text"]))))
        for r in priv_rows:
            snip, score = priv_by_id[r["id"]]
            key = (rank_pos.get(r["topic_id"], len(rank)), r["_topic_state"] == "closed", score)
            combined.append((key, NoteHit(r["path"], p.decrypt(r["heading"]), snip, r["topic_id"],
                                          p.decrypt(r["title"]), p.decrypt(r["text"]))))
        combined.sort(key=lambda item: item[0])
        return [hit for _, hit in combined[:limit]]

    def paths(self, topic_id: str) -> list[str]:
        return [r["path"] for r in self._db.all(
            "SELECT path FROM note_files WHERE topic_id=? ORDER BY path", (topic_id,),
        )]
