"""Presence: which device shows which conversation (v2 slice 5)."""
from claude_assistant.presence import ACTIVE_S, TTL_S, Presence


def test_a_visible_frame_shows_the_conversation_and_an_active_one_is_active():
    p = Presence()
    p.update("s1", "c1", device_id="tab", visible=True, active=False, at=100.0)
    assert p.showing("c1", 110.0) == {"tab"} and not p.active_on("c1", 110.0)
    p.update("s2", "c1", device_id="phone", visible=True, active=True, at=105.0)
    assert p.showing("c1", 110.0) == {"tab", "phone"} and p.active_on("c1", 110.0)
    assert p.showing("c2", 110.0) == set() and not p.active_on("c2", 110.0)


def test_a_hidden_frame_shows_nothing_even_when_active():
    p = Presence()
    p.update("s1", "c1", device_id="tab", visible=False, active=True, at=100.0)
    assert p.showing("c1", 101.0) == set() and not p.active_on("c1", 101.0)


def test_active_lapses_after_30_seconds_and_showing_after_120():
    p = Presence()
    p.update("s1", "c1", device_id="tab", visible=True, active=True, at=100.0)
    assert p.active_until("c1", 110.0) == 100.0 + ACTIVE_S and p.active_on("c1", 100.0 + ACTIVE_S)
    assert not p.active_on("c1", 100.0 + ACTIVE_S + 0.1) and p.active_until("c1", 100.0 + ACTIVE_S + 0.1) is None
    assert p.showing("c1", 100.0 + TTL_S) == {"tab"}  # still on screen, untouched
    assert p.showing("c1", 100.0 + TTL_S + 0.1) == set()
    p.prune(100.0 + TTL_S + 1)
    assert p._by_key == {}


def test_the_latest_frame_of_a_connection_replaces_the_one_before():
    p = Presence()
    p.update("s1", "c1", device_id="tab", visible=True, active=True, at=100.0)
    p.update("s1", "c2", device_id="tab", visible=True, active=False, at=101.0)
    assert p.showing("c1", 102.0) == set() and p.showing("c2", 102.0) == {"tab"}
    p.update("s1", None, device_id="tab", visible=True, active=True, at=103.0)
    assert p.showing("c2", 104.0) == set()


def test_two_tabs_of_one_browser_do_not_overwrite_or_clear_each_other():
    p = Presence()
    p.update("tab-a", "c1", device_id="browser", visible=True, active=True, at=100.0)
    p.update("tab-b", "c2", device_id="browser", visible=True, active=False, at=101.0)
    assert p.showing("c1", 102.0) == {"browser"} and p.showing("c2", 102.0) == {"browser"} and p.active_on("c1", 102.0)
    p.clear("tab-b")
    assert p.showing("c1", 102.0) == {"browser"} and p.showing("c2", 102.0) == set()


def test_every_change_is_announced():
    p, seen = Presence(), []
    p.on_change = lambda: seen.append(1)
    p.update("s1", "c1", device_id="tab", visible=True, active=True, at=1.0)
    p.clear("s1")
    p.clear("s1")  # nothing to clear: nothing changed
    assert len(seen) == 2
