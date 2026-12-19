"""Topics: the root, one top-level topic per agent, children, inherited settings, the log."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from claude_assistant.store import Store
from claude_assistant.store.topics import TopicError, narrow_grants, slug
from tests.fakes import make_topics


def test_a_root_and_one_top_level_topic_per_agent(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path, ("main", "research"))
    root = store.topics.root()
    assert root.parent_id is None and root.agent is None
    main, research = store.topics.by_agent("main"), store.topics.by_agent("research")
    assert main.parent_id == research.parent_id == root.id
    assert (main.position, research.position) == (0, 1)
    assert main.id.startswith("t_") and main.title == "main" and main.settings == {}
    assert store.topics.id_of("research") == research.id
    assert store.topics.agent_of(research.id) == "research"
    assert store.topics.get(main.id) == main


def test_the_root_has_no_connections(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    root = store.topics.root()
    assert root.settings == {"grants": {}}
    assert store.topics.resolve(root.id).grants == {}
    # ...and is no ceiling for the top-level topics below it.
    assert store.topics.resolve(store.topics.id_of("main")).grants is None


def test_making_topics_again_leaves_titles_and_order_alone(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    before = store.topics.by_agent("main")
    store.topics.set_setting(before.id, "model", "opus")
    make_topics(store, tmp_path, ("analyst", "main"), titles={"main": "Renamed"})
    after = store.topics.by_agent("main")
    assert after.id == before.id
    assert (after.title, after.position, after.settings) == ("main", 0, {"model": "opus"})
    assert store.topics.by_agent("analyst").position == 1
    assert len([t for t in store.topics.all() if t.parent_id is None]) == 1


def test_unknown_agent(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    assert store.topics.by_agent("nobody") is None
    with pytest.raises(KeyError):
        store.topics.id_of("nobody")


def test_settings_set_and_remove(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    topic = store.topics.id_of("main")
    assert store.topics.set_setting(topic, "model", "sonnet") == {"model": "sonnet"}
    assert store.topics.settings(topic) == {"model": "sonnet"}
    assert store.topics.set_setting(topic, "model", None) == {}
    assert store.topics.settings(topic) == {}


def test_unknown_setting_is_refused(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    with pytest.raises(TopicError):
        store.topics.set_setting(store.topics.id_of("main"), "colour", "red")


def test_there_is_only_one_root(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("INSERT INTO topics(id, title, created_at, updated_at) VALUES ('t_2', 'x', 0, 0)")


def test_root_before_ensure_is_an_error(store: Store) -> None:
    with pytest.raises(LookupError):
        store.topics.root()


# --- The tree ---


@pytest.fixture
def main(store: Store, tmp_path: Path) -> str:
    make_topics(store, tmp_path)
    return store.topics.id_of("main")


def test_a_child_gets_a_folder_and_belongs_to_its_top_level_agent(store: Store, main: str) -> None:
    child = store.topics.create_child(main, "Weekly shopping!", actor="test")
    grandchild = store.topics.create_child(child.id, "Groceries", actor="test")
    assert child.parent_id == main and child.agent is None and child.state == "open"
    assert child.folder == f"weekly-shopping-{child.id[-6:].lower()}"
    assert store.topics.agent_of(grandchild.id) == "main"
    assert [t.id for t in store.topics.chain(grandchild.id)] == [store.topics.root().id, main, child.id, grandchild.id]
    assert [t.id for t in store.topics.children(main)] == [child.id]
    assert store.topics.subtree(main) == [main, child.id, grandchild.id]
    assert store.topics.agent_of(store.topics.root().id) is None
    assert store.topics.find(child.folder) == child and store.topics.find("Groceries") == grandchild


def test_a_top_level_topic_is_made_with_create_top_level(store: Store, main: str) -> None:
    with pytest.raises(TopicError):
        store.topics.create_child(store.topics.root().id, "Elsewhere", actor="test")
    top = store.topics.create_top_level("Elsewhere", actor="test")
    assert top.parent_id == store.topics.root().id and top.agent == "elsewhere"
    assert top.folder == f"elsewhere-{top.id[-6:].lower()}" and top.settings == {"grants": {}}


def test_rename_keeps_the_folder_and_is_logged(store: Store, main: str) -> None:
    child = store.topics.create_child(main, "Trips", actor="test")
    renamed = store.topics.rename(child.id, "Travel", actor="admin")
    assert (renamed.title, renamed.folder) == ("Travel", child.folder)
    entry = store.topics.log(child.id)[0]
    assert (entry["actor"], entry["action"], entry["before"], entry["after"]) == ("admin", "rename", "Trips", "Travel")
    assert store.topics.log(child.id)[1]["action"] == "create"


def test_close_takes_descendants_their_schedules_and_conversations_in_one_go(store: Store, main: str) -> None:
    child = store.topics.create_child(main, "Trips", actor="test")
    grandchild = store.topics.create_child(child.id, "Japan", actor="test")
    other = store.topics.create_child(main, "Money", actor="test")
    conversation = store.conversations.create(grandchild.id, "chat")
    kept = store.conversations.create(other.id, "chat")
    store.db.execute(
        "INSERT INTO schedules(id, topic_id, kind, cron, prompt, created_at, updated_at)"
        " VALUES ('aaaaaa', ?, 'cron', '0 9 * * *', 'p', 0, 0)", (grandchild.id,))
    assert set(store.topics.close(child.id, actor="admin")) == {child.id, grandchild.id}
    assert store.topics.get(grandchild.id).state == "closed"
    assert store.topics.get(other.id).state == "open"
    assert store.db.one("SELECT state FROM schedules WHERE id='aaaaaa'")[0] == "paused"
    assert store.conversations.get(conversation.id).closed_by == f"close:{child.id}"
    assert store.conversations.get(kept.id).closed_by is None
    with pytest.raises(TopicError):
        store.topics.create_child(child.id, "Korea", actor="test")
    with pytest.raises(TopicError):
        store.topics.close(store.topics.root().id, actor="admin")


# --- Inheritance ---


def test_scalars_inherit_from_the_nearest_topic_that_sets_them(store: Store, main: str) -> None:
    child = store.topics.create_child(main, "Trips", actor="test")
    grandchild = store.topics.create_child(child.id, "Japan", actor="test")
    store.topics.set_setting(main, "model", "sonnet")
    store.topics.set_setting(main, "browser_profile", "main")
    store.topics.set_setting(child.id, "model", "opus")
    store.topics.set_setting(main, "voice", {"model": "haiku", "name": "nova"})
    store.topics.set_setting(child.id, "voice", {"name": "echo"})
    resolved = store.topics.resolve(grandchild.id)
    assert (resolved.model, resolved.browser_profile, resolved.agent) == ("opus", "main", "main")
    assert resolved.voice == {"model": "haiku", "name": "echo"}
    assert resolved.top.id == main and resolved.topic.id == grandchild.id
    assert store.topics.resolve(main).model == "sonnet"


def test_a_topics_voice_effort_is_inherited_key_by_key_and_checked(store: Store, main: str) -> None:
    """2.39: ``voice.effort``, the effort its conversations' calls default to, merges like ``voice.model``."""
    from claude_assistant.store.topics import BadSetting, check_setting
    child = store.topics.create_child(main, "Trips", actor="test")
    store.topics.set_setting(main, "voice", {"model": "sonnet", "effort": "high"})
    store.topics.set_setting(child.id, "voice", {"effort": "low"})
    assert store.topics.resolve(child.id).voice == {"model": "sonnet", "effort": "low"}
    assert check_setting("voice", {"effort": "xhigh"}) == {"effort": "xhigh"}
    for bad in ({"effort": "extreme"}, {"effort": 5}, {"model": ""}, {"speed": "fast"}):
        with pytest.raises(BadSetting) as caught:
            check_setting("voice", bad)
        assert caught.value.key == "voice"


