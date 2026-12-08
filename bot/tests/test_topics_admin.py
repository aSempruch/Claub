"""The admin command: the tree and its settings edited against the live database, every change logged."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_assistant import topics as admin
from claude_assistant.store import Store
from tests.fakes import make_topics


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    store = Store.open(data / "claub.sqlite3")
    make_topics(store, tmp_path, ("main", "coach"), channels={"main": "1", "coach": "2"})
    store.topics.set_setting(store.topics.id_of("main"), "grants", {"google": ["*"], "sandbox": ["*"]}, actor="test")
    store.topics.set_setting(store.topics.id_of("coach"), "grants", {"sandbox": ["*"]}, actor="test")
    store.close()
    return data


def _run(data_dir: Path, *argv: str, capsys) -> tuple[int, str, str]:
    code = admin.main([str(data_dir), *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def _open(data_dir: Path) -> Store:
    return Store.open(data_dir / "claub.sqlite3")


def test_list_shows_the_tree(data_dir, capsys) -> None:
    code, out, _ = _run(data_dir, "list", capsys=capsys)
    assert code == 0
    lines = out.splitlines()
    assert lines[0].startswith("Inbox") and lines[1].startswith("  main") and "agent main" in lines[1]


def test_set_validates_logs_and_removes(data_dir, capsys) -> None:
    assert _run(data_dir, "set", "main", "model=opus", 'voice={"name": "nova"}', capsys=capsys)[0] == 0
    store = _open(data_dir)
    try:
        topic = store.topics.by_agent("main")
        assert topic.settings["model"] == "opus" and topic.settings["voice"] == {"name": "nova"}
        assert store.topics.log(topic.id)[0]["actor"] == "admin"
    finally:
        store.close()
    assert _run(data_dir, "set", "main", "model=", capsys=capsys)[0] == 0
    code, _, err = _run(data_dir, "set", "main", "effort=ludicrous", capsys=capsys)
    assert code == 1 and "effort" in err
    code, _, err = _run(data_dir, "set", "main", "colour=red", capsys=capsys)
    assert code == 1 and "unknown setting" in err
    store = _open(data_dir)
    try:
        assert "model" not in store.topics.by_agent("main").settings
    finally:
        store.close()


def test_create_grant_revoke_and_close_a_child(data_dir, capsys) -> None:
    code, out, _ = _run(data_dir, "create", "main", "Mail", capsys=capsys)
    assert code == 0 and "folder topics/mail-" in out
    assert len(list((data_dir.parent / "workspace" / "topics").glob("mail-*"))) == 1
    assert _run(data_dir, "set", "Mail", 'grants={"google": ["send"]}', capsys=capsys)[0] == 0
    code, out, _ = _run(data_dir, "grant", "Mail", "steam", capsys=capsys)
    assert "still has no access" in out
    assert _run(data_dir, "revoke", "main", "google", capsys=capsys)[0] == 0
    store = _open(data_dir)
    try:
        mail = store.topics.find("Mail")
        assert store.topics.resolve(mail.id).grants == {}
        assert store.topics.resolve(store.topics.id_of("main")).grants == {"sandbox": ["*"]}
    finally:
        store.close()
    code, out, _ = _run(data_dir, "show", "Mail", capsys=capsys)
    assert "chain: Inbox > main > Mail" in out and "log:" in out
    assert _run(data_dir, "rename", "Mail", "Email", capsys=capsys)[0] == 0
    code, out, _ = _run(data_dir, "close", "Email", capsys=capsys)
    assert code == 0 and "closed 1 topic(s)" in out
    code, out, _ = _run(data_dir, "log", capsys=capsys)
    assert "admin close" in out and "admin rename" in out


def test_link_moves_a_channel(data_dir, capsys) -> None:
    assert _run(data_dir, "link", "coach", "discord", "22", capsys=capsys)[0] == 0
    code, _, err = _run(data_dir, "link", "main", "discord", "22", capsys=capsys)
    assert code == 1 and "already names" in err
    store = _open(data_dir)
    try:
        assert store.topics.by_link("discord", "22").agent == "coach" and store.topics.by_link("discord", "2") is None
    finally:
        store.close()


def test_unknown_topic_and_missing_database(data_dir, tmp_path, capsys) -> None:
    code, _, err = _run(data_dir, "show", "nobody", capsys=capsys)
    assert code == 1 and "no topic" in err
    assert admin.main([str(tmp_path / "elsewhere"), "list"]) == 2


def test_values_parse_as_json_else_text() -> None:
    assert admin.parse_value("opus") == "opus"
    assert admin.parse_value('["a"]') == ["a"]
    assert admin.parse_value("") is None
    assert json.dumps(admin.parse_value('{"enabled": false}')) == '{"enabled": false}'


def test_a_change_made_while_the_bot_holds_the_database_reaches_it(data_dir, capsys) -> None:
    """The bot's own connection sees the admin's committed change at its next read (WAL)."""
    bot = _open(data_dir)
    try:
        assert _run(data_dir, "set", "coach", "model=opus", capsys=capsys)[0] == 0
        assert bot.topics.resolve(bot.topics.id_of("coach")).model == "opus"
    finally:
        bot.close()


def test_the_admin_command_never_migrates(tmp_path, capsys) -> None:
    """Review S6: against a database older than the code it stops and says to start the bot first."""
    import sqlite3

    from claude_assistant.store import Database
    data = tmp_path / "data"
    db = Database(data / "claub.sqlite3")
    db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    db.close()
    code, _, err = _run(data, "list", capsys=capsys)
    assert code == 2 and "start the bot on this image first" in err
    conn = sqlite3.connect(data / "claub.sqlite3")
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
    finally:
        conn.close()
