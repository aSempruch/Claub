"""The agents' password manager: logins of the accounts they make and use for the user.

Claub generates the passwords and keeps them in ``data/passwords.sqlite3`` (mode 0600, in the daily backup with the
other databases), apart from the store: nothing that reads conversations or notes ever meets them. An agent works
with a login's **name** (``acme.example.com``) through the ``passwords`` harness server (``passwords_server``),
whose tools never return a password. The value leaves only through ``POST /secret/{conversation}``
(``embedded_mcp.secret_endpoint``): a tool of the agent's process asks for the label ``saved:<login>`` as it would ask
the user, and gets the value and the login's ``sites`` at once. So ``browser_type_secret`` types a saved password with
no change to the browser; ``mcps/browser`` also refuses a page outside those sites.

Logins belong to the agent (the top-level topic) that made them: no other agent sees or uses them. The last
``KEEP`` passwords of each are kept, so a change that failed can be undone and a "current password" field filled
(``saved:<login>:previous``).

The user reads them on the host::

    python -m claude_assistant.passwords /claub/data list
    python -m claude_assistant.passwords /claub/data show <login> [--agent <label>]
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import string
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DB_NAME = "passwords.sqlite3"
LABEL_PREFIX = "saved:"
PREVIOUS = ":previous"
# Passwords kept of one login, the newest first.
KEEP = 5
MIN_LENGTH, DEFAULT_LENGTH, MAX_LENGTH = 8, 16, 64  # some sites take no more than 16 or 18
# Accepted by nearly every site's password rules.
SYMBOLS = "!@#$%*-_?"
USERNAME_MAX = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS logins (
    agent TEXT NOT NULL, name TEXT NOT NULL, username TEXT NOT NULL,
    sites TEXT NOT NULL, passwords TEXT NOT NULL,
    created_at REAL NOT NULL, changed_at REAL NOT NULL, used_at REAL,
    PRIMARY KEY (agent, name)
)
"""
_HOST = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?)*")


class PasswordError(Exception):
    """A request that cannot be done; the message is for the agent."""


def site_of(value: str) -> str:
    """The host a login is for, from a host or a URL: lower case, no ``www.``, port or path."""
    text = str(value or "").strip().lower()
    try:
        host = urlsplit(text if "://" in text else f"//{text}").hostname or ""
    except ValueError:
        host = ""
    host = host.rstrip(".").removeprefix("www.")
    if len(host) > 253 or "." not in host or not _HOST.fullmatch(host):
        raise PasswordError(f"{value!r} is not a site: give the sign-in page's host or URL, such as jobs.example.com")
    return host


def generate(length: int = DEFAULT_LENGTH, symbols: bool = True) -> str:
    """A random password with a lower case letter, an upper case one, a digit and (*symbols*) a symbol, starting
    with a letter."""
    if isinstance(length, bool) or not isinstance(length, int) or not MIN_LENGTH <= length <= MAX_LENGTH:
        raise PasswordError(f"length must be {MIN_LENGTH} to {MAX_LENGTH}")
    kinds = [string.ascii_lowercase, string.ascii_uppercase, string.digits, *([SYMBOLS] if symbols else [])]
    while True:
        value = secrets.choice(string.ascii_letters) + "".join(
            secrets.choice("".join(kinds)) for _ in range(length - 1))
        if all(any(c in kind for c in value) for kind in kinds):
            return value


