"""Who is pushed what: the pure rules and the payloads (v2 slice 5; spec section 12)."""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from claude_assistant import push as push_module
from claude_assistant.health import Health
from claude_assistant.notifications import (
    PUSH_FAILING_NOTICE, WEBPUSH_FAILING_NOTICE, Notifications, PushUnavailable, build_senders, failing_notice,
    plan_cancel, plan_message, plan_reminder, pushable,
)
from claude_assistant.push import NoPush, Where, cancel_push, message_push, reminder_push
from claude_assistant.webpush import KEY_DIR, KEY_FILE, WebPushSender
from claude_assistant.store.devices import Device

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "protocol" / "v2" / "schema.json").read_text())


def valid(name: str, value: dict) -> None:
    jsonschema.Draft202012Validator({"$ref": f"#/$defs/{name}", "$defs": SCHEMA["$defs"]}).validate(value)


PHONE = Device("phone", "tok", "Pixel", 0.0, capabilities=("calls", "bubbles", "silent_push"))
TAB = Device("tab", "", "Chrome", 0.0, kind="webpush", subscription="{}")
ALL = [PHONE, TAB]
WHERE = Where("c_1", "t_2", "Compare index funds", "Roth IRA", ("Investing", "Roth IRA"), ("green", ""), "")
PAYLOAD = message_push(WHERE, message_id="m_7", seq=41, body="VT is simplest.", level="needs_you", unread=2)
SILENT = message_push(WHERE, message_id="m_7", seq=41, body="VT is simplest.", level="needs_you", unread=2, silent=True)


def message(**kw):
    args = dict(level="needs_you", notify="all", showing=set(), active=False, quiet=False, payload=PAYLOAD,
                silent=SILENT)
    args.update(kw)
    return {p.device.device_id: p.data for p in plan_message(ALL, **args)}


# --- Rule 1 ---

@pytest.mark.parametrize("role,notice,reminder_id,expected", [
    ("agent", None, None, True),
    ("user", None, None, False),
    ("agent", None, "r_1", False),  # the reminder's own push is the alert
    ("notice", "failure", None, True),
    ("notice", "activity", None, False),
    ("notice", "note", None, False),
    ("notice", "call", None, False),
])
def test_what_can_be_a_notification(role, notice, reminder_id, expected):
    assert pushable(role=role, notice=notice, reminder_id=reminder_id) is expected


# --- Rules 2 to 5 ---

def test_a_reply_nobody_is_looking_at_goes_to_every_device():
    pushed = message()
    assert set(pushed) == {"phone", "tab"}
    assert pushed["phone"] == pushed["tab"] == PAYLOAD[0]


def test_a_message_already_read_pushes_nothing():
    assert message(level="none") == {}


def test_an_open_untouched_tab_gets_no_push_and_silences_nobody():
    assert set(message(showing={"tab"})) == {"phone"}


def test_an_active_device_on_the_conversation_silences_everyone():
    assert message(showing={"tab"}, active=True) == {}


def test_notify_none_drops_messages_and_needs_you_drops_unread_ones():
    assert message(notify="none") == {}
    assert message(notify="needs_you", level="unread") == {}
    assert set(message(notify="needs_you", level="needs_you")) == {"phone", "tab"}
    assert set(message(notify="all", level="unread")) == {"phone", "tab"}


def test_quiet_hours_make_a_message_silent_or_drop_it_by_capability():
    pushed = message(quiet=True)
    assert set(pushed) == {"phone"}  # the browser cannot take a silent push
    assert pushed["phone"]["silent"] == "1"


# --- Reminders and cancels ---

def test_a_quiet_reminder_goes_only_where_a_push_can_show_nothing():
    payload = reminder_push(WHERE, message_id="m_8", reminder_id="r_1", step="quiet", body="Stretch", one_off=False)
    assert {p.device.device_id for p in plan_reminder(ALL, step="quiet", payload=payload)} == {"phone"}
    assert {p.device.device_id for p in plan_reminder(ALL, step="nag", payload=payload)} == {"phone", "tab"}


def test_a_cancel_goes_only_to_silent_push_devices():
    for payload in (cancel_push(conversation_id="c_1", through="m_7"), cancel_push(reminder_id="r_1")):
        assert {p.device.device_id for p in plan_cancel(ALL, payload=payload)} == {"phone"}


