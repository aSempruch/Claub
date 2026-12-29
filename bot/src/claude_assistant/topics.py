"""Admin command for the topic tree and its settings, against the live database.

    python -m claude_assistant.topics <data dir> list
    python -m claude_assistant.topics <data dir> show <topic>
    python -m claude_assistant.topics <data dir> set <topic> <key>=<value> [...]
    python -m claude_assistant.topics <data dir> grant <topic> <server> [<tool> ...]
    python -m claude_assistant.topics <data dir> revoke <topic> <server>
    python -m claude_assistant.topics <data dir> create <parent> <title>      (parent root: a top-level topic)
    python -m claude_assistant.topics <data dir> instructions <topic> [<file>] (TOPIC.md)
    python -m claude_assistant.topics <data dir> rename <topic> <title>
    python -m claude_assistant.topics <data dir> close <topic>
    python -m claude_assistant.topics <data dir> reopen <topic>
    python -m claude_assistant.topics <data dir> link <topic> discord <channel id>
    python -m claude_assistant.topics <data dir> log [<topic>]

A topic is named by its id, its agent's name (top-level topics), its folder
or its title. Values are JSON when they parse as JSON, else text; an empty
value (``model=``) removes the setting. Settings: ``model``, ``effort``,
``voice`` (``{"model": …, "effort": …, "name": …}``), ``grants`` (``{"server": ["*"] or [the tools it may use]}``),
``browser_profile``, ``skills`` (a list), ``avatar``, ``heartbeat``
(``{"enabled": …, "median_minutes": …}``), and for the app (protocol v2)
``ceiling`` (``quiet``, ``bubble``, ``nag``, ``call``), ``notify`` (``all``,
``needs_you``, ``none``), ``color`` (a palette name), ``emoji`` and ``icon`` (a Material
Design icon's name, ``thermometer``; setting one removes the other).

The bot keeps running: the database is in WAL mode, and each change is one
short transaction, logged in ``topic_log`` as ``admin``. A conversation's
process picks a change up at its next turn when its model, effort, grants
or browser profile changed (it restarts), otherwise at its next start; a
heartbeat's rhythm, at the bot's next start. This is how Discord-only
instances are edited.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from claude_assistant.store import DB_NAME, SchemaTooNew, SchemaTooOld, Store
from claude_assistant.store.topics import SETTING_KEYS, BadSetting, Topic
from claude_assistant.store.topics import check_setting as store_check_setting
from claude_assistant.store.topics import tools_rule

ACTOR = "admin"


class UsageError(ValueError):
    """A bad topic reference or value; printed without a traceback."""


def parse_value(text: str) -> Any:
    """JSON when it parses (numbers, lists, mappings, true/false), else the text itself; empty is None."""
    if text == "" or text == "null":
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _tools(value: Any, where: str) -> list[str]:
    try:
        return tools_rule(value, where)
    except BadSetting as exc:
        raise UsageError(str(exc)) from None


def check_setting(key: str, value: Any) -> Any:
    """Validate one setting's value (None removes it): ``store.topics.check_setting``, as a usage error."""
    try:
        return store_check_setting(key, value)
    except BadSetting as exc:
        raise UsageError(str(exc)) from None


def find(store: Store, ref: str) -> Topic:
    if ref == "root":
        return store.topics.root()
    topic = store.topics.find(ref)
    if topic is None:
        raise UsageError(f"no topic {ref!r} (give its id, agent name, folder, or a title only one topic has)")
    return topic


def _label(topic: Topic) -> str:
    parts = [topic.id]
    if topic.agent:
        parts.append(f"agent {topic.agent}")
    if topic.folder:
        parts.append(f"folder {'machines/' + topic.machine + '/' if topic.machine else ''}topics/{topic.folder}")
    if topic.state != "open":
        parts.append(topic.state)
    return f"{topic.title}  ({', '.join(parts)})"


def tree(store: Store) -> list[str]:
    lines: list[str] = []

    def walk(topic: Topic, depth: int) -> None:
        lines.append("  " * depth + _label(topic))
        for child in store.topics.children(topic.id):
            walk(child, depth + 1)

    walk(store.topics.root(), 0)
    return lines


def show(store: Store, topic: Topic) -> list[str]:
    resolved = store.topics.resolve(topic.id)
    chain = " > ".join(t.title for t in resolved.chain)
    links = store.db.all("SELECT connector, external_id FROM connector_links WHERE topic_id=?", (topic.id,))
    effective = {key: getattr(resolved, key) for key in SETTING_KEYS}
    lines = [
        _label(topic),
        f"chain: {chain}",
        f"own settings: {json.dumps(topic.settings, sort_keys=True)}",
        f"resolved: {json.dumps(effective, sort_keys=True)}",
    ]
    if resolved.grants is None:
        lines.append("grants: every connection the instance and the agent define (none narrowed)")
    lines += [f"link: {r['connector']} {r['external_id']}" for r in links]
    for entry in store.topics.log(topic.id, limit=10):
        lines.append(f"log: {_when(entry['at'])} {entry['actor']} {entry['action']} {entry['key'] or ''} "
                     f"{json.dumps(entry['before'])} -> {json.dumps(entry['after'])}".rstrip())
    return lines


def _when(at: float) -> str:
    return datetime.fromtimestamp(at).isoformat(timespec="seconds")


