"""Protocol v2's device registration, the Web Push key and presence over the events socket (v2 slice 5)."""
from __future__ import annotations

import json
import time

import pytest

from tests.fakes import ACCESS_PHONE, V2Harness, v2_valid
from tests.test_webpush import Browser


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, webpush=True)
    yield harness
    harness.close()


def put(h: V2Harness, device_id: str, body: dict, **kw):
    return h.client.put(f"/app/v2/devices/{device_id}", json=body, headers={**h.headers, **kw.pop("headers", {})})


FCM = {"kind": "fcm", "token": "tok-1", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}


def test_a_phone_registers_and_is_listed_with_who_and_what_registered_it(h) -> None:
    phone = {"Cf-Access-Jwt-Assertion": h.keys.token(common_name=ACCESS_PHONE, sub=""), "X-Claub-Client": "android/14"}
    r = put(h, "d-1", FCM, headers=phone)
    assert r.status_code == 200, r.text
    device = r.json()
    v2_valid("Device", device)
    assert device["last_seen_at"] is not None
    assert {**device, "last_seen_at": None} == {
        "id": "d-1", "kind": "fcm", "name": "Pixel 9", "client": "android/14",
        "capabilities": ["calls", "bubbles", "silent_push"], "actor": "pixel-9", "last_seen_at": None, "push": "ok"}
    listed = h.get("/devices").json()
    v2_valid("DevicesResponse", listed)
    assert listed == {"devices": [device]}
    stored = h.store.devices.get("d-1")
    assert stored.target == "tok-1"


def test_registering_again_replaces_the_token(h) -> None:
    put(h, "d-1", FCM)
    assert put(h, "d-1", {**FCM, "token": "tok-2", "name": "Pixel 9 Pro"}).json()["name"] == "Pixel 9 Pro"
    devices = {d["id"]: d for d in h.get("/devices").json()["devices"]}
    assert set(devices) == {"d-1"} and h.store.devices.get("d-1").target == "tok-2"


def test_a_browser_registers_its_subscription_with_the_origin_it_came_from(h) -> None:
    sub = Browser().subscription()
    r = put(h, "w-1", {"kind": "webpush", "subscription": sub, "name": "Chrome on macOS", "capabilities": []},
            headers={"Origin": "https://claub.example.com"})
    assert r.status_code == 200, r.text
    v2_valid("Device", r.json())
    assert (r.json()["kind"], r.json()["actor"], r.json()["client"]) == ("webpush", "alan@web", "web/5")
    assert json.loads(h.store.devices.get("w-1").target) == {**sub, "origin": "https://claub.example.com"}
    assert "endpoint" not in r.text and "tok" not in h.get("/devices").text  # no token or subscription is served


@pytest.mark.parametrize("body", [
    {"kind": "fcm", "name": "x", "capabilities": []},  # no token
    {"kind": "fcm", "token": "  ", "name": "x", "capabilities": []},
    {"kind": "webpush", "name": "x", "capabilities": []},  # no subscription
    {"kind": "webpush", "subscription": {"endpoint": "http://127.0.0.1/x", "keys": {"p256dh": "a", "auth": "b"}},
     "name": "x", "capabilities": []},
    {"kind": "apns", "token": "t", "name": "x", "capabilities": []},
    {"kind": "fcm", "token": "t", "capabilities": []},  # no name
    {"kind": "fcm", "token": "t", "name": "x"},  # no capabilities
    {"kind": "fcm", "token": "t", "name": "x" * 201, "capabilities": []},
])
def test_a_registration_that_cannot_be_pushed_to_is_400(h, body) -> None:
    r = put(h, "d-1", body)
    assert r.status_code == 400 and r.json()["error"] == "bad_request", r.text
    assert h.store.devices.all() == []


@pytest.mark.parametrize("body, message", [
    ({"kind": "fcm", "name": "x", "capabilities": []}, "token is required."),
    ({"kind": "fcm", "token": None, "name": "x", "capabilities": []}, "token has the wrong type."),
    ({"kind": "fcm", "token": 123, "name": "x", "capabilities": []}, "token has the wrong type."),
    ({"kind": "fcm", "token": True, "name": "x", "capabilities": []}, "token has the wrong type."),
    ({"kind": "fcm", "token": "   ", "name": "x", "capabilities": []}, "token must be the device's FCM token."),
    ({"kind": "fcm", "token": "x" * 4097, "name": "x", "capabilities": []}, "token must be the device's FCM token."),
])
def test_fcm_registration_token_errors_keep_their_exact_messages(h, body, message) -> None:
    r = put(h, "d-1", body)
    assert r.status_code == 400, r.text
    assert r.json() == {"error": "bad_request", "message": message}
    assert h.store.devices.all() == []


