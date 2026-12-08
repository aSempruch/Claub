"""The startup integrity check of Claub's SQLite files.

``main`` runs ``check_databases`` over ``data/claub.sqlite3`` before the
store opens it. Each file gets
``PRAGMA quick_check`` on its own read-only connection, so the check never
writes, creates or migrates anything. The bot starts whatever the result;
a damaged file is reported through the health registry (``integrity``).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

# Problems quick_check lists beyond this many are left out of the result.
MAX_PROBLEMS = 5


def check_database(path: Path) -> str:
    """``"ok"``, or what is wrong with the SQLite file at *path*; never raises."""
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return f"cannot open: {exc}"
    try:
        rows = db.execute("PRAGMA quick_check").fetchall()
    except sqlite3.Error as exc:
        return str(exc) or type(exc).__name__
    finally:
        db.close()
    problems = [" ".join(str(row[0]).split()) for row in rows]
    if problems == ["ok"]:
        return "ok"
    more = f" (and {len(problems) - MAX_PROBLEMS} more)" if len(problems) > MAX_PROBLEMS else ""
    return "; ".join(problems[:MAX_PROBLEMS]) + more


def check_databases(paths: Iterable[Path]) -> dict[Path, str]:
    """Each path's ``check_database`` result, in the order given."""
    return {path: check_database(path) for path in paths}


def claub_databases(data_dir: Path) -> list[Path]:
    """The SQLite files under an instance's ``data/`` that the startup check covers."""
    return [path for path in (data_dir / "claub.sqlite3",) if path.exists()]


def summary(results: dict[Path, str]) -> str | None:
    """None when every file is ``ok``, else ``"<file>: <error>; ..."``."""
    bad = [f"{path.name}: {result}" for path, result in results.items() if result != "ok"]
    return "; ".join(bad) or None
