"""Material Design Icons: a topic's ``icon`` setting names one, drawn instead of its monogram's letter.

The icons ship with Claub (``mdi/icons.json.gz``, rebuilt by ``scripts/update-mdi-icons.py``; licence in
``mdi/LICENSE``). Clients never hold the set: the server sends a topic's icon as its SVG path (24x24 viewBox)
and answers ``GET /v2/icons?q=`` for the picker.
"""
from __future__ import annotations

import gzip
import json
import re
from functools import cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "mdi" / "icons.json.gz"
# GET /icons: results a page, and the most asked for.
SEARCH_LIMIT, SEARCH_MAX = 60, 200
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@cache
def _icons() -> tuple[dict[str, str], tuple[tuple[str, tuple[str, ...]], ...]]:
    rows = json.loads(gzip.decompress(DATA.read_bytes()))
    return {name: path for name, path, _ in rows}, tuple((name, tuple(aliases)) for name, _, aliases in rows)


def path(name: str) -> str | None:
    """The SVG path of the icon *name* (``thermometer``), None for no such icon."""
    return _icons()[0].get(name)


def exists(name: str) -> bool:
    return isinstance(name, str) and path(name) is not None


def _rank(query: str, words: list[str], name: str, aliases: tuple[str, ...]) -> int | None:
    """How well *name* answers the query, lower first; None when it does not."""
    if name == query:
        return 0
    if query in aliases:
        return 1
    if name.startswith(query):
        return 2
    parts = name.split("-")
    if all(any(p.startswith(w) for p in parts) for w in words):
        return 3
    if any(a.startswith(query) for a in aliases):
        return 4
    if any(all(any(p.startswith(w) for p in a.split("-")) for w in words) for a in aliases):
        return 5
    if query in name:
        return 6
    return None


def search(q: str, limit: int = SEARCH_LIMIT) -> list[dict[str, str]]:
    """Icons matching *q* (``room thermometer``), best first: the name itself, an alias, a name starting with it,
    every word starting a part of the name, then the same of an alias, then anywhere in the name; shorter names
    first within each."""
    words = re.findall(r"[a-z0-9]+", q.lower())
    if not words:
        return []
    query = "-".join(words)
    paths, index = _icons()
    hits = sorted(
        (rank, len(name), name)
        for name, aliases in index
        if (rank := _rank(query, words, name, aliases)) is not None
    )
    return [{"name": name, "path": paths[name]} for _, _, name in hits[:limit]]
