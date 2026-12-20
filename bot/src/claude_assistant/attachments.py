"""Save message attachments where the agent can read them, and build the footer listing them.

The Discord connector downloads its attachments (``discord.attachments``); the
app connector copies its uploads in. Both list them with ``footer_for``, so the
agent sees one format.

Files go to <CLAUB_HOME>/attachments/{agent}/{message_id}/ (``Layout.attachments_dir``;
an app upload's ID for the app), which is ``/claub/attachments`` in the
container, and the exec bridge mounts the instance's attachments read-only at
the same path in sandbox jobs.
So the paths in the footer work for Read and for `mcp__sandbox__run` alike:
the agent reads PDFs and images natively and converts or copies anything else
(.docx, .xlsx, archives) in the sandbox. Message folders older than
KEEP_DAYS are pruned whenever new attachments arrive.
"""

from __future__ import annotations

import logging
import mimetypes
import re
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

KEEP_DAYS = 7
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def sanitize_filename(name: str) -> str:
    """Make a sender-supplied filename safe to use as a path component.

    Strips any path separators (defensive against malicious filenames),
    then replaces anything outside [A-Za-z0-9._-] with underscore.
    Returns "attachment" if the result would be empty.
    """
    # Strip directory components from either separator style.
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = _SAFE_NAME_RE.sub("_", name)
    return name if name not in ("", ".", "..") else "attachment"


def _format_size(n: int) -> str:
    """Human-readable byte count (B / KB / MB)."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _format_line(path: Path, content_type: str | None, size: int) -> str:
    parts = []
    if content_type:
        parts.append(content_type)
    parts.append(_format_size(size))
    return f"- {path} ({', '.join(parts)})"


@dataclass(frozen=True)
class SavedFile:
    """An attachment saved where the agent reads it."""
    path: Path
    content_type: str | None = None   # None: guessed from the name
    size: int | None = None           # as the sender reported it; None: the size on disk


@dataclass(frozen=True)
class FailedFile:
    """An attachment that could not be saved, and why."""
    filename: str
    reason: str


def footer_for(files: Sequence[SavedFile | FailedFile], *, voice: bool = False) -> str:
    """The footer appended to a message listing its attachments, in order; "" when there are none."""
    if not files:
        return ""
    return _build_footer(file_lines(files), voice=voice)


def file_lines(files: Sequence[SavedFile | FailedFile]) -> list[str]:
    """One line per file, in order: its path, type and size, or why it failed."""
    lines = []
    for f in files:
        if isinstance(f, FailedFile):
            lines.append(f"- (failed: {f.filename} — {f.reason})")
            continue
        content_type = f.content_type if f.content_type is not None else mimetypes.guess_type(f.path.name)[0]
        lines.append(_format_line(f.path, content_type, f.size if f.size is not None else f.path.stat().st_size))
    return lines


def _build_footer(lines: list[str], *, voice: bool = False) -> str:
    if voice:
        return "\n\n[Voice chat attachments — available for this turn only.\n" + "\n".join(lines) + "]"
    return (
        f"\n\n[Attachments — deleted after {KEEP_DAYS} days. The sandbox sees "
        "them read-only at the same paths: convert files Read cannot open "
        "there, and copy anything worth keeping into your workspace.\n"
        + "\n".join(lines)
        + "]"
    )


def prune_attachments(base_dir: Path, keep_days: int = KEEP_DAYS) -> None:
    """Delete message folders (base_dir/{agent}/{message_id}) last changed
    more than *keep_days* ago. Errors are logged, never raised."""
    cutoff = time.time() - keep_days * 86400
    if not base_dir.is_dir():
        return
    try:
        message_dirs = [d for agent in base_dir.iterdir() if agent.is_dir()
                        for d in agent.iterdir() if d.is_dir()]
    except OSError as exc:
        log.warning("Could not list attachments in %s: %s", base_dir, exc)
        return
    for d in message_dirs:
        try:
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d)
        except OSError as exc:
            log.warning("Could not prune attachments %s: %s", d, exc)


def prune_tmp(path: Path, keep_days: int = 7, now: float | None = None) -> int:
    """Remove the entries of ``workspace/tmp/`` unused for *keep_days*; returns how many.

    An entry's age is its newest modification inside (a directory someone
    is still writing in stays). Links are removed as links. Errors are
    logged, never raised.
    """
    if not path.is_dir() or path.is_symlink():
        return 0
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    for entry in path.iterdir():
        try:
            newest = entry.lstat().st_mtime
            if entry.is_dir() and not entry.is_symlink():
                for sub in entry.rglob("*"):
                    newest = max(newest, sub.lstat().st_mtime)
            if newest >= cutoff:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as exc:
            log.warning("Could not prune %s: %s", entry, exc)
    return removed
