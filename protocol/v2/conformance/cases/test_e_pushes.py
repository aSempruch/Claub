"""Group E: which pushes result (spec section 12). `GET /_test/pushes` lists what the target would have sent."""
import datetime
import time

import pytest

from client import Client, top_level

PHONE = {"kind": "fcm", "token": "fcm-token-1", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}
BROWSER = {"kind": "webpush", "name": "Chrome on macOS", "capabilities": [],
           "subscription": {"endpoint": "https://fcm.googleapis.com/fcm/send/1",
                            "keys": {"p256dh": "BN" + "a" * 85, "auth": "b" * 22}}}


def devices(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/tab", BROWSER, expect=200)


def said(client: Client, text: str = "hello", *, origin: str = "chat", topic_id: str | None = None,
         conversation_id: str | None = None, **extra) -> dict:
    """Output the agent sends unasked; the 201 body."""
    body = {"conversation_id": conversation_id} if conversation_id else {
        "topic_id": topic_id or top_level(client.sync())[0]["id"], "origin": origin}
    return client.test("POST", "/agent_message", {**body, "text": text, **extra}, expect=201).body


def pushes(client: Client, type_: str | None = None) -> list[dict]:
    sent = client.test("GET", "/pushes", expect=200)["pushes"]
    return [p for p in sent if type_ is None or p["payload"]["type"] == type_]


def to(client: Client, type_: str | None = None) -> list[str]:
    return sorted(p["device_id"] for p in pushes(client, type_))


def wait_pushes(client: Client, count: int, type_: str | None = None, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while True:
        got = pushes(client, type_)
        if len(got) >= count:
            return got
        assert time.monotonic() < deadline, f"wanted {count} pushes, got {got}"
        time.sleep(0.05)


def present(events, device_id: str, conversation_id: str | None, *, visible: bool = True, active: bool) -> None:
    events.send({"type": "presence", "device_id": device_id, "conversation_id": conversation_id, "visible": visible,
                 "active": active})
    events.until(lambda f: f["type"] == "presence_ack")


@pytest.mark.needs("devices", "pushes")
def test_an_agent_message_nobody_is_looking_at_is_pushed_once_to_every_device(client: Client) -> None:
    devices(client)
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    child = next(c for c in sync["topics"] if c["parent_id"] == parent["id"])
    made = said(client, "VT is the simplest choice.", topic_id=child["id"])
    sent = pushes(client)
    assert sorted((p["device_id"], p["kind"]) for p in sent) == [("phone", "fcm"), ("tab", "webpush")]
    assert sent[0]["payload"] == sent[1]["payload"] and sent[0]["ttl_s"] == 3600
    payload = sent[0]["payload"]
    conversation = made["conversation"]
    assert payload["type"] == "message" and payload["conversation_id"] == conversation["id"]
    assert (payload["topic_id"], payload["topic_title"], payload["title"]) == (child["id"], child["title"], conversation["title"])
    assert payload["topic_path"] == f"{parent['title']} › {child['title']}"
    assert payload["topic_colors"] == ",".join(p["color"] for p in conversation["topic_path"])
    assert (payload["message_id"], payload["seq"]) == (made["message"]["id"], str(made["message"]["seq"]))
    assert (payload["body"], payload["level"], payload["silent"], payload["unread"]) == (
        "VT is the simplest choice.", "needs_you", "0", "1")


@pytest.mark.needs("devices", "pushes")
def test_every_agent_message_is_pushed_with_its_level_and_the_unread_count(client: Client) -> None:
    """A schedule's output is `unread`, not `needs_you`, and is pushed all the same (a phone shows it as a bubble)."""
    devices(client)
    brief = said(client, "Market open: flat.", origin="schedule")["conversation"]["id"]
    said(client, "Close: up.", conversation_id=brief)
    phone = [p["payload"] for p in pushes(client) if p["device_id"] == "phone"]
    assert [(p["level"], p["unread"], p["body"]) for p in phone] == [
        ("unread", "1", "Market open: flat."), ("unread", "2", "Close: up.")]


@pytest.mark.needs("devices", "pushes", "send", "run")
def test_a_turns_reply_is_pushed_and_alans_own_message_never_is(client: Client) -> None:
    devices(client)
    made = client.start("Which fund?", top_level(client.sync())[0]["id"])
    client.wait_idle(made["conversation"]["id"])
    sent = wait_pushes(client, 2)
    assert sorted(p["device_id"] for p in sent) == ["phone", "tab"]
    assert {p["payload"]["body"] for p in sent} == {"echo: Which fund?"}


@pytest.mark.needs("devices", "pushes", "send", "run")
def test_a_failed_turn_is_pushed_as_needing_alan(client: Client) -> None:
    devices(client)
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "fail", "text": "Agent stalled: boom"}]})
    made = client.start("Try it", top_level(client.sync())[0]["id"])
    client.wait_idle(made["conversation"]["id"])
    sent = wait_pushes(client, 2)
    assert {(p["payload"]["type"], p["payload"]["level"]) for p in sent} == {("message", "needs_you")}


