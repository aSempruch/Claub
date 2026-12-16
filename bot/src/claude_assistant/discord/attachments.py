"""Download a Discord message's attachments where the agent can read them (see ``attachments``)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Protocol

from claude_assistant.attachments import FailedFile, SavedFile, footer_for, prune_attachments, sanitize_filename

log = logging.getLogger(__name__)

MAX_VOICE_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_VOICE_TOTAL_BYTES = 32 * 1024 * 1024
MAX_VOICE_ATTACHMENTS = 8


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
