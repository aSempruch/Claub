"""The notification service on a real connector, store and core: who is pushed what, by which sender (v2 slice 5)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from claude_assistant import notifications as notifications_module
from claude_assistant.claub_core import Notice
from claude_assistant.reach import QuietHours, Step
from tests.fakes import V2Harness, v2_valid

SUB = json.dumps({"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "p", "auth": "a"},
                  "origin": "https://claub.example.com"})


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, webpush=True)
    yield harness
    harness.close()


def eventually(check, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def settle(h: V2Harness) -> None:
    """Wait for the pushes under way."""
    eventually(lambda: not h.app._pushes)
    time.sleep(0.05)
    eventually(lambda: not h.app._tasks or all(t.done() for t in h.app._pushes))


def devices(h: V2Harness, *, phone: bool = True, tab: bool = True) -> None:
    """A phone that takes calls and silent pushes, and a browser."""
    if phone:
        h.store.devices.register("phone", kind="fcm", target="tok-phone", name="Pixel 9",
                                 capabilities=["calls", "bubbles", "silent_push"], client="android/14", actor="pixel-9")
    if tab:
        h.store.devices.register("tab", kind="webpush", target=SUB, name="Chrome", client="web/5", actor="alan@web")


def conversation(h: V2Harness, origin: str = "chat", agent: str = "main", topic_id: str | None = None) -> str:
    """A conversation the app shows, with nothing in it; its core id."""
    return h.app._new_conversation(agent, origin, "Compare funds", topic_id=topic_id, title="Compare funds")


def say(h: V2Harness, cid: str, text: str, agent: str = "main") -> None:
    """The agent's message in *cid*, as a reply or a schedule's output arrives; waits for its pushes."""
    assert h.run(h.app.post, agent, cid, text)
    settle(h)


def fcm(h: V2Harness, token: str) -> list[dict]:
    return [data for t, data, _ in h.push.sent if t == token]


def web(h: V2Harness) -> list[dict]:
    return [data for _, data, _ in h.webpush.sent]


def test_one_reply_is_one_push_per_device_by_its_sender(h) -> None:
    devices(h)
    child = h.store.topics.create_child(h.topic(), "Roth IRA", actor="test")
    cid = conversation(h, topic_id=child.id)
    say(h, cid, "VT is the simplest choice.")
    (phone,), (tab,) = fcm(h, "tok-phone"), web(h)
    assert phone == tab
    v2_valid("MessagePush", phone)
    message = h.store.messages.last_shown(cid)
    assert phone == {
        "type": "message", "conversation_id": cid, "topic_id": child.id, "message_id": f"m_{message.id}",
        "seq": str(message.seq), "title": "Compare funds", "topic_path": "Main › Roth IRA",
        "topic_colors": "red,red", "topic_emoji": "", "topic_icon": "", "topic_title": "Roth IRA", "avatar_url": "", "body": "VT is the simplest choice.",
        "level": "needs_you", "silent": "0", "unread": "1"}
    assert h.webpush.sent[0][0] == SUB and h.webpush.sent[0][2] == 3600


def test_an_open_untouched_tab_gets_no_push_and_silences_nobody(h) -> None:
    devices(h)
    cid = conversation(h)
    h.app.notifications.presence.update("s1", cid, device_id="tab", visible=True, active=False, at=time.time())
    say(h, cid, "hi")
    assert web(h) == [] and len(fcm(h, "tok-phone")) == 1


def active(h: V2Harness, cid: str | None, *, on: bool = True, ago: float = 0.0) -> None:
    """The browser's tab shows *cid*, with Alan using it (or not) as of *ago* seconds back."""
    h.run(_present, h, cid, on, ago)


async def _present(h: V2Harness, cid, on, ago) -> None:
    h.app.notifications.presence.update("s1", cid, device_id="tab", visible=True, active=on, at=time.time() - ago)


def test_while_alan_is_using_a_device_that_shows_the_conversation_nobody_is_pushed(h) -> None:
    devices(h)
    cid = conversation(h)
    active(h, cid)
    say(h, cid, "hi")
    assert h.push.sent == [] and h.webpush.sent == []