def test_deleting_is_204_whether_or_not_it_was_there(h) -> None:
    put(h, "d-1", FCM)
    assert h.client.delete("/app/v2/devices/d-1", headers=h.headers).status_code == 204
    assert h.client.delete("/app/v2/devices/d-1", headers=h.headers).status_code == 204
    assert h.get("/devices").json() == {"devices": []}


def test_the_web_push_key_and_the_capability(h) -> None:
    r = h.get("/push/webpush-key")
    assert r.status_code == 200
    v2_valid("WebPushKeyResponse", r.json())
    assert r.json() == {"key": h.webpush.public_key}
    server = h.get("/sync").json()["server"]
    assert "webpush" in server["capabilities"] and server["push"] == {"fcm": "ok", "webpush": "ok"}


def test_without_web_push_the_capability_is_absent_and_both_are_503(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)
    try:
        server = h.get("/sync").json()["server"]
        assert "webpush" not in server["capabilities"] and server["push"]["webpush"] == "none"
        assert h.get("/push/webpush-key").status_code == 503
        r = put(h, "w-1", {"kind": "webpush", "subscription": Browser().subscription(), "name": "x", "capabilities": []})
        assert r.status_code == 503 and r.json()["error"] == "unavailable"
        assert put(h, "d-1", FCM).status_code == 200  # a phone still registers
    finally:
        h.close()


def test_devices_need_a_sign_in(h) -> None:
    assert h.client.get("/app/v2/devices").status_code == 401
    assert h.client.put("/app/v2/devices/d-1", json=FCM).status_code == 401
    assert h.client.get("/app/v2/push/webpush-key").status_code == 401
    assert h.client.get("/app/v2/devices", headers={"Authorization": f"Bearer {h.TOKEN}"}).status_code == 401


def test_presence_over_the_socket_is_acknowledged_recorded_and_forgotten_when_it_closes(h) -> None:
    put(h, "d-1", FCM)
    h.store.db.execute("UPDATE devices SET last_seen_at = 1.0")
    presence = h.app.notifications.presence
    with h.client.websocket_connect("/app/v2/events", headers=h.headers) as ws:
        assert ws.receive_json()["type"] == "hello"
        assert ws.receive_json()["type"] == "caught_up"
        ws.send_json({"type": "presence", "device_id": "d-1", "conversation_id": "c_x", "visible": True, "active": True})
        assert ws.receive_json() == {"type": "presence_ack"}
        assert presence.showing("c_x", time.time()) == {"d-1"} and presence.active_on("c_x", time.time())
        assert h.store.devices.get("d-1").last_seen_at > 1.0
        ws.send_json({"type": "presence", "device_id": "d-1", "conversation_id": None, "visible": False, "active": False})
        assert ws.receive_json() == {"type": "presence_ack"}
        assert presence.showing("c_x", time.time()) == set()
        ws.send_json({"type": "presence", "device_id": "d-1", "conversation_id": "c_x", "visible": True, "active": True})
        assert ws.receive_json() == {"type": "presence_ack"}
        ws.send_json({"type": "presence", "device_id": 7, "conversation_id": "c_x", "visible": True, "active": True})
        assert ws.receive_json() == {"type": "presence_ack"}  # a frame that names no device changes nothing
    deadline = time.monotonic() + 5
    while presence.showing("c_x", time.time()):
        assert time.monotonic() < deadline, "a closed socket's presence stays"
        time.sleep(0.02)