def run(store: Store, args: argparse.Namespace) -> list[str]:
    """Do one command; returns what to print."""
    command = args.command
    if command == "list":
        return tree(store)
    if command == "log":
        topic = find(store, args.topic) if args.topic else None
        return [f"{_when(e['at'])} {e['topic_id']} {e['actor']} {e['action']} {e['key'] or ''} "
                f"{json.dumps(e['before'])} -> {json.dumps(e['after'])}"
                for e in store.topics.log(topic.id if topic else None, limit=args.limit)]
    topic = find(store, args.topic)
    if command == "show":
        return show(store, topic)
    if command == "set":
        for assignment in args.assignments:
            key, sep, text = assignment.partition("=")
            if not sep:
                raise UsageError(f"{assignment!r}: expected key=value")
            store.topics.set_setting(topic.id, key, check_setting(key, parse_value(text)), actor=ACTOR)
        return show(store, store.topics.get(topic.id))
    if command == "grant":
        grants = store.topics.grant(topic.id, args.server, _tools(args.tools, args.server) if args.tools else ["*"],
                                    actor=ACTOR)
        effective = store.topics.resolve(topic.id).grants or {}
        note = [] if args.server in effective else [
            f"note: {args.server} is not granted above this topic, so it still has no access (grants only narrow)"]
        return [f"grants of {topic.title}: {json.dumps(grants, sort_keys=True)}", *note]
    if command == "revoke":
        grants = store.topics.revoke(topic.id, args.server, actor=ACTOR)
        return [f"grants of {topic.title}: {json.dumps(grants, sort_keys=True)} (and so below it)"]
    from claude_assistant.layout import Layout  # noqa: PLC0415

    layout = Layout.of(args.data_dir.parent, store)
    if command == "create":
        if topic.parent_id is None:
            child = store.topics.create_top_level(args.title, actor=ACTOR)
        else:
            child = store.topics.create_child(topic.id, args.title, actor=ACTOR)
        folder = layout.folder_path(child.id)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return [f"created {_label(child)}", f"note: could not make {folder}: {exc}; it is made at its first turn"]
        return [f"created {_label(child)}", f"folder: {folder}"]
    if command == "rename":
        return [f"renamed {_label(store.topics.rename(topic.id, args.title, actor=ACTOR))}"]
    if command == "close":
        closed = store.topics.close(topic.id, actor=ACTOR)
        done = store.topics.log(topic.id, limit=1)[0]["after"] if closed else {}
        return [f"closed {len(closed)} topic(s): {', '.join(closed) or 'none open'}",
                *([f"closed {done['conversations']} conversation(s), paused {done['schedules']} schedule(s) "
                   f"and {done['reminders']} reminder(s)"] if isinstance(done, dict) else [])]
    if command == "reopen":
        opened = store.topics.reopen(topic.id, actor=ACTOR)
        done = store.topics.log(topic.id, limit=1)[0]["after"]
        return [f"reopened {len(opened)} topic(s): {', '.join(opened)}",
                f"reopened {done['conversations']} conversation(s), resumed {done['schedules']} schedule(s) "
                f"and {done['reminders']} reminder(s)"]
    if command == "instructions":
        from claude_assistant import topic_files  # noqa: PLC0415

        if args.file is None:
            return [topic_files.read_instructions(layout, topic.id)]
        topic_files.write_instructions(layout, store.topics, topic.id, Path(args.file).read_text(), actor=ACTOR)
        return [f"wrote {layout.folder_path(topic.id) / topic_files.NAME}"]
    if command == "link":
        store.topics.link(topic.id, args.connector, args.external_id, actor=ACTOR)
        return [f"{args.connector} {args.external_id} now names {_label(store.topics.get(topic.id))}"]
    raise UsageError(f"unknown command {command!r}")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m claude_assistant.topics", description=__doc__.split("\n\n")[0])
    p.add_argument("data_dir", type=Path, help="the instance's data directory (holds claub.sqlite3)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="the tree")
    log = sub.add_parser("log", help="recent changes")
    log.add_argument("topic", nargs="?")
    log.add_argument("--limit", type=int, default=50)
    sub.add_parser("show", help="a topic's own and resolved settings").add_argument("topic")
    setp = sub.add_parser("set", help="set settings: key=value (empty value removes)")
    setp.add_argument("topic")
    setp.add_argument("assignments", nargs="+")
    grant = sub.add_parser("grant", help="grant a connection (all its tools, or only those named)")
    grant.add_argument("topic")
    grant.add_argument("server")
    grant.add_argument("tools", nargs="*")
    revoke = sub.add_parser("revoke", help="take a connection away (from the topic and everything below)")
    revoke.add_argument("topic")
    revoke.add_argument("server")
    create = sub.add_parser("create", help="a child topic (parent root: a top-level topic)")
    create.add_argument("topic", metavar="parent")
    create.add_argument("title")
    rename = sub.add_parser("rename", help="retitle a topic (its folder keeps its name)")
    rename.add_argument("topic")
    rename.add_argument("title")
    sub.add_parser("close", help="close a topic and everything below it").add_argument(
        "topic")
    instructions = sub.add_parser("instructions", help="print a topic's TOPIC.md, or replace it from a file")
    instructions.add_argument("topic")
    instructions.add_argument("file", nargs="?")
    sub.add_parser("reopen", help="undo a close: what it closed and paused, and nothing else").add_argument("topic")
    link = sub.add_parser("link", help="name the topic's channel in a connector")
    link.add_argument("topic")
    link.add_argument("connector", choices=["discord"])
    link.add_argument("external_id")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    path = args.data_dir / DB_NAME
    if not path.is_file():
        print(f"error: no {DB_NAME} in {args.data_dir}", file=sys.stderr)
        return 2
    try:
        store = Store.open(path, migrate=False)
    except (SchemaTooOld, SchemaTooNew) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        source = args.data_dir.parent / "config" / "claub.yaml"
        if source.is_file():
            store.topics.machines = (yaml.safe_load(source.read_text()) or {}).get("machines") or {}
        for line in run(store, args):
            print(line)
    except (ValueError, KeyError, LookupError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