@pytest.mark.needs("devices", "pushes")
def test_notices_that_are_not_failures_are_never_pushed(client: Client) -> None:
    devices(client)
    cid = said(client, "hi")["conversation"]["id"]
    said(client, "Compacted while idle", conversation_id=cid, role="notice", kind="note")
    assert len(pushes(client)) == 2, "the first message only"


@pytest.mark.needs("devices", "pushes", "presence", "events")
def test_an_open_untouched_tab_gets_no_push_and_silences_nobody(client: Client) -> None:
    devices(client)
    cid = said(client, "first")["conversation"]["id"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        present(events, "tab", cid, active=False)
        said(client, "second", conversation_id=cid)
        assert to(client) == ["phone", "phone", "tab"]


@pytest.mark.needs("devices", "pushes", "presence", "events", "read_marks")
def test_while_alan_uses_a_device_showing_it_nobody_is_pushed_and_what_he_read_never_is(client: Client) -> None:
    devices(client)
    made = said(client, "first")
    cid = made["conversation"]["id"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        present(events, "tab", cid, active=True)
        second = said(client, "second", conversation_id=cid)["message"]["id"]
        assert len(pushes(client, "message")) == 2, "nobody is pushed while he reads it"
        client.post(f"/conversations/{cid}/read", {"through": second}, expect=200)
        present(events, "tab", None, active=True)  # he went elsewhere in the app
        time.sleep(0.3)
        assert len(pushes(client, "message")) == 2, "he read it there: nothing to tell anyone"


@pytest.mark.needs("devices", "pushes", "presence", "events")
def test_a_message_held_while_he_was_active_is_pushed_once_he_no_longer_is(client: Client) -> None:
    """A touch just before a reply must not swallow its notification: it is pushed when he stops being active
    on the conversation without having read it (he stopped touching, the device shows something else, its
    socket closed, or 30 s passed)."""
    devices(client)
    cid = said(client, "first")["conversation"]["id"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        present(events, "tab", cid, active=True)
        said(client, "second", conversation_id=cid)
        assert len(pushes(client, "message")) == 2
        present(events, "tab", cid, active=False)  # still on screen, no longer touched
        sent = wait_pushes(client, 3, "message")
        assert (sent[-1]["device_id"], sent[-1]["payload"]["body"]) == ("phone", "second"), "the tab shows it"

        present(events, "tab", cid, active=True)
        said(client, "third", conversation_id=cid)
        said(client, "fourth", conversation_id=cid)
        assert len(pushes(client, "message")) == 3
    # the socket closed: only the newest held message is pushed, with the count of what is unread
    sent = wait_pushes(client, 5, "message")
    assert sorted(p["device_id"] for p in sent[3:]) == ["phone", "tab"]
    assert {(p["payload"]["body"], p["payload"]["unread"]) for p in sent[3:]} == {("fourth", "4")}


@pytest.mark.needs("devices", "pushes", "presence", "events", "clock")
def test_active_lapses_30_seconds_after_the_last_touch(client: Client) -> None:
    devices(client)
    cid = said(client, "first")["conversation"]["id"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        present(events, "tab", cid, active=True)
        said(client, "second", conversation_id=cid)
        client.test("POST", "/clock", {"advance_s": 20}, expect=200)
        time.sleep(0.2)
        assert len(pushes(client, "message")) == 2, "still active"
        client.test("POST", "/clock", {"advance_s": 15}, expect=200)
        sent = wait_pushes(client, 3, "message")
        assert (sent[-1]["device_id"], sent[-1]["payload"]["body"]) == ("phone", "second"), "the tab still shows it"


@pytest.mark.needs("devices", "pushes", "presence", "events")
def test_two_tabs_of_one_browser_keep_their_own_presence(client: Client) -> None:
    devices(client)
    cid = said(client, "first")["conversation"]["id"]
    with client.events() as showing:
        showing.until(lambda f: f["type"] == "caught_up")
        present(showing, "tab", cid, active=False)
        with client.events() as elsewhere:
            elsewhere.until(lambda f: f["type"] == "caught_up")
            present(elsewhere, "tab", None, active=True)
        time.sleep(0.2)  # the other tab closed: this one still shows the conversation
        said(client, "second", conversation_id=cid)
        assert to(client, "message") == ["phone", "phone", "tab"]


@pytest.mark.needs("devices", "pushes", "presence", "events")
def test_a_hidden_window_shows_nothing(client: Client) -> None:
    devices(client)
    cid = said(client, "first")["conversation"]["id"]
    with client.events() as events:
        events.until(lambda f: f["type"] == "caught_up")
        present(events, "tab", cid, visible=False, active=True)
        said(client, "second", conversation_id=cid)
        assert len(pushes(client)) == 4


@pytest.mark.needs("devices", "pushes", "topics.patch")
def test_a_muted_topic_pushes_no_messages_and_the_mute_is_inherited(client: Client) -> None:
    devices(client)
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    child = next(c for c in sync["topics"] if c["parent_id"] == parent["id"])
    client.patch(f"/topics/{parent['id']}", {"settings": {"notify": "none"}}, expect=200)
    said(client, "muted here", topic_id=parent["id"])
    said(client, "and below", topic_id=child["id"])
    assert pushes(client) == []
    client.patch(f"/topics/{child['id']}", {"settings": {"notify": "needs_you"}}, expect=200)
    said(client, "a schedule's output: only unread", topic_id=child["id"], origin="schedule")
    assert pushes(client) == []
    said(client, "a reply: it needs you", topic_id=child["id"])
    assert to(client) == ["phone", "tab"]
    other = next(t for t in top_level(sync) if t["id"] != parent["id"])
    said(client, "another topic is not muted", topic_id=other["id"])
    assert len(pushes(client)) == 4


@pytest.mark.needs("devices", "pushes", "read_marks")
def test_reading_elsewhere_withdraws_the_push_once_where_a_silent_push_is_taken(client: Client) -> None:
    devices(client)
    made = said(client, "one")
    cid, first = made["conversation"]["id"], made["message"]["id"]
    second = said(client, "two", conversation_id=cid)["message"]["id"]
    client.post(f"/conversations/{cid}/read", {"through": first}, expect=200)
    assert pushes(client, "cancel") == [], "something pushed is still unread"
    client.post(f"/conversations/{cid}/read", {"through": second}, expect=200)
    cancels = wait_pushes(client, 1, "cancel")
    assert [(p["device_id"], p["payload"]) for p in cancels] == [
        ("phone", {"type": "cancel", "conversation_id": cid, "through": second})], "a browser cannot take a silent push"
    client.post(f"/conversations/{cid}/unread", expect=200)
    client.post(f"/conversations/{cid}/read", {"through": second}, expect=200)
    time.sleep(0.2)
    assert len(pushes(client, "cancel")) == 1, "nothing was pushed since: nothing to withdraw"


@pytest.mark.needs("devices", "pushes", "read_marks")
def test_a_read_with_nothing_pushed_withdraws_nothing(client: Client) -> None:
    made = said(client, "before any device")
    devices(client)
    client.post(f"/conversations/{made['conversation']['id']}/read", {"through": made["message"]["id"]}, expect=200)
    time.sleep(0.2)
    assert pushes(client) == []


@pytest.mark.needs("devices", "pushes")
def test_quiet_hours_make_a_message_silent_on_the_phone_and_drop_it_for_the_browser(client: Client) -> None:
    devices(client)
    now = datetime.datetime.now(datetime.timezone.utc)
    hour = datetime.timedelta(hours=1)
    quiet = {"start": (now - hour).strftime("%H:%M"), "end": (now + hour).strftime("%H:%M"), "ceiling": "bubble",
             "timezone": "UTC"}
    assert client.patch("/settings", {"quiet_hours": quiet}, expect=200)["quiet_hours"] == quiet
    said(client, "late")
    assert [(p["device_id"], p["payload"]["silent"]) for p in pushes(client)] == [("phone", "1")]
    client.patch("/settings", {"quiet_hours": None}, expect=200)
    said(client, "morning")
    assert to(client) == ["phone", "phone", "tab"]


@pytest.mark.needs("devices", "pushes")
def test_a_reminder_is_pushed_at_its_step_and_a_quiet_one_only_where_nothing_need_show(client: Client) -> None:
    devices(client)
    topic = top_level(client.sync())[0]
    nag = client.test("POST", "/reminder", {"topic_id": topic["id"], "text": "Stretch", "step": "nag", "top_step": "nag"},
                      expect=201).body
    sent = pushes(client)
    assert sorted(p["device_id"] for p in sent) == ["phone", "tab"], "the carrying message is not pushed as a message"
    payload = sent[0]["payload"]
    assert (payload["type"], payload["reminder_id"], payload["step"], payload["body"], payload["one_off"]) == (
        "reminder", nag["id"], "nag", "Stretch", "0")
    assert payload["conversation_id"] == nag["conversation_id"] and payload["message_id"].startswith("m_")
    client.test("POST", "/reminder", {"topic_id": topic["id"], "text": "Water", "step": "quiet", "top_step": "nag",
                                      "reminder": False}, expect=201)
    quiet = [p for p in pushes(client) if p["payload"].get("body") == "Water"]
    assert [(p["device_id"], p["payload"]["step"], p["payload"]["one_off"]) for p in quiet] == [("phone", "quiet", "1")]


@pytest.mark.needs("devices", "pushes", "topics.patch")
def test_a_muted_topic_still_gets_its_reminders(client: Client) -> None:
    devices(client)
    topic = top_level(client.sync())[0]
    client.patch(f"/topics/{topic['id']}", {"settings": {"notify": "none"}}, expect=200)
    client.test("POST", "/reminder", {"topic_id": topic["id"], "text": "Stretch", "step": "bubble"}, expect=201)
    assert to(client, "reminder") == ["phone", "tab"]


@pytest.mark.needs("devices", "pushes")
def test_an_android_release_is_published_served_and_pushed_to_phones_that_update(client: Client) -> None:
    """2.9: `PUT /android/release`, `GET` it and its APK; only a newer one replaces it; `update` goes to `app_update`."""
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/updater", {**PHONE, "token": "fcm-token-2", "capabilities": ["app_update"]}, expect=200)
    assert client.get("/android/release").status == 404
    apk = b"PK\x03\x04 an apk" * 100
    headers = {"Content-Type": "application/vnd.android.package-archive"}
    made = client.put("/android/release", params={"version_code": "7", "version_name": "0.2.7"}, content=apk,
                      headers=headers, expect=200).body
    assert (made["version_code"], made["version_name"], made["size"]) == (7, "0.2.7", len(apk))
    assert client.get("/android/release", expect=200).body == made
    assert client.get("/android/release/apk", expect=200).content == apk
    stale = client.put("/android/release", params={"version_code": "7", "version_name": "again"}, content=b"x",
                       headers=headers)
    assert stale.status == 409 and stale.body["error"] == "stale_release"
    deadline = time.time() + 5
    while not pushes(client, "update") and time.time() < deadline:
        time.sleep(0.05)
    assert [(p["device_id"], p["payload"]) for p in pushes(client, "update")] == [
        ("updater", {"type": "update", "version_code": "7", "app_id": "com.asempruch.claub"})]


@pytest.mark.needs("devices", "pushes")
def test_each_app_has_its_own_android_release(client: Client) -> None:
    """2.30: `?app_id=` keeps one release per app; no app_id is Claub's; `GET /android/releases` lists them all."""
    client.put("/devices/updater", {**PHONE, "token": "fcm-token-3", "capabilities": ["app_update"]}, expect=200)
    headers = {"Content-Type": "application/vnd.android.package-archive"}
    notes = client.put("/android/release", params={"version_code": "3", "version_name": "1.3", "app_id": "com.example.notes",
                                                   "label": "Notes"}, content=b"notes apk", headers=headers, expect=200).body
    assert (notes["app_id"], notes["label"], notes["version_code"]) == ("com.example.notes", "Notes", 3)
    # Another app's version_code does not count against Claub's, nor Claub's against it.
    claub = client.put("/android/release", params={"version_code": "2", "version_name": "0.2.2"}, content=b"claub apk",
                       headers=headers, expect=200).body
    assert claub["app_id"] == "com.asempruch.claub"
    assert client.get("/android/release", params={"app_id": "com.example.notes"}, expect=200).body == notes
    assert client.get("/android/release/apk", params={"app_id": "com.example.notes"}, expect=200).content == b"notes apk"
    assert client.get("/android/release/apk", expect=200).content == b"claub apk"
    assert client.get("/android/release", params={"app_id": "com.example.other"}).status == 404
    assert client.get("/android/release", params={"app_id": "not a package"}).status == 400
    assert client.get("/android/releases", expect=200).body == {"releases": [claub, notes]}
    deadline = time.time() + 5
    while len(pushes(client, "update")) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert {p["payload"]["app_id"] for p in pushes(client, "update")} == {"com.example.notes", "com.asempruch.claub"}