# --- Payloads ---

def test_the_payloads_are_all_strings_and_match_the_schema():
    reminder = reminder_push(WHERE, message_id="m_8", reminder_id="r_1", step="nag", body="Stretch", one_off=True)
    for name, (data, ttl) in (("MessagePush", PAYLOAD), ("MessagePush", SILENT), ("ReminderPush", reminder),
                              ("CancelPush", cancel_push(reminder_id="r_1")),
                              ("CancelPush", cancel_push(conversation_id="c_1", through="m_7"))):
        assert all(isinstance(v, str) for v in data.values()) and ttl == 3600
        valid(name, data)
        valid("Push", data)
    assert PAYLOAD[0]["topic_path"] == "Investing › Roth IRA" and PAYLOAD[0]["topic_colors"] == "green,"
    assert (PAYLOAD[0]["silent"], SILENT[0]["silent"], reminder[0]["one_off"], PAYLOAD[0]["unread"]) == (
        "0", "1", "1", "2")


def test_the_body_is_cut_at_1000_bytes_on_a_character_boundary():
    data, _ = message_push(WHERE, message_id="m_1", seq=1, body="é" * 2000, level="unread", unread=1)
    assert len(data["body"].encode()) <= 1000 and data["body"].endswith("…")


def test_a_cancel_names_exactly_one_thing():
    for bad in ({}, {"reminder_id": "r", "conversation_id": "c", "through": "m"}, {"conversation_id": "c"}):
        with pytest.raises(ValueError):
            cancel_push(**bad)


def test_failing_notice_selects_the_service_text() -> None:
    assert failing_notice("fcm") == PUSH_FAILING_NOTICE
    assert failing_notice("webpush") == WEBPUSH_FAILING_NOTICE


def test_build_senders_respects_enabled_and_preserves_startup_failure_rules(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    push_sender, wp_sender = build_senders(None, tmp_path, enabled=False)  # type: ignore[arg-type]
    assert isinstance(push_sender, NoPush) and wp_sender is None
    assert not (tmp_path / KEY_DIR).exists()

    # Enabled with valid setup: NoPush (no creds) + WebPushSender.
    push_sender, wp_sender = build_senders(None, tmp_path, enabled=True)  # type: ignore[arg-type]
    assert isinstance(push_sender, NoPush) and isinstance(wp_sender, WebPushSender)

    # Broken Web Push key fails health and returns None while startup continues.
    (tmp_path / KEY_DIR / KEY_FILE).write_text("corrupt")
    health = Health(None)
    push_sender, wp_sender = build_senders(None, tmp_path, enabled=True, health=health)  # type: ignore[arg-type]
    assert isinstance(push_sender, NoPush) and wp_sender is None
    assert health.snapshot()["webpush"]["ok"] is False

    # Broken FCM credentials still raises to abort startup.
    monkeypatch.setattr(push_module, "build_sender", lambda http: (_ for _ in ()).throw(ValueError("bad creds")))
    with pytest.raises(ValueError, match="bad creds"):
        build_senders(None, tmp_path, enabled=True, health=health)  # type: ignore[arg-type]


def test_check_registration_distinguishes_missing_wrong_type_and_blank_fcm_tokens() -> None:
    notifications = Notifications(None, None, None, {})
    assert notifications.check_registration("fcm", {"token": "  tok-1  "}, {}) == "tok-1"
    with pytest.raises(ValueError, match=r"^token is required$"):
        notifications.check_registration("fcm", {}, {})
    for wrong_type in (None, 123, True):
        with pytest.raises(ValueError, match=r"^token has the wrong type$"):
            notifications.check_registration("fcm", {"token": wrong_type}, {})
    with pytest.raises(ValueError, match=r"^token must be the device's FCM token$"):
        notifications.check_registration("fcm", {"token": "   "}, {})
    with pytest.raises(PushUnavailable, match=r"^This server has no Web Push\.$"):
        notifications.check_registration("webpush", {}, {})
    with pytest.raises(ValueError, match=r"^kind is fcm or webpush$"):
        notifications.check_registration("apns", {}, {})