def test_start_dir_is_inherited_and_must_be_absolute(store: Store, main: str) -> None:
    from claude_assistant.store.topics import BadSetting, check_setting
    child = store.topics.create_child(main, "Repo", actor="test")
    store.topics.set_setting(main, "start_dir", "/srv/repo")
    assert store.topics.resolve(child.id).start_dir == "/srv/repo"
    store.topics.set_setting(child.id, "start_dir", "/srv/other")
    assert store.topics.resolve(child.id).start_dir == "/srv/other"
    assert store.topics.resolve(main).start_dir == "/srv/repo"
    for bad in ("relative/dir", "/srv/../etc", "", 5):
        with pytest.raises(BadSetting) as caught:
            check_setting("start_dir", bad)
        assert caught.value.key == "start_dir"


def test_an_emoji_is_the_topics_own_and_never_inherited(store: Store, main: str) -> None:
    from claude_assistant.store.topics import BadSetting, check_setting
    child = store.topics.create_child(main, "Trips", actor="test")
    store.topics.set_setting(main, "emoji", "🧳")
    assert store.topics.resolve(main).emoji == "🧳"
    assert store.topics.resolve(child.id).emoji is None
    assert store.topics.resolve_sourced(child.id)["emoji"].value is None
    store.topics.set_setting(child.id, "emoji", "🇯🇵")
    assert (lambda s: (s.value, s.from_id))(store.topics.resolve_sourced(child.id)["emoji"]) == ("🇯🇵", child.id)
    for good in ("🐙", "👨‍👩‍👧‍👦", "#️⃣", "❤️"):
        assert check_setting("emoji", good) == good
    for bad in ("x", "", " 🐙", "🐙 🐙", "🐙" * 17, 5):
        with pytest.raises(BadSetting):
            check_setting("emoji", bad)


