"""When an agent tidies its memory notes, and what it is asked to do.

A tidy-up is a heartbeat check, not a schedule: it inherits the heartbeat's
randomized beats, skips and quiet hours, and becomes due only once there is
something to tidy. That is enough new talk with people since the last one
(Claub's own wake-ups don't count), a minimum gap between tidy-ups, and a
lull (no turn for a while), the way a person writes things up when a busy
stretch is over. An agent nobody talked to never tidies.
"""
from __future__ import annotations

from datetime import datetime

from claude_assistant.archive import Conversation, ConversationArchive

MIN_GAP_S = 12 * 3600
IDLE_S = 45 * 60
MIN_NEW_CHARS = 2000
# The first tidy-up looks back this far, not over everything imported.
FIRST_LOOKBACK_S = 7 * 86400
MAX_LISTED = 30


def tidy_since(archive: ConversationArchive, now: float) -> float:
    """Start of the stretch the next tidy-up covers."""
    last = archive.last_tidy_at()
    return last if last is not None else now - FIRST_LOOKBACK_S


def tidy_due(archive: ConversationArchive, now: float) -> bool:
    last = archive.last_tidy_at()
    if last is not None and now - last < MIN_GAP_S:
        return False
    latest = archive.last_message_at()
    if latest is None or now - latest < IDLE_S:
        return False
    return archive.chars_since(tidy_since(archive, now)) >= MIN_NEW_CHARS


def _listed(c: Conversation) -> str:
    title = f'"{c.title}"' if c.title else " ".join(c.preview.split())[:80] or "(untitled)"
    when = datetime.fromtimestamp(c.updated_at).strftime("%Y-%m-%d")
    return f"- {title} · {c.kind} · {when} · {c.message_count} messages · conversation {c.id}"


def tidy_prompt(conversations: list[Conversation], since: float, first: bool, now: datetime) -> str:
    stamp = now.strftime("%A, %B %d, %Y at %I:%M %p")
    began = datetime.fromtimestamp(since).strftime("%Y-%m-%d")
    lines = [_listed(c) for c in conversations[:MAX_LISTED]]
    if len(conversations) > MAX_LISTED:
        lines.append(f"- … and {len(conversations) - MAX_LISTED} older ones (mcp__memory__recent lists them)")
    stretch = f"in the last week (since {began})" if first else f"since your last tidy-up on {began}"
    return (
        f"[memory tidy-up — current time: {stamp}]\n"
        f"Time to tidy your memory notes. You had these conversations {stretch}:\n"
        + "\n".join(lines)
        + "\n\n"
        "1. Read the ones likely to hold something worth keeping with mcp__memory__read; "
        "skip routine ones.\n"
        "2. Update your memory/ files the way your instructions describe: durable facts, "
        "decisions, preferences, progress and open threads, each with an absolute date "
        "(write 2026-03-21, never \"yesterday\").\n"
        "3. Merge duplicates, and correct or delete entries that a later conversation "
        "contradicts or that are no longer true. Keep memory/index.md short and current.\n"
        "4. Don't copy conversations into notes: they stay searchable with "
        "mcp__memory__search. Note only what you want at a glance.\n\n"
        "Nobody sees this turn. Don't message anyone or schedule anything. Reply with a "
        "few lines saying what you changed in memory, or \"no changes\"; that reply is "
        "kept as the record of this tidy-up."
    )