def test_a_reply_held_while_he_was_active_is_pushed_once_he_no_longer_is_unless_he_read_it(h) -> None:
    """A touch a moment before the reply must not swallow its notification for good."""
    devices(h)
    cid = conversation(h)
    active(h, cid)
    say(h, cid, "held")
    assert h.push.sent == [] and h.webpush.sent == []
    active(h, cid, on=False)  # the tab is still open; he has stopped using it
    eventually(lambda: len(h.push.sent) == 1)
    settle(h)
    assert [d["body"] for d in fcm(h, "tok-phone")] == ["held"]
    assert web(h) == [], "the tab still shows it"

    other = conversation(h)
    active(h, other)
    say(h, other, "read before he left")
    newest = h.store.messages.last_shown(other)
    assert h.post(f"/conversations/{other}/read", {"through": f"m_{newest.id}"}).status_code == 200
    active(h, None)
    time.sleep(0.3)
    settle(h)
    assert len(h.push.sent) == 1 and web(h) == [], "read where he was: nothing to tell anyone"


def test_active_lapses_by_itself_half_a_minute_after_his_last_touch(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    active(h, cid, ago=29.6)
    say(h, cid, "soon")
    assert h.push.sent == []
    eventually(lambda: [d["body"] for d in fcm(h, "tok-phone")] == ["soon"], timeout=3.0)


def test_only_the_newest_held_message_is_pushed_with_the_unread_count(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    active(h, cid)
    for text in ("one", "two", "three"):
        say(h, cid, text)
    active(h, None)
    eventually(lambda: len(h.push.sent) == 1)
    settle(h)
    assert [(d["body"], d["unread"]) for d in fcm(h, "tok-phone")] == [("three", "3")]


def test_schedule_output_is_unread_and_a_chat_reply_needs_you(h) -> None:
    devices(h, tab=False)
    say(h, conversation(h, "schedule"), "Market open: flat.")
    say(h, conversation(h, "chat"), "Done.")
    assert [d["level"] for d in fcm(h, "tok-phone")] == ["unread", "needs_you"], "every agent message is pushed"


def test_a_message_push_counts_the_conversations_unread_messages_for_its_bubble(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    for text in ("one", "two", "three"):
        say(h, cid, text)
    assert [(d["body"], d["unread"]) for d in fcm(h, "tok-phone")] == [("one", "1"), ("two", "2"), ("three", "3")]


def test_a_muted_topic_drops_messages_and_inherits_down_the_tree(h) -> None:
    devices(h)
    child = h.store.topics.create_child(h.topic(), "Roth IRA", actor="test")
    h.store.topics.set_setting(h.topic(), "notify", "none", actor="test")
    say(h, conversation(h, topic_id=child.id), "muted by its parent")
    assert h.push.sent == [] and h.webpush.sent == []
    h.store.topics.set_setting(child.id, "notify", "needs_you", actor="test")
    say(h, conversation(h, "schedule", topic_id=child.id), "only unread: dropped")
    assert h.push.sent == [] and h.webpush.sent == []
    say(h, conversation(h, "chat", topic_id=child.id), "needs you: pushed")
    assert len(web(h)) == 1 and len(fcm(h, "tok-phone")) == 1


def test_a_muted_topic_still_gets_its_reminders(h) -> None:
    devices(h)
    h.store.topics.set_setting(h.topic(), "notify", "none", actor="test")
    cid = conversation(h, "reminder")
    rid = h.reach.new_id()
    h.app._store(cid, "agent", "Stretch", reminder_id=rid)
    r = h.reach.create("main", cid, "Stretch", Step.NAG, Step.NAG, True, reminder_id=rid)
    h.run(h.app.deliver_reach, "main", r)
    (phone,), (tab,) = fcm(h, "tok-phone"), web(h)
    v2_valid("ReminderPush", phone)
    carrier = h.store.messages.carrying(rid)
    assert phone == tab and (phone["reminder_id"], phone["step"], phone["one_off"], phone["message_id"], phone["body"]) == (
        rid, "nag", "0", f"m_{carrier}", "Stretch")


def test_a_quiet_reminder_skips_the_browser_and_a_reminder_acted_on_is_withdrawn_where_it_can_be(h) -> None:
    devices(h)
    cid = conversation(h, "reminder")
    r = h.reach.create("main", cid, "Water the plants", Step.QUIET, Step.NAG, True)
    h.run(h.app.deliver_reach, "main", r)
    assert web(h) == [] and [d["step"] for d in fcm(h, "tok-phone")] == ["quiet"]
    r.state = "done"
    h.reach.update(r)
    h.run(h.app.deliver_reach, "main", r)
    assert web(h) == []  # a browser cannot take a push that shows nothing
    assert fcm(h, "tok-phone")[-1] == {"type": "cancel", "reminder_id": r.id}


def test_a_reminder_whose_call_is_ringing_pushes_nothing(h) -> None:
    devices(h)
    cid = conversation(h, "reminder")
    r = h.reach.create("main", cid, "Call me", Step.CALL, Step.CALL, True)
    r.last_delivered_step = Step.CALL
    h.run(h.app.deliver_reach, "main", r)
    assert h.push.sent == [] and h.webpush.sent == []


def test_quiet_hours_make_a_message_silent_on_the_phone_and_drop_it_for_the_browser(h) -> None:
    devices(h)
    now = datetime.now(timezone.utc)
    settings = h.reach.settings()
    settings.quiet_hours = QuietHours((now - timedelta(hours=1)).strftime("%H:%M"),
                                      (now + timedelta(hours=1)).strftime("%H:%M"), Step.BUBBLE, "UTC")
    h.reach.save_settings(settings)
    say(h, conversation(h), "late")
    assert web(h) == [] and [d["silent"] for d in fcm(h, "tok-phone")] == ["1"]


def test_reading_elsewhere_withdraws_the_push_once_and_only_where_a_silent_push_is_taken(h) -> None:
    devices(h)
    cid = conversation(h)
    say(h, cid, "one")
    say(h, cid, "two")
    first, second = [m.id for m in h.store.messages.page(cid, limit=10)[0] if m.role == "agent"]
    before = (len(h.push.sent), len(h.webpush.sent))
    assert h.post(f"/conversations/{cid}/read", {"through": f"m_{first}"}).status_code == 200
    settle(h)
    assert (len(h.push.sent), len(h.webpush.sent)) == before, "something pushed is still unread"
    assert h.post(f"/conversations/{cid}/read", {"through": f"m_{second}"}).status_code == 200
    settle(h)
    assert fcm(h, "tok-phone")[-1] == {"type": "cancel", "conversation_id": cid, "through": f"m_{second}"}
    v2_valid("CancelPush", fcm(h, "tok-phone")[-1])
    assert (len(h.push.sent), len(h.webpush.sent)) == (before[0] + 1, before[1]), "the phone only"
    h.post(f"/conversations/{cid}/unread")
    assert h.post(f"/conversations/{cid}/read", {"through": f"m_{second}"}).status_code == 200
    settle(h)
    assert len(h.push.sent) == before[0] + 1, "nothing was pushed since: nothing to withdraw"


def test_a_read_with_nothing_pushed_sends_nothing(h) -> None:
    devices(h)
    cid = conversation(h)
    active(h, cid)
    say(h, cid, "seen as it arrived")
    newest = h.store.messages.last_shown(cid)
    assert h.post(f"/conversations/{cid}/read", {"through": f"m_{newest.id}"}).status_code == 200
    settle(h)
    assert h.push.sent == [] and h.webpush.sent == []


def test_a_failed_turns_notice_is_pushed_and_other_notices_are_not(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    assert h.run(h.app.note, "main", cid, Notice("note", "Agent restarted"))
    assert h.run(h.app.note, "main", cid, Notice("compaction", "Compacted while idle"))
    assert h.run(h.app.note, "main", cid, Notice("failure", "Agent stalled: boom"))
    settle(h)
    assert [(d["body"], d["level"]) for d in fcm(h, "tok-phone")] == [("Agent stalled: boom", "needs_you")]


def test_a_gone_subscription_removes_the_device(h) -> None:
    devices(h)
    h.webpush.results[SUB] = "unregistered"
    say(h, conversation(h), "hi")
    assert sorted(d.device_id for d in h.store.devices.all()) == ["phone"]


def test_three_errors_mark_that_sender_failing_with_one_notice_and_a_success_clears_it(h) -> None:
    devices(h)
    cid = conversation(h)
    h.webpush.results[SUB] = "error"
    for text in ("one", "two"):
        say(h, cid, text)
    assert h.app.notifications.health() == {"fcm": "ok", "webpush": "ok"}
    say(h, cid, "three")
    assert h.app.notifications.health() == {"fcm": "ok", "webpush": "failing"}
    assert h.get("/sync").json()["server"]["push"] == {"fcm": "ok", "webpush": "failing"}
    assert h.store.devices.get("tab").push_errors == 3 and h.store.devices.get("phone").push_errors == 0
    discord = h.core.home
    eventually(lambda: discord.notify.await_count == 1)
    discord.notify.assert_awaited_once_with("main", notifications_module.WEBPUSH_FAILING_NOTICE, failure=True)
    assert h.app.outreach_ready(), "the phones can still be reached"
    say(h, cid, "four")
    assert discord.notify.await_count == 1  # once per streak
    h.webpush.results[SUB] = "ok"
    say(h, cid, "five")
    assert h.app.notifications.health()["webpush"] == "ok" and h.store.devices.get("tab").push_errors == 0


def test_outreach_needs_a_phone_that_can_ring_a_browser_alone_is_not_enough(h) -> None:
    """Reminders and calls must keep falling back to Discord when only a browser could be told."""
    assert not h.app.outreach_ready()  # nothing registered
    devices(h, phone=False)
    assert not h.app.outreach_ready(), "a browser cannot ring, and shows nothing while closed"
    h.store.devices.register("silent", kind="fcm", target="tok-s", name="Tablet", capabilities=["silent_push"])
    assert not h.app.outreach_ready(), "a device that cannot take calls"
    devices(h, tab=False)
    assert h.app.outreach_ready()  # a phone with calls
    h.app.notifications.failing.add("fcm")
    assert not h.app.outreach_ready(), "FCM is failing: the browser does not stand in for the phone"


def test_a_device_whose_sender_is_not_configured_is_skipped(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch)  # no Web Push on this instance
    try:
        devices(h)
        say(h, conversation(h), "hi")
        assert len(h.push.sent) == 1 and h.app.notifications.health() == {"fcm": "ok", "webpush": "none"}
        assert h.store.devices.get("tab") is not None
    finally:
        h.close()


def test_alans_own_message_withdraws_what_was_pushed_for_the_conversation(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    say(h, cid, "Which one?")
    r = h.post(f"/conversations/{cid}/messages", {"client_id": "c1c1c1c1-0000-4000-8000-000000000001", "text": "blue"})
    assert r.status_code == 201, r.text
    eventually(lambda: any(d["type"] == "cancel" for d in fcm(h, "tok-phone")))
    cancel = next(d for d in fcm(h, "tok-phone") if d["type"] == "cancel")
    assert cancel["conversation_id"] == cid


def test_a_reply_while_the_agent_still_works_in_the_background_is_unread_but_not_pushed(h) -> None:
    """Alan, 2026-12-11: a "still publishing, then I'll deploy" reply notified like a finished one. A reply while
    the conversation's process still runs a background task, or with a continuation pending, pushes nothing; the
    reply once that work is over pushes as usual."""
    devices(h, tab=False)
    cid = conversation(h)
    h.store.conversations.set_background(cid, [{"id": "b1", "description": "publish", "kind": "bash"}])
    say(h, cid, "The app is publishing now. Once it's out I'll deploy.")
    assert fcm(h, "tok-phone") == []
    assert h.app.v2.wire.conversations_by_id([cid])[cid]["attention"] == "needs_you"  # still unread
    h.store.conversations.set_background(cid, [])
    h.store.continuations.set(cid, "verify the deploy", due_at=time.time() + 3600)
    say(h, cid, "Deploying now.")
    assert fcm(h, "tok-phone") == []
    h.store.continuations.cancel(cid)
    say(h, cid, "Deployed and verified.")
    assert [d["body"] for d in fcm(h, "tok-phone")] == ["Deployed and verified."]


def test_a_reply_pushes_while_a_phone_call_holds_for_the_users_answer(h) -> None:
    """The call waits five minutes for him: the agent's reply that asks him cannot wait for the call to end."""
    devices(h, tab=False)
    cid = conversation(h)
    call = {"id": "p1", "description": "Phone call to Tony's", "kind": "phone_call"}
    h.store.conversations.set_background(cid, [call])
    say(h, cid, "Calling them now.")
    h.store.conversations.set_background(cid, [{**call, "waits_for_user": True}])
    say(h, cid, "They only have Sicilian, is that fine?")
    assert [d["body"] for d in fcm(h, "tok-phone")] == ["They only have Sicilian, is that fine?"]


def test_a_failure_still_pushes_while_background_work_runs(h) -> None:
    devices(h, tab=False)
    cid = conversation(h)
    h.store.conversations.set_background(cid, [{"id": "b1", "description": "publish", "kind": "bash"}])
    assert h.run(h.app.note, "main", cid, Notice("failure", "Agent stalled: boom"))
    settle(h)
    assert [d["body"] for d in fcm(h, "tok-phone")] == ["Agent stalled: boom"]
