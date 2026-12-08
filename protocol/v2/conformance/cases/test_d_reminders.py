"""Group D: reminders (spec section 7): the list, the actions, and the topic's ceiling."""
import time

import pytest

from client import Client, top_level

PHONE = {"kind": "fcm", "token": "fcm-token-1", "name": "Pixel 9", "capabilities": ["calls", "bubbles", "silent_push"]}
BROWSER = {"kind": "webpush", "name": "Chrome on macOS", "capabilities": [],
           "subscription": {"endpoint": "https://fcm.googleapis.com/fcm/send/1",
                            "keys": {"p256dh": "BN" + "a" * 85, "auth": "b" * 22}}}


def remind(client: Client, text: str = "Take the bins out", **extra) -> dict:
    body = extra if "conversation_id" in extra or "topic_id" in extra else {
        "topic_id": top_level(client.sync())[0]["id"], **extra}
    return client.test("POST", "/reminder", {"text": text, **body}, expect=201).body


def pushes(client: Client, type_: str) -> list[dict]:
    return [p for p in client.test("GET", "/pushes", expect=200)["pushes"] if p["payload"]["type"] == type_]


@pytest.mark.needs("reminders")
def test_reminders_are_listed_open_or_all(client: Client) -> None:
    a, b = remind(client), remind(client, "Water the plants")
    assert a["state"] == "open" and a["reminder"] is True and a["topic_id"] == top_level(client.sync())[0]["id"]
    done = client.post(f"/reminders/{b['id']}/actions", {"action": "done"}, expect=200).body
    assert done["state"] == "done" and done["outcomes"][-1]["event"] == "done"
    assert [r["id"] for r in client.get("/reminders", expect=200)["reminders"]] == [a["id"]]
    everything = client.get("/reminders", params={"state": "all"}, expect=200)["reminders"]
    assert {r["id"] for r in everything} == {a["id"], b["id"]}
    assert [r["id"] for r in client.sync()["reminders"]] == [a["id"]]
    client.get("/reminders", params={"state": "some"}, expect=400)


@pytest.mark.needs("reminders", "changes", "attention")
def test_an_action_changes_the_reminder_and_its_conversations_attention_in_the_feed(client: Client) -> None:
    r = remind(client)
    cid = r["conversation_id"]
    assert "reminder" in client.conversation(cid)["attention_reasons"]
    cursor = client.sync()["seq"]
    snoozed = client.post(f"/reminders/{r['id']}/actions", {"action": "snooze", "seconds": 600}, expect=200).body
    assert snoozed["state"] == "snoozed" and snoozed["snoozed_until"] > time.time() + 500
    assert snoozed["outcomes"][-1]["event"] == "snoozed"
    waiting = client.conversation(cid)
    assert "reminder" not in waiting["attention_reasons"] and waiting["pending"]["kind"] == "snooze"
    done = client.post(f"/reminders/{r['id']}/actions", {"action": "done"}, expect=200).body
    assert done["state"] == "done" and done["snoozed_until"] is None
    items, _ = client.drain(cursor)
    states = [i["reminder"]["state"] for i in items if i["type"] == "reminder"]
    assert states[-1] == "done"
    assert any(i["type"] == "conversation" and i["conversation"]["id"] == cid
               and i["conversation"]["pending"] is None for i in items)
    again = client.post(f"/reminders/{r['id']}/actions", {"action": "skip"}, expect=200).body
    assert again["state"] == "done", "a closed reminder stays as it is"
    client.post("/reminders/r_nope/actions", {"action": "done"}, expect=404)
    client.post(f"/reminders/{r['id']}/actions", {"action": "snooze", "seconds": 0}, expect=400)
    client.post(f"/reminders/{r['id']}/actions", {"action": "replied"}, expect=400, raw=True)


@pytest.mark.needs("reminders")
def test_seeing_a_one_off_closes_it_and_declining_a_reminder_snoozes_it(client: Client) -> None:
    once = remind(client, "The parcel arrived", reminder=False)
    seen = client.post(f"/reminders/{once['id']}/actions", {"action": "seen"}, expect=200).body
    assert seen["state"] == "done" and seen["outcomes"][-1]["event"] == "seen"
    r = remind(client)
    kept = client.post(f"/reminders/{r['id']}/actions", {"action": "seen"}, expect=200).body
    assert kept["state"] == "open" and kept["outcomes"][-1]["event"] == "seen"
    declined = client.post(f"/reminders/{r['id']}/actions", {"action": "decline"}, expect=200).body
    assert declined["state"] == "snoozed" and declined["outcomes"][-1]["event"] == "declined"


@pytest.mark.needs("reminders", "devices", "pushes")
def test_acting_on_a_reminder_withdraws_it_from_the_devices(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/tab", BROWSER, expect=200)
    r = remind(client)
    sent = pushes(client, "reminder")
    assert sorted(p["device_id"] for p in sent) == ["phone", "tab"]
    payload = sent[0]["payload"]
    assert payload["reminder_id"] == r["id"] and payload["conversation_id"] == r["conversation_id"]
    assert payload["topic_id"] == r["topic_id"] and payload["step"] == "bubble" and payload["one_off"] == "0"
    carrier = client.messages(r["conversation_id"])["messages"][-1]
    assert carrier["reminder_id"] == r["id"] and payload["message_id"] == carrier["id"]
    client.post(f"/reminders/{r['id']}/actions", {"action": "done"}, expect=200)
    cancels = pushes(client, "cancel")
    assert [(p["device_id"], p["payload"]) for p in cancels] == [("phone", {"type": "cancel", "reminder_id": r["id"]})]


@pytest.mark.needs("reminders", "devices", "pushes", "topics.patch")
def test_a_reminder_is_no_louder_than_its_topics_ceiling(client: Client) -> None:
    client.put("/devices/phone", PHONE, expect=200)
    client.put("/devices/tab", BROWSER, expect=200)
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    child = next(c for c in sync["topics"] if c["parent_id"] == parent["id"])
    client.patch(f"/topics/{parent['id']}", {"settings": {"ceiling": "quiet"}}, expect=200)
    assert client.get(f"/topics/{child['id']}", expect=200)["resolved"]["ceiling"] == {
        "value": "quiet", "from": parent["id"]}
    remind(client, "Rebalance", topic_id=child["id"], step="nag", top_step="nag")
    sent = pushes(client, "reminder")
    assert [(p["device_id"], p["payload"]["step"]) for p in sent] == [("phone", "quiet")], \
        "a quiet step goes only to a device that can show nothing"
