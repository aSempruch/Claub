"""Machines (``claub.yaml`` ``machines``): topic trees that run on another computer, with folders apart from agents.

Design: docs/superpowers/specs/2026-11-28-machines-design.md. The command a machine topic's process runs is
in ``test_remote_topics.py``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from claude_assistant.claub_config import compile_config
from claude_assistant.machines import ensure_machines
from claude_assistant.store import Store
from claude_assistant.store.db import Database
from claude_assistant.store.schema import MIGRATIONS
from claude_assistant.store.topics import BadSetting, MachineRule, check_setting
from tests.fakes import V2Harness, make_topics
from tests.test_moved_prompt import _prompt, moved  # noqa: F401 (fixture)

MACHINES = {"playground": {"host": "playground", "title": "Playground"}}


@pytest.fixture
def instance(store: Store, tmp_path: Path):
    layout = make_topics(store, tmp_path, ("main",))
    ensure_machines(store, layout, MACHINES)
    play = store.topics.machine_topic("playground")
    child = store.topics.create_child(play.id, "Claub", actor="test")
    return store.topics, layout, store.topics.id_of("main"), play.id, child.id


# --- The record ---

def test_config_makes_the_machines_top_level_topic_once(instance, store) -> None:
    topics, layout, main, play, child = instance
    top = topics.get(play)
    assert (top.machine, top.agent, top.title) == ("playground", "playground", "Playground")
    assert topics.machine_of(child) == "playground" and topics.machine_of(main) is None
    assert topics.resolve(child).machine == "playground"
    ensure_machines(store, layout, MACHINES)
    assert [t.id for t in topics.children(topics.root().id) if t.machine] == [play]


def test_a_machines_folders_are_beside_the_workspace(instance) -> None:
    topics, layout, main, play, child = instance
    assert layout.folder_path(child) == layout.home / "machines" / "playground" / "topics" / topics.get(child).folder
    assert layout.folder_path(main).parent == layout.workspace_dir / "topics"
    assert layout.folder_path(play).is_dir()
    assert layout.topics_dirs() == [layout.workspace_dir / "topics", layout.home / "machines" / "playground" / "topics"]
    # A [FILE:] or a page of the machine may come from its folder; an agent's only from the workspace.
    assert layout.machine_dir("playground") in layout.agent_file_roots("playground")
    assert layout.machine_dir("playground") not in layout.agent_file_roots("main")


def test_nothing_moves_into_or_out_of_a_machine(instance) -> None:
    topics, _, main, play, child = instance
    with pytest.raises(MachineRule):
        topics.move(child, main, None, actor="test")
    with pytest.raises(MachineRule):
        topics.move(main, play, None, actor="test")
    with pytest.raises(MachineRule):  # nor does the machine go below a topic
        topics.move(play, main, None, actor="test")
    deeper = topics.create_child(play, "Deeper", actor="test").id
    topics.move(deeper, child, None, actor="test")  # inside the machine is fine
    assert topics.get(deeper).parent_id == child


def test_system_and_remote_are_no_settings() -> None:
    for key, value in (("system", True), ("remote", "playground")):
        with pytest.raises(BadSetting):
            check_setting(key, value)


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "root@box", "a b", "box;rm", ""])
def test_a_machines_host_is_an_ssh_alias(tmp_path, host) -> None:
    source = tmp_path / "config"
    source.mkdir()
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "machines": {"box": {"host": host}}}))
    with pytest.raises(ValueError, match="machines.box.host"):
        compile_config(source, tmp_path / "out")


def test_machines_compile_with_the_title_defaulting_to_the_name(tmp_path) -> None:
    from claude_assistant.config import load_config
    source = tmp_path / "config"
    source.mkdir()
    (source / "claub.yaml").write_text(yaml.safe_dump({"version": 1, "machines": {"box": {"host": "box.lan"}}}))
    compile_config(source, tmp_path / "out")
    assert load_config(tmp_path / "out" / "agents.yaml").machines == {"box": {"host": "box.lan", "title": "box"}}


# --- The migration (schema 14) ---

def test_version_14_turns_the_system_topic_into_a_machine(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:10])
    assert db.schema_version == 13
    rows = [("t_root", None, None, "{}"), ("t_play", "t_root", "playground", '{"remote": "playground", "system": true}'),
            ("t_kid", "t_play", None, '{"model": "opus", "remote": "playground"}'), ("t_main", "t_root", "main", "{}")]
    for tid, parent, agent, settings in rows:
        db.execute("INSERT INTO topics(id, parent_id, agent, title, settings, folder, created_at, updated_at)"
                   " VALUES (?, ?, ?, ?, ?, ?, 0, 0)", (tid, parent, agent, tid, settings, tid if parent else None))
    db.close()
    store = Store(Database(path))
    try:
        assert store.db.schema_version == 24
        assert store.topics.get("t_play").machine == "playground" and store.topics.get("t_main").machine is None
        assert store.topics.get("t_play").settings == {}
        assert store.topics.get("t_kid").settings == {"model": "opus"}
        assert store.topics.machine_of("t_kid") == "playground"
        logged = {(r["topic_id"], r["key"], r["before"], r["after"]) for r in store.db.all(
            "SELECT * FROM topic_log WHERE actor='migration'")}
        assert logged == {("t_play", "machine", None, '"playground"'), ("t_play", "system", "true", None),
                          ("t_play", "remote", '"playground"', None), ("t_kid", "remote", '"playground"', None)}
    finally:
        store.close()


def test_the_start_moves_a_machine_topics_folder_out_of_the_workspace(store: Store, tmp_path: Path) -> None:
    layout = make_topics(store, tmp_path, ("main", "playground"))
    play = store.topics.id_of("playground")
    child = store.topics.create_child(play, "Claub", actor="test")
    old = layout.workspace_dir / "topics" / child.folder
    (old / "memory").mkdir(parents=True)
    (old / "memory" / "index.md").write_text("notes")
    conv = store.conversations.create(child.id, "chat")
    store.sessions.set(conv.id, "s-1", str(old / "memory"))
    store.db.execute("UPDATE conversations SET start_dir=? WHERE id=?", (str(old / "repo"), conv.id))
    store.db.execute("UPDATE topics SET machine='playground' WHERE id=?", (play,))  # as the migration does
    ensure_machines(store, layout, MACHINES)
    new = layout.machine_dir("playground") / "topics" / child.folder
    assert (new / "memory" / "index.md").read_text() == "notes" and not old.exists()
    assert store.sessions.current(conv.id).cwd is None  # its next resume starts fresh
    assert store.conversations.get(conv.id).start_dir == str(new / "repo")
    ensure_machines(store, layout, MACHINES)  # idempotent
    assert (new / "memory" / "index.md").exists()


# --- What agents may do with machines' folders ---

def test_an_agent_reads_machine_folders_and_cannot_write_them(moved) -> None:  # noqa: F811
    runtime, topics, _ = moved()
    home = topics.parent.parent.resolve().as_posix()
    process = runtime.builder.build_process("research", runtime.new_conversation("research", "chat"))
    cmd = process._build_command(None)
    permissions = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]
    text = Path(cmd[cmd.index("--append-system-prompt-file") + 1]).read_text()
    process.discard_private_files()
    assert f"Read(/{home}/machines/**)" in permissions["allow"]
    assert {f"Write(/{home}/machines/**)", f"Edit(/{home}/machines/**)"} <= set(permissions["deny"])
    # files.deny holds in machines' topic folders as in the workspace's.
    assert f"Read(/{home}/machines/*/topics/*/secrets/**)" in permissions["deny"]
    assert f"machines' topic folders, under {home}/machines, are read-only to you" in text


# --- Through v2 ---

@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def test_v2_shows_the_machine_on_its_whole_tree_and_the_router_never_picks_it(h) -> None:
    layout = h.app.core.runtime.layout
    ensure_machines(h.store, layout, MACHINES)
    play = h.store.topics.machine_topic("playground").id
    child = h.post("/topics", {"parent_id": play, "title": "Claub"}).json()
    assert child["machine"] == "playground"
    agents = h.client.get(f"/app/v2/topics/{h.topic()}", headers=h.headers).json()
    assert "machine" not in agents and "system" not in agents["resolved"]
    ids = {t.id for t in h.app.v2.messages.candidates()[0]}
    assert play not in ids and child["id"] not in ids and h.topic() in ids
    r = h.client.post(f"/app/v2/topics/{child['id']}/move", headers=h.headers,
                      json={"parent_id": h.topic(), "before_id": None})
    assert r.status_code == 400, r.text


def test_a_folder_that_cannot_move_is_left_for_the_next_start(store: Store, tmp_path: Path, monkeypatch) -> None:
    layout = make_topics(store, tmp_path, ("playground",))
    play = store.topics.id_of("playground")
    old = layout.workspace_dir / "topics" / store.topics.get(play).folder
    store.db.execute("UPDATE topics SET machine='playground' WHERE id=?", (play,))

    def busy(self, target):
        raise OSError(16, "Device or resource busy")
    monkeypatch.setattr(Path, "rename", busy)
    ensure_machines(store, layout, MACHINES)  # logs, never raises
    assert old.is_dir() and not layout.folder_path(play).exists()
    assert (layout.machine_dir("playground") / "tmp").is_dir()
    monkeypatch.undo()
    ensure_machines(store, layout, MACHINES)
    assert layout.folder_path(play).is_dir() and not old.exists()


def test_what_names_a_moved_folder_is_repointed_even_after_a_crash(store: Store, tmp_path: Path) -> None:
    layout = make_topics(store, tmp_path, ("playground",))
    play = store.topics.id_of("playground")
    folder = store.topics.get(play).folder
    old = layout.workspace_dir / "topics" / folder
    store.topics.set_setting(play, "start_dir", str(old / "repo"), actor="test")
    conv = store.conversations.create(play, "chat")
    store.sessions.set(conv.id, "s-1", str(old))
    store.db.execute("UPDATE topics SET machine='playground' WHERE id=?", (play,))
    new = layout.machine_dir("playground") / "topics" / folder
    new.parent.mkdir(parents=True)
    old.rename(new)  # moved, then the bot died before repointing
    ensure_machines(store, layout, MACHINES)
    assert store.topics.settings(play)["start_dir"] == str(new / "repo")
    assert store.sessions.current(conv.id).cwd is None


def test_a_paths_machine_top_level_topic_is_left_out_below_it(h) -> None:
    """The machine's tab already says which machine: a path below its top-level topic starts under it
    (conversations' `topic_path`, so also pushes); a conversation in that topic itself keeps it."""
    from tests.test_app_v2_read import _app_conversation

    ensure_machines(h.store, h.app.core.runtime.layout, MACHINES)
    play = h.store.topics.machine_topic("playground").id
    child = h.store.topics.create_child(play, "Claub", actor="test")
    grand = h.store.topics.create_child(child.id, "Android", actor="test")
    below, inside = _app_conversation(h, grand.id, "Deep"), _app_conversation(h, play, "Top")
    listed = {c["id"]: c for c in h.get("/sync").json()["conversations"]}
    assert [s["title"] for s in listed[below]["topic_path"]] == ["Claub", "Android"]
    assert [s["title"] for s in listed[inside]["topic_path"]] == ["Playground"]
    agents = _app_conversation(h, h.store.topics.create_child(h.topic(), "Trips", actor="test").id, "Rome")
    listed = {c["id"]: c for c in h.get("/sync").json()["conversations"]}
    assert [s["title"] for s in listed[agents]["topic_path"]] == ["Main", "Trips"]
    # A second machine has its own tab too: the path still starts under the machine.
    ensure_machines(h.store, h.app.core.runtime.layout, {**MACHINES, "smf": {"host": "smf", "title": "sMedia"}})
    listed = {c["id"]: c for c in h.get("/sync").json()["conversations"]}
    assert [s["title"] for s in listed[below]["topic_path"]] == ["Claub", "Android"]