def test_patch_settings_sets_quiet_hours_and_escalation_and_announces_it(h) -> None:
    before = h.get("/sync").json()["seq"]
    quiet = {"start": "23:00", "end": "07:00", "ceiling": "bubble", "timezone": "America/New_York"}
    r = h.client.patch("/app/v2/settings", json={"quiet_hours": quiet, "escalation": {"snooze_s": 600}}, headers=h.headers)
    assert r.status_code == 200, r.text
    v2_valid("Settings", r.json())
    assert r.json()["quiet_hours"] == quiet and r.json()["escalation"]["snooze_s"] == 600
    assert h.reach.settings().quiet_hours.start == "23:00"
    items = h.get("/changes", params={"after": before}).json()["items"]
    assert [i["type"] for i in items] == ["settings"] and items[0]["settings"] == r.json()
    off = h.client.patch("/app/v2/settings", json={"quiet_hours": None, "escalation": {"snooze_s": None}}, headers=h.headers)
    assert off.json()["quiet_hours"] is None and off.json()["escalation"]["snooze_s"] == 1800
    for bad in ({"quiet_hours": {"start": "25:00", "end": "07:00", "ceiling": "bubble"}}, {"escalation": {"snooze_s": -1}},
                {"default_ceiling": "loud"}, {"pinned_models": "opus"}, {"pinned_models": ["opus", ""]},
                {"pinned_models": [f"m{i}" for i in range(21)]}):
        r = h.client.patch("/app/v2/settings", json=bad, headers=h.headers)
        assert r.status_code == 400 and r.json()["error"] == "bad_request", r.text


def test_patch_settings_chooses_the_pinned_models_which_models_lists_first(h, monkeypatch) -> None:
    """``pinned_models`` (2.24): Opus, Sonnet and Gemini 4 Neon until changed; ``GET /models`` follows it."""
    from claude_assistant import model_catalog
    from claude_assistant.providers import ModelOption

    async def fake_get_models(*, force: bool = False, providers=None):
        return [ModelOption(v, v) for v in ("opus", "claude-fable-5-1", "haiku", "sonnet", "gemini-4-neon")]

    monkeypatch.setattr(model_catalog, "get_models", fake_get_models)
    assert h.get("/settings").json()["pinned_models"] == ["opus", "sonnet", "gemini-4-neon"]
    pinned = lambda: [(m["value"], m["pinned"]) for m in h.get("/models").json()["models"]]  # noqa: E731
    assert pinned()[:3] == [("opus", True), ("sonnet", True), ("gemini-4-neon", True)]

    r = h.client.patch("/app/v2/settings", json={"pinned_models": ["haiku", " opus", "haiku"]}, headers=h.headers)
    assert r.status_code == 200, r.text
    v2_valid("Settings", r.json())
    assert r.json()["pinned_models"] == ["haiku", "opus"]
    assert pinned() == [("haiku", True), ("opus", True), ("claude-fable-5-1", False), ("sonnet", False),
                        ("gemini-4-neon", False)]

    back = h.client.patch("/app/v2/settings", json={"pinned_models": None}, headers=h.headers)
    assert back.json()["pinned_models"] == ["opus", "sonnet", "gemini-4-neon"]


def test_patch_settings_sets_tab_order_for_every_client(h) -> None:
    """``tab_order`` (2.45): Home's tabs in Alan's order, kept on the server so every client shows them alike;
    duplicates dropped, null clears, a bad value is 400, and the change reaches the feed."""
    assert h.get("/settings").json()["tab_order"] == []
    before = h.get("/sync").json()["settings"]["seq"]

    r = h.client.patch("/app/v2/settings", json={"tab_order": ["playground", "agents", "playground", " stas "]},
                       headers=h.headers)
    assert r.status_code == 200, r.text
    v2_valid("Settings", r.json())
    assert r.json()["tab_order"] == ["playground", "agents", "stas"]
    assert r.json()["seq"] > before
    assert h.get("/sync").json()["settings"]["tab_order"] == ["playground", "agents", "stas"]

    # Another key's patch leaves it alone.
    assert h.client.patch("/app/v2/settings", json={"default_ceiling": "nag"}, headers=h.headers).json()["tab_order"] \
        == ["playground", "agents", "stas"]

    for bad in ("agents", [1], [""], [f"m{i}" for i in range(51)]):
        refused = h.client.patch("/app/v2/settings", json={"tab_order": bad}, headers=h.headers)
        assert refused.status_code == 400 and refused.json()["error"] == "bad_request", bad

    assert h.client.patch("/app/v2/settings", json={"tab_order": None}, headers=h.headers).json()["tab_order"] == []