def test_narrowing_keeps_only_what_both_allow() -> None:
    """``*`` takes the other side's list, two lists their overlap, and a server with no overlap drops out."""
    parent = {"google": ["*"], "hass": ["get_state", "call"], "notion": ["search"], "git": ["*"]}
    assert narrow_grants(None, {"x": ["*"]}) == {"x": ["*"]}
    assert narrow_grants(parent, {"google": ["send"], "hass": ["*"], "steam": ["*"], "notion": ["update"],
                                  "git": ["*"]}) == {
        "google": ["send"], "hass": ["get_state", "call"], "git": ["*"]}
    assert narrow_grants(parent, {"hass": ["call", "other"]}) == {"hass": ["call"]}


def test_a_grant_is_star_some_tools_or_none() -> None:
    from claude_assistant.store.topics import BadSetting, check_setting
    assert check_setting("grants", {"a": ["*"], "b": ["x", "y"]}) == {"a": ["*"], "b": ["x", "y"]}
    assert check_setting("grants", {"a": []}) == {"a": []}  # none of it (a server of the user's own config)
    for bad in ({"a": ["*", "x"]}, {"a": [""]}, {"a": "*"}):
        with pytest.raises(BadSetting):
            check_setting("grants", bad)


def test_a_child_narrowing_grants_cannot_widen_them(store: Store, main: str) -> None:
    """Review focus 2: a child names more than its parent has and gets only the overlap."""
    store.topics.set_setting(main, "grants", {"google": ["*"], "sandbox": ["*"]}, actor="admin")
    child = store.topics.create_child(main, "Mail", actor="test")
    assert store.topics.resolve(child.id).grants == {"google": ["*"], "sandbox": ["*"]}
    store.topics.set_setting(child.id, "grants", {"google": ["send"], "steam": ["*"]}, actor="admin")
    assert store.topics.resolve(child.id).grants == {"google": ["send"]}
    store.topics.grant(child.id, "hass", ["*"], actor="admin")
    assert "hass" not in store.topics.resolve(child.id).grants


def test_revoking_at_the_parent_removes_it_below(store: Store, main: str) -> None:
    """Review focus 2: a revoke at the parent reaches every descendant, whatever they name."""
    store.topics.set_setting(main, "grants", {"google": ["*"], "sandbox": ["*"]}, actor="admin")
    child = store.topics.create_child(main, "Mail", actor="test")
    grandchild = store.topics.create_child(child.id, "Inbox zero", actor="test")
    store.topics.set_setting(grandchild.id, "grants", {"google": ["*"]}, actor="admin")
    store.topics.revoke(main, "google", actor="admin")
    assert store.topics.resolve(child.id).grants == {"sandbox": ["*"]}
    assert store.topics.resolve(grandchild.id).grants == {}
    entry = store.topics.log(main)[0]
    assert (entry["actor"], entry["key"], entry["before"], entry["after"]) == (
        "admin", "grants", {"google": ["*"], "sandbox": ["*"]}, {"sandbox": ["*"]})