class Passwords:
    """The logins in *path*, made with the first one. Every call opens its own connection."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        # Made private before SQLite opens it; its journal takes the same mode.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    @staticmethod
    def _row(db: sqlite3.Connection, agent: str, name: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM logins WHERE agent=? AND name=?", (agent, name)).fetchone()
        if row is None:
            raise PasswordError(f"there is no saved login {name!r}; list_logins shows yours")
        return row

    def create(self, agent: str, site: str, username: str, *, length: int = DEFAULT_LENGTH,
               symbols: bool = True) -> dict:
        """A new login of *agent* with a generated password. Refused when it has one for that site and username."""
        host = site_of(site)
        username = str(username or "").strip()
        if not username or len(username) > USERNAME_MAX or not username.isprintable():
            raise PasswordError(f"username must be 1 to {USERNAME_MAX} characters: the email or name of the account")
        value = generate(length, symbols)
        now = time.time()
        with self._db() as db:
            rows = db.execute("SELECT name, username, sites FROM logins WHERE agent=?", (agent,)).fetchall()
            for row in rows:
                if host in json.loads(row["sites"]) and row["username"].lower() == username.lower():
                    raise PasswordError(f"you already have the login {row['name']!r} for {username} there: sign in with "
                                        "it, or use change_password for a new password")
            taken = {row["name"] for row in rows}
            name, n = host, 2
            while name in taken:
                name, n = f"{host}-{n}", n + 1
            db.execute("INSERT INTO logins VALUES (?,?,?,?,?,?,?,NULL)",
                       (agent, name, username, json.dumps([host]), json.dumps([value]), now, now))
            created = self._card(self._row(db, agent, name))
        log.info("%s saved the login %s", agent, name)
        return created

    def list(self, agent: str | None = None) -> list[dict]:
        """*agent*'s logins (every agent's when None), without passwords."""
        if not self.path.exists():
            return []
        with self._db() as db:
            rows = db.execute("SELECT * FROM logins WHERE ? IS NULL OR agent=? ORDER BY agent, name",
                              (agent, agent)).fetchall()
        return [{**({"agent": row["agent"]} if agent is None else {}), **self._card(row)} for row in rows]

    def change(self, agent: str, name: str, *, length: int = DEFAULT_LENGTH, symbols: bool = True,
               undo: bool = False) -> dict:
        """A new generated password for a login; *undo* swaps the newest two back instead."""
        value = generate(length, symbols)
        with self._db() as db:
            kept = json.loads(self._row(db, agent, name)["passwords"])
            if undo:
                if len(kept) < 2:
                    raise PasswordError(f"{name!r} has no previous password")
                kept[0], kept[1] = kept[1], kept[0]
            else:
                kept = [value, *kept][:KEEP]
            db.execute("UPDATE logins SET passwords=?, changed_at=? WHERE agent=? AND name=?",
                       (json.dumps(kept), time.time(), agent, name))
            changed = self._card(self._row(db, agent, name))
        log.info("%s %s the password of %s", agent, "restored" if undo else "changed", name)
        return changed

    def update(self, agent: str, name: str, *, username: str | None = None, add_site: str | None = None) -> dict:
        """Correct a login's *username*, or let its password be typed on one more site."""
        with self._db() as db:
            row = self._row(db, agent, name)
            sites = json.loads(row["sites"])
            if add_site and (host := site_of(add_site)) not in sites:
                sites.append(host)
            given = str(username).strip() if username else row["username"]
            if not given or len(given) > USERNAME_MAX or not given.isprintable():
                raise PasswordError(f"username must be 1 to {USERNAME_MAX} characters")
            db.execute("UPDATE logins SET username=?, sites=? WHERE agent=? AND name=?",
                       (given, json.dumps(sites), agent, name))
            return self._card(self._row(db, agent, name))

    def delete(self, agent: str, name: str) -> None:
        with self._db() as db:
            self._row(db, agent, name)
            db.execute("DELETE FROM logins WHERE agent=? AND name=?", (agent, name))
        log.info("%s deleted the login %s", agent, name)

    def take(self, agent: str, label: str) -> dict:
        """The secret endpoint's answer to the label ``saved:<login>`` or ``saved:<login>:previous``: the password and
        the sites it may be typed on."""
        name = label.strip().removeprefix(LABEL_PREFIX).strip()
        previous = name.endswith(PREVIOUS)
        name = name.removesuffix(PREVIOUS)
        with self._db() as db:
            row = self._row(db, agent, name)
            kept = json.loads(row["passwords"])
            if previous and len(kept) < 2:
                raise PasswordError(f"{name!r} has no previous password")
            db.execute("UPDATE logins SET used_at=? WHERE agent=? AND name=?", (time.time(), agent, name))
        log.info("%s used the login %s", agent, name)
        return {"status": "provided", "value": kept[1 if previous else 0], "sites": json.loads(row["sites"])}

    def reveal(self, name: str, agent: str | None = None) -> list[tuple[dict, list[str]]]:
        """For the user's command line: each login called *name*, with its passwords, newest first."""
        if not self.path.exists():
            return []
        with self._db() as db:
            rows = db.execute("SELECT * FROM logins WHERE name=? AND (? IS NULL OR agent=?) ORDER BY agent",
                              (name, agent, agent)).fetchall()
        return [({"agent": row["agent"], **self._card(row)}, json.loads(row["passwords"])) for row in rows]

    @staticmethod
    def _card(row: sqlite3.Row) -> dict:
        def when(value: float | None) -> str | None:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if value is not None else None

        return {"login": row["name"], "username": row["username"], "sites": json.loads(row["sites"]),
                "type_with_label": LABEL_PREFIX + row["name"], "created": when(row["created_at"]),
                "password_changed": when(row["changed_at"]), "last_used": when(row["used_at"])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m claude_assistant.passwords",
                                     description="Read the passwords this instance's agents keep.")
    parser.add_argument("data_dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="every agent's logins, without passwords")
    show = commands.add_parser("show", help="a login with its passwords")
    show.add_argument("login")
    show.add_argument("--agent", help="only this agent's (its label)")
    args = parser.parse_args(argv)
    book = Passwords(args.data_dir / DB_NAME)
    if args.command == "list":
        for card in book.list():
            print(f"{card['agent']}\t{card['login']}\t{card['username']}\tlast used {card['last_used'] or 'never'}")
        return 0
    found = book.reveal(args.login, args.agent)
    if not found:
        print(f"error: no login {args.login!r}", file=sys.stderr)
        return 1
    for card, kept in found:
        print(f"agent:    {card['agent']}\nsites:    {', '.join(card['sites'])}\nusername: {card['username']}")
        print(f"password: {kept[0]}")
        for old in kept[1:]:
            print(f"earlier:  {old}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