def test_patch_settings_sets_model_efforts_and_runtime_applies_them(h) -> None:
    """``model_efforts`` (2.27): merged per model id, null clears, validated, and resolved by AgentRuntime."""
    from claude_assistant.model_choice import model_default_effort, resolve_effort
    from claude_assistant.config import AssistantConfig
    from claude_assistant.store.topics import ResolvedSettings

    assert h.get("/settings").json()["model_efforts"] == {}

    r = h.client.patch(
        "/app/v2/settings",
        json={"model_efforts": {"gemini-4-neon": "high", "opus": "medium"}},
        headers=h.headers,
    )
    assert r.status_code == 200, r.text
    v2_valid("Settings", r.json())
    assert r.json()["model_efforts"] == {"gemini-4-neon": "high", "opus": "medium"}

    # Per-key merge: updating one model keeps the other; null removes only that model.
    r2 = h.client.patch(
        "/app/v2/settings",
        json={"model_efforts": {"sonnet": "low", "opus": None}},
        headers=h.headers,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["model_efforts"] == {"gemini-4-neon": "high", "sonnet": "low"}

    # Bad effort level or bad container is refused with 400.
    bad = h.client.patch("/app/v2/settings", json={"model_efforts": {"opus": "turbo"}}, headers=h.headers)
    assert bad.status_code == 400 and bad.json()["error"] == "bad_request"

    # Model matching covers exact id, [variant] suffix, and Claude CLI family alias, never agy/.
    efforts = {"gemini-4-neon": "high", "opus": "medium"}
    assert model_default_effort("gemini-4-neon", efforts) == "high"
    assert model_default_effort("opus", efforts) == "medium"
    assert model_default_effort("opus[1m]", efforts) == "medium"
    assert model_default_effort("claude-opus-5-5", efforts) == "medium"
    assert model_default_effort("claude-opus-5-5[1m]", efforts) == "medium"
    assert model_default_effort("agy/claude-opus-5-5", efforts) is None
    assert model_default_effort("sonnet", efforts) is None

    # Precedence: conv effort > model default (when model overridden) > topic effort > model default > instance default.
    cfg = AssistantConfig(model="claude-opus-5-5", effort="xhigh")
    no_topic = ResolvedSettings(topic="t", chain=("t",), agent="main")
    topic_med = ResolvedSettings(topic="t", chain=("t",), agent="main", effort="medium")
    # No topic effort: per-model default beats instance default.
    assert resolve_effort(cfg, no_topic, "claude-opus-5-5", model_efforts=efforts) == "medium"
    assert resolve_effort(cfg, no_topic, "sonnet", model_efforts=efforts) == "xhigh"
    # Topic sets effort: holds for topic's own model, yields to per-model default when conversation overrides model.
    assert resolve_effort(cfg, topic_med, "claude-opus-5-5", model_efforts=efforts) == "medium"
    assert resolve_effort(cfg, topic_med, "gemini-4-neon", model_override="gemini-4-neon", model_efforts=efforts) == "high"
    assert resolve_effort(cfg, topic_med, "sonnet", model_override="sonnet", model_efforts=efforts) == "medium"
    # Conversation effort override always wins.
    assert resolve_effort(
        cfg, topic_med, "gemini-4-neon", model_override="gemini-4-neon", effort_override="low", model_efforts=efforts,
    ) == "low"

    # Live runtime reflects patched Settings.model_efforts in effective_effort and fingerprint.
    h.client.patch("/app/v2/settings", json={"model_efforts": {"gemini-4-neon": "high", "opus": "medium"}}, headers=h.headers)
    conv = h.store.conversations.create(h.store.topics.by_agent("main").id, "chat", title="t")
    h.core.runtime.models.set_conversation_model(conv.id, "gemini-4-neon")
    assert h.core.runtime.models.effective_effort("main", conv.id) == "high"
    fp_before = h.core.runtime.builder.fingerprint("main", conv.id)
    h.client.patch("/app/v2/settings", json={"model_efforts": {"gemini-4-neon": "low"}}, headers=h.headers)
    assert h.core.runtime.models.effective_effort("main", conv.id) == "low"
    assert h.core.runtime.builder.fingerprint("main", conv.id) != fp_before
