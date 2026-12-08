"""Save message attachments where the agent can read them, and build the footer listing them.

Discord attachments are downloaded here; the app connector copies its
uploads in. Both list them with ``footer_for``, so the agent sees one format.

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
from typing import Any, Protocol

log = logging.getLogger(__name__)

KEEP_DAYS = 7
MAX_VOICE_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_VOICE_TOTAL_BYTES = 32 * 1024 * 1024
MAX_VOICE_ATTACHMENTS = 8
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


class _AttachmentLike(Protocol):
    filename: str
    size: int
    content_type: str | None

    async def save(self, fp: Any) -> int: ...


def _dedupe_name(name: str, seen: set[str]) -> str:
    """Return *name* unchanged if not in *seen*, else append _2, _3, … before the extension."""
    if name not in seen:
        seen.add(name)
        return name
    stem, dot, ext = name.rpartition(".")
    base = stem if dot else name
    suffix = f".{ext}" if dot else ""
    i = 2
    while True:
        candidate = f"{base}_{i}{suffix}"
        if candidate not in seen:
            seen.add(candidate)
            return candidate
        i += 1


def sanitize_filename(name: str) -> str:
    """Make a Discord-supplied filename safe to use as a path component.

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
    lines = []
    for f in files:
        if isinstance(f, FailedFile):
            lines.append(f"- (failed: {f.filename} — {f.reason})")
            continue
        content_type = f.content_type if f.content_type is not None else mimetypes.guess_type(f.path.name)[0]
        lines.append(_format_line(f.path, content_type, f.size if f.size is not None else f.path.stat().st_size))
    return _build_footer(lines, voice=voice)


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


async def download_attachments(
    message: Any,
    agent_name: str,
    base_dir: Path,
    *,
    voice: bool = False,
) -> str:
    """Download attachments from a Discord message, return footer text.

    Returns "" when the message has no attachments. Otherwise writes each
    attachment to base_dir/{agent_name}/{message.id}/{sanitized_filename}
    and returns a footer (with leading "\\n\\n") to append to the message.

    Per-attachment failures are caught and surfaced in the footer as
    "- (failed: <filename> — <reason>)" lines; they never raise out.
    """
    attachments: list[_AttachmentLike] = list(getattr(message, "attachments", []) or [])
    if not attachments:
        return ""
    if voice and len(attachments) > MAX_VOICE_ATTACHMENTS:
        raise ValueError("Send at most 8 attachments in one voice chat message.")

    prune_attachments(base_dir)
    target_dir = base_dir / agent_name / str(message.id)
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700 if voice else 0o777)

    files: list[SavedFile | FailedFile] = []
    seen: set[str] = set()
    voice_total = 0
    for att in attachments:
        safe_name = _dedupe_name(sanitize_filename(att.filename), seen)
        dest = target_dir / safe_name
        try:
            if voice and att.size > MAX_VOICE_ATTACHMENT_BYTES:
                raise ValueError("Voice attachment exceeds 20 MB")
            if voice and voice_total + att.size > MAX_VOICE_TOTAL_BYTES:
                raise ValueError("Voice attachments exceed 32 MB total")
            await att.save(dest)
            if voice:
                dest.chmod(0o600)
            if voice and dest.stat().st_size > MAX_VOICE_ATTACHMENT_BYTES:
                raise ValueError("Voice attachment exceeds 20 MB")
            if voice and voice_total + dest.stat().st_size > MAX_VOICE_TOTAL_BYTES:
                raise ValueError("Voice attachments exceed 32 MB total")
        except Exception as exc:
            dest.unlink(missing_ok=True)
            log.warning(
                "Failed to download attachment %r for agent %s: %s",
                att.filename, agent_name, exc,
            )
            files.append(FailedFile(att.filename, str(exc)))
            continue
        if voice:
            voice_total += dest.stat().st_size
        # Discord's content type as given, which may be none.
        files.append(SavedFile(dest, att.content_type or "", att.size))

    return footer_for(files, voice=voice)
