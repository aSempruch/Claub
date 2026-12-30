"""When an idle conversation is compacted: just before its prompt cache expires.

Anthropic keeps a conversation's cached prompt for an hour after the last
request that used it (Claub's CLI writes only 1-hour cache entries, seen in
its transcripts on 2026-10-21). The first turn after that writes the whole
context to the cache again. Compacting a large conversation shortly before
then reads it from the cache once, and the next turn starts from the summary
instead. A process resumed on the session hits the same cache: /compact in a
fresh process read all of a 66k-token session from it and wrote 4 tokens.
"""
from __future__ import annotations

from dataclasses import dataclass

CACHE_TTL_S = 3600
# Conversations at least this full when their last turn ended are compacted.
MIN_CONTEXT_PCT = 40.0
# Idle this long, a conversation is compacted. The margin covers its last
# request starting before the turn ended, the minute between checks, waiting
# for another turn of the agent and starting a process.
IDLE_S = CACHE_TTL_S - 10 * 60
# Past this the cache may be gone, and compacting would read it all afresh.
LATEST_S = CACHE_TTL_S - 3 * 60


@dataclass(frozen=True)
class Compacted:
    """A compaction that ran: the context before it and after it (None when there was no reading).

    ``idle`` is Claub's own compaction of an idle conversation; False is one the user asked for.
    """

    before_pct: float | None
    after_pct: float | None
    idle: bool = True

    @property
    def text(self) -> str:
        """What the conversation is told, so a drop in context has a cause; clients draw it as a divider."""
        head = "Compacted while idle" if self.idle else "Compacted"
        if self.before_pct is not None and self.after_pct is not None:
            return f"{head} · context {self.before_pct:.0f}% → {self.after_pct:.0f}%"
        if self.before_pct is not None:
            return f"{head} · context was {self.before_pct:.0f}%"
        if self.after_pct is not None:
            return f"{head} · context now {self.after_pct:.0f}%"
        return head


@dataclass(frozen=True)
class IdleConversation:
    """A conversation's state when its last turn ended."""

    agent: str
    session_id: str
    context_pct: float
    ended: float  # time.monotonic()
