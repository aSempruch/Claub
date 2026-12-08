"""A reply's summary: the glance an agent puts ahead of a long report.

An agent ending a long piece of work may open its final reply with
``[SUMMARY]two or three sentences[/SUMMARY]`` and follow it with the full
report. The app keeps the two apart (``messages.summary`` and its shown
text) and shows the summary, expanding to the report; Discord, the
archive and speech get both as plain text (``flatten``). This module is
the one owner of the marker's syntax.
"""

from __future__ import annotations

import re

SUMMARY_OPEN = "[SUMMARY]"
SUMMARY_CLOSE = "[/SUMMARY]"

# The first block, anywhere in the reply (an agent may write a line before it).
_BLOCK = re.compile(re.escape(SUMMARY_OPEN) + r"(.*?)" + re.escape(SUMMARY_CLOSE), re.DOTALL)


def split_summary(text: str) -> tuple[str | None, str]:
    """(the summary, the report) of a reply; (None, *text*) when it has no usable summary.

    The first ``[SUMMARY]…[/SUMMARY]`` block is the summary and the rest,
    either side of it, the report. A block that is empty, or leaves no
    report, is no summary: its text is the reply. Any stray marker left
    (an unclosed one, a second block's) is removed.
    """
    match = _BLOCK.search(text)
    if match is None:
        return None, _strip(text).strip()
    summary = _strip(match.group(1)).strip()
    report = _strip(text[:match.start()] + "\n\n" + text[match.end():]).strip()
    if not summary:
        return None, report
    if not report:
        return None, summary
    return summary, report


def flatten(text: str) -> str:
    """The reply as one plain text: its summary, a blank line, then its report."""
    summary, report = split_summary(text)
    return report if summary is None else f"{summary}\n\n{report}"


def _strip(text: str) -> str:
    return text.replace(SUMMARY_OPEN, "").replace(SUMMARY_CLOSE, "")
