"""The devices table (v2 slice 5)."""
from __future__ import annotations

import json

import pytest

from claude_assistant.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "claub.sqlite3")
    yield s
    s.close()


def _sub(endpoint: str = "https://push.example/abc") -> str:
    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": "p", "auth": "a"}, "origin": "https://claub.example"})


def test_a_registration_keeps_what_the_client_said(store):
    d = store.devices.register("d1", kind="fcm", target="tok", name="Pixel 9", capabilities=["calls", "silent_push", "x"],
                               client="android/14", actor="pixel-9", now=100.0)
    assert (d.kind, d.target, d.client, d.actor, d.last_seen_at) == ("fcm", "tok", "android/14", "pixel-9", 100.0)
    assert d.capabilities == ("calls", "silent_push", "x")  # an unknown one is kept
    assert d.can("silent_push") and not d.can("bubbles")
    assert store.devices.all() == [d]


def test_registering_again_replaces_the_token_and_clears_the_errors(store):
    store.devices.register("d1", kind="fcm", target="tok-a", name="Phone")
    store.devices.pushed("d1", ok=False)
    assert store.devices.get("d1").push_errors == 1
    d = store.devices.register("d1", kind="fcm", target="tok-b", name="Phone 2")
    assert (d.target, d.name, d.push_errors) == ("tok-b", "Phone 2", 0)
    assert len(store.devices.all()) == 1


def test_a_webpush_device_keeps_its_subscription_and_no_token(store):
    d = store.devices.register("w1", kind="webpush", target=_sub(), name="Chrome")
    assert d.fcm_token == "" and d.target == _sub() and d.kind == "webpush"


def test_the_same_token_or_endpoint_under_a_new_id_replaces_the_old_row(store):
    store.devices.register("old", kind="fcm", target="tok", name="Phone")
    store.devices.register("new", kind="fcm", target="tok", name="Phone")
    store.devices.register("w-old", kind="webpush", target=_sub(), name="Chrome")
    store.devices.register("w-new", kind="webpush", target=_sub(), name="Chrome")
    store.devices.register("w-other", kind="webpush", target=_sub("https://push.example/other"), name="Firefox")
    assert sorted(d.device_id for d in store.devices.all()) == ["new", "w-new", "w-other"]


def test_errors_in_a_row_are_counted_and_a_success_clears_them(store):
    store.devices.register("d1", kind="fcm", target="tok", name="Phone")
    for _ in range(3):
        store.devices.pushed("d1", ok=False)
    assert store.devices.get("d1").push_errors == 3
    store.devices.pushed("d1", ok=True)
    assert store.devices.get("d1").push_errors == 0


def test_seen_and_remove(store):
    store.devices.register("d1", kind="fcm", target="tok", name="Phone", now=1.0)
    store.devices.seen("d1", 50.0)
    assert store.devices.get("d1").last_seen_at == 50.0
    store.devices.remove("d1")
    assert store.devices.get("d1") is None and store.devices.all() == []


def test_an_unknown_kind_is_refused(store):
    with pytest.raises(ValueError):
        store.devices.register("d1", kind="apns", target="x", name="iPhone")


def test_device_writes_do_not_move_the_change_sequence(store):
    before = store.last_seq()
    store.devices.register("d1", kind="fcm", target="tok", name="Phone")
    store.devices.seen("d1", 5.0)
    store.devices.pushed("d1", ok=False)
    assert store.last_seq() == before
