"""Ephemeral conversations (protocol 2.32, schema 21).

A conversation made in a topic whose ``ephemeral`` setting is on is ephemeral: the apps leave it out of
Recent, and a day after it went quiet (``store.conversations.EPHEMERAL_S``) the v2 sweep deletes it with
everything Claub recorded of it and the Claude Code transcripts of its sessions, unless the user kept it
(``PATCH /conversations/{id}`` ``ephemeral: false``). One still doing something waits (``Conversations.expired``).

Transcripts are removed only for local Claude sessions: a machine topic's live on its machine, and other
backends keep their own (they stay where they are).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from collections.abc import Iterable
from pathlib import Path

log = logging.getLogger(__name__)

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+\Z")


def claude_projects() -> Path:
    """Where the local Claude CLI keeps its transcripts, one folder per start directory."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def remove_transcripts(sessions: Iterable[tuple[str, str | None, str]], projects: Path) -> int:
    """Remove each Claude session's transcript (``<project>/<id>.jsonl``) and its folder of subagent
    transcripts and tool results (``<project>/<id>/``), in any project folder; returns how many paths went."""
    removed = 0
    for session_id, _cwd, backend in sessions:
        if backend != "claude" or not _SESSION_ID.fullmatch(session_id or ""):
            continue
        for path in projects.glob(f"*/{session_id}.jsonl"):
            path.unlink(missing_ok=True)
            removed += 1
        for path in projects.glob(f"*/{session_id}"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
    return removed


async def expire(store, runtime, projects: Path | None = None) -> list[str]:
    """Delete the ephemeral conversations that are due; returns their ids. One whose process is still in a
    turn is left for the next sweep."""
    projects = projects or claude_projects()
    deleted: list[str] = []
    for conversation in store.conversations.expired():
        if runtime is not None and not await runtime.release_conversation(conversation.id):
            continue
        remote = store.topics.machine_of(conversation.topic_id) is not None
        try:
            sessions = store.conversations.delete(conversation.id)
        except KeyError:
            continue
        removed = 0 if remote else remove_transcripts(sessions, projects)
        log.info("Deleted the expired ephemeral conversation %s (%d session(s), %d transcript path(s)%s)",
                 conversation.id, len(sessions), removed, ", on its machine: kept there" if remote else "")
        deleted.append(conversation.id)
    return deleted