def test_grant_on_a_topic_that_inherits_everything_needs_the_list(store: Store, main: str) -> None:
    with pytest.raises(TopicError):
        store.topics.revoke(main, "google", actor="admin")
    assert store.topics.revoke(main, "google", actor="admin", available=["google", "sandbox"]) == {"sandbox": ["*"]}
    assert store.topics.grant(main, "hass", actor="admin") == {"sandbox": ["*"], "hass": ["*"]}


def test_slug() -> None:
    assert slug("  Café & Co.  ") == "caf-co"
    assert slug("!!!") == "topic"
    assert len(slug("x" * 100)) == 40


# --- The user's own MCP servers: reported at init, allowed unless a topic narrows them ---

PW = "plugin_playwright_playwright"


def test_a_server_seen_without_tools_keeps_the_tools_learnt_before(store: Store, main: str) -> None:
    store.topics.learn_tools({PW: ["browser_click"]}, reported={PW})
    store.topics.learn_tools({PW: [], "quiet": []}, reported={PW, "quiet"})
    assert store.topics.known_tools() == {PW: ["browser_click"], "quiet": []}
    assert store.topics.reported() == {PW, "quiet"}
    store.topics.learn_tools({"google": ["x"]})
    assert store.topics.reported() == {PW, "quiet"}  # reports add; a Claub server is never one


def test_a_child_can_narrow_a_reported_server_its_parent_left_alone(store: Store, main: str) -> None:
    store.topics.learn_tools({PW: ["browser_click", "browser_type"]}, reported={PW})
    store.topics.set_setting(main, "grants", {"google": ["*"]}, actor="test")
    assert store.topics.resolve(main).grants == {"google": ["*"], PW: ["*"]}
    child = store.topics.create_child(main, "Repo", actor="test")
    store.topics.set_setting(child.id, "grants", {"google": ["*"], PW: ["browser_click"]}, actor="test")
    grandchild = store.topics.create_child(child.id, "Bug", actor="test")
    store.topics.set_setting(grandchild.id, "grants", {"google": ["*"]}, actor="test")
    assert store.topics.resolve(child.id).grants == {"google": ["*"], PW: ["browser_click"]}
    # not named below counts as all of it, so what the parent narrowed reaches the grandchild
    assert store.topics.resolve(grandchild.id).grants == {"google": ["*"], PW: ["browser_click"]}
    assert narrow_grants({PW: []}, {PW: ["*"]}, reported={PW}) == {PW: []}
    assert narrow_grants({"google": []}, {"google": ["*"]}) == {}


def test_revoking_a_reported_server_narrows_it_to_nothing(store: Store, main: str) -> None:
    store.topics.learn_tools({PW: ["browser_click"]}, reported={PW})
    store.topics.set_setting(main, "grants", {"google": ["*"], PW: ["*"]}, actor="test")
    assert store.topics.revoke(main, PW, actor="test") == {"google": ["*"], PW: []}
    child = store.topics.create_child(main, "Repo", actor="test")
    store.topics.set_setting(child.id, "grants", {PW: ["*"]}, actor="test")
    assert store.topics.resolve(child.id).grants == {PW: []}
    assert store.topics.revoke(main, "google", actor="test") == {PW: []}  # a Claub server goes, as before


def test_narrowed_servers_add_to_what_is_known_of_them(store: Store, main: str) -> None:
    store.topics.learn_tools({PW: ["a", "b"]}, reported={PW})
    store.topics.learn_tools({}, narrowed={PW: ["a", "c"], "new": ["x"]})
    assert store.topics.known_tools() == {PW: ["a", "b", "c"], "new": ["x"]}


def test_new_agents_copy_inbox_grants_once_and_machines_start_empty(store: Store, tmp_path: Path) -> None:
    make_topics(store, tmp_path)
    root = store.topics.root()
    store.topics.grant(root.id, "playwright", ["navigate"], actor="test")
    agent = store.topics.create_top_level("Garden", actor="test")
    store.topics.revoke(root.id, "playwright", actor="test")
    assert store.topics.resolve(agent.id).grants == {"playwright": ["navigate"]}
    assert store.topics.create_top_level("Other", actor="test").settings["grants"] == {}
    store.topics.grant(root.id, "playwright", actor="test")
    assert store.topics.ensure_machine("box", "Box").settings["grants"] == {}
