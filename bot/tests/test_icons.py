"""Material Design icons (protocol 2.44): a topic's ``icon`` setting, its path on the wire and in pushes, the search."""
from __future__ import annotations

import pytest

from claude_assistant import icons
from claude_assistant.push import MAX_ICON_BYTES, Where, message_push
from claude_assistant.store import Store
from claude_assistant.store.topics import BadSetting, check_setting


def test_search_puts_the_name_itself_first_then_aliases_and_words() -> None:
    names = [i["name"] for i in icons.search("thermometer")]
    assert names[0] == "thermometer" and all("thermometer" in n for n in names[:10])
    assert icons.search("temperature")[0]["name"] == "thermometer"  # its alias
    assert [i["name"] for i in icons.search("Home Lock")][:2] == ["home-lock", "home-lock-open"]
    assert icons.search("   ") == [] and icons.search("zzzqqq") == []
    assert len(icons.search("a", limit=5)) == 5


def test_every_icon_has_a_path_and_deprecated_ones_are_gone() -> None:
    assert icons.path("sail-boat").startswith("M") and icons.path("no-such-icon") is None
    assert icons.exists("flask") and not icons.exists("") and not icons.exists(7)  # type: ignore[arg-type]


def test_the_setting_takes_only_an_icon_name() -> None:
    assert check_setting("icon", "thermometer") == "thermometer"
    for bad in ("mdi:thermometer", "Thermometer", "", 3, "🐙"):
        with pytest.raises(BadSetting):
            check_setting("icon", bad)


def test_an_icon_and_an_emoji_replace_each_other_and_are_never_inherited(store: Store) -> None:
    topics = store.topics
    topics.ensure_root()
    top = topics.create_top_level("Gauges", actor="test")
    child = topics.create_child(top.id, "Plain", actor="test")
    topics.set_setting(top.id, "emoji", "🐙")
    settings = topics.set_setting(top.id, "icon", "thermometer")
    assert settings.get("icon") == "thermometer" and "emoji" not in settings
    logged = [(r["key"], r["before"], r["after"]) for r in topics.log(top.id) if r["action"] == "set"]
    assert logged[:2] == [("emoji", "🐙", None), ("icon", None, "thermometer")]  # newest first
    assert "icon" not in topics.get(child.id).settings
    settings = topics.set_setting(top.id, "emoji", "🧪")
    assert settings.get("emoji") == "🧪" and "icon" not in settings
    # The same icon again changes nothing and logs nothing.
    topics.set_setting(top.id, "icon", "flask")
    before = len(topics.log(top.id))
    topics.set_setting(top.id, "icon", "flask")
    assert len(topics.log(top.id)) == before


def test_a_push_carries_a_short_icon_and_drops_a_long_one() -> None:
    where = Where(conversation_id="c", topic_id="t", title="", topic_title="T", topic_path=("T",), topic_colors=("red",),
                  topic_icon=icons.path("thermometer") or "")
    data, _ = message_push(where, message_id="m", seq=1, body="hi", level="bubble", unread=1)
    assert data["topic_icon"] == icons.path("thermometer")
    long = Where(**{**where.__dict__, "topic_icon": "M" + "1 " * MAX_ICON_BYTES})
    assert message_push(long, message_id="m", seq=1, body="hi", level="bubble", unread=1)[0]["topic_icon"] == ""
