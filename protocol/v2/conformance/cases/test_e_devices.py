"""Group E: registering devices, the Web Push key and presence (spec section 11)."""
import time

import pytest

from client import Client

PHONE = {"kind": "fcm", "token": "fcm-token-1", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}
KEYS = {"p256dh": "BN" + "a" * 85, "auth": "b" * 22}  # 65 and 16 bytes, base64url


def browser(n: int = 1) -> dict:
    return {"kind": "webpush", "name": "Chrome on macOS", "capabilities": [],
            "subscription": {"endpoint": f"https://fcm.googleapis.com/fcm/send/{n}", "keys": dict(KEYS)}}


@pytest.mark.needs("devices")
def test_a_device_registers_is_listed_replaced_and_removed(client: Client) -> None:
    made = client.put("/devices/d-1", PHONE, expect=200).body
    assert (made["id"], made["kind"], made["name"], made["capabilities"]) == ("d-1", "fcm", "Pixel 9", PHONE["capabilities"])
    assert made["client"] == "conformance/1" and made["actor"] and made["push"] in ("ok", "none")
    assert client.get("/devices", expect=200)["devices"] == [made]
    again = client.put("/devices/d-1", {**PHONE, "token": "fcm-token-2", "name": "Pixel 9 Pro"}, expect=200).body
    assert again["name"] == "Pixel 9 Pro" and len(client.get("/devices")["devices"]) == 1
    client.delete("/devices/d-1", expect=204)
    client.delete("/devices/d-1", expect=204)  # whether or not it is there
    assert client.get("/devices")["devices"] == []


@pytest.mark.needs("devices")
def test_a_browser_registers_with_the_servers_key_and_no_secret_is_listed(client: Client) -> None:
    key = client.get("/push/webpush-key", expect=200)["key"]
    assert len(key) == 87 and key[0] == "B", "an uncompressed P-256 point, base64url without padding"
    assert "webpush" in client.sync()["server"]["capabilities"]
    made = client.put("/devices/w-1", browser(), expect=200).body
    assert made["kind"] == "webpush" and made["capabilities"] == []
    listed = client.get("/devices")
    assert b"googleapis" not in listed.content and b"fcm-token" not in listed.content


@pytest.mark.needs("devices")
def test_one_phone_or_browser_is_one_device(client: Client) -> None:
    """A reinstall, or a phone moving to v2, has a new id and the same token: it must not be pushed twice."""
    client.put("/devices/d-old", PHONE, expect=200)
    client.put("/devices/d-new", PHONE, expect=200)
    client.put("/devices/w-old", browser(), expect=200)
    client.put("/devices/w-new", browser(), expect=200)
    client.put("/devices/w-other", browser(2), expect=200)
    assert sorted(d["id"] for d in client.get("/devices")["devices"]) == ["d-new", "w-new", "w-other"]


@pytest.mark.needs("devices")
@pytest.mark.parametrize("body", [
    {"kind": "fcm", "name": "x", "capabilities": []},
    {"kind": "fcm", "token": " ", "name": "x", "capabilities": []},
    {"kind": "webpush", "name": "x", "capabilities": []},
    {**browser(), "subscription": {"endpoint": "http://fcm.googleapis.com/fcm/send/1", "keys": dict(KEYS)}},
    {**browser(), "subscription": {"endpoint": "https://push.example.com/send/1", "keys": dict(KEYS)}},  # no push service
    {**browser(), "subscription": {"endpoint": "https://fcm.googleapis.com.example.com/x", "keys": dict(KEYS)}},
    {**browser(), "subscription": {"endpoint": "https://127.0.0.1/send/1", "keys": dict(KEYS)}},
    {**browser(), "subscription": {"endpoint": "https://localhost/send/1", "keys": dict(KEYS)}},
    {"kind": "apns", "token": "t", "name": "x", "capabilities": []},
])
def test_a_registration_that_cannot_be_pushed_to_is_refused(client: Client, body: dict) -> None:
    r = client.request("PUT", "/devices/d-1", body, raw=True)
    assert r.status == 400 and r["error"] == "bad_request", r
    assert client.get("/devices")["devices"] == []


@pytest.mark.needs("devices", "presence", "events")
def test_presence_is_acknowledged_and_the_device_was_seen(client: Client) -> None:
    before = client.put("/devices/d-1", PHONE, expect=200)["last_seen_at"]
    time.sleep(0.05)
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        events.send({"type": "presence", "device_id": "d-1", "conversation_id": None, "visible": True, "active": True})
        events.until(lambda f: f["type"] == "presence_ack")
        events.send({"type": "presence", "device_id": "never-registered", "conversation_id": None, "visible": False,
                     "active": False})
        events.until(lambda f: f["type"] == "presence_ack")
    seen = client.get("/devices")["devices"][0]["last_seen_at"]
    assert seen is not None and seen >= before
