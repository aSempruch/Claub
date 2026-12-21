"""Quiet topics (protocol 2.43): a topic's ``quiet`` setting, separate from ``ephemeral``. Its conversations'
replies count for nothing (no unread attention, so no badge and no push) and the apps leave them out of Recent;
they are kept. Read live, so turning it on or off reaches the conversations already there."""
from __future__ import annotations

import pytest

from tests.fakes import V2Harness, v2_valid
from tests.test_ephemeral import _child, _set
from tests.test_notifications_service import conversation, devices, fcm, say


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch, webpush=True)
    yield harness
    harness.close()


def _conv(h, cid: str) -> dict:
    c = h.get(f"/conversations/{cid}").json()
    v2_valid("Conversation", c)
    return c


def test_the_setting_takes_true_or_false_and_children_inherit_it(h) -> None:
    coach = _child(h, h.topic(), "Coach")
    r = h.client.patch(f"/app/v2/topics/{coach}", headers=h.headers, json={"settings": {"quiet": "yes"}})
    assert r.status_code == 400 and r.json()["details"]["key"] == "quiet"
    _set(h, coach, quiet=True)
    chats = _child(h, coach, "Chats")
    loud = _child(h, coach, "Loud", quiet=False)
    assert h.get(f"/topics/{chats}").json()["resolved"]["quiet"]["value"] is True
    assert h.store.topics.resolve(chats).quiet is True
    made = {t: conversation(h, topic_id=t) for t in (coach, chats, loud, h.topic())}
    assert [_conv(h, made[t])["quiet"] for t in (coach, chats, loud, h.topic())] == [True, True, False, False]


def test_a_quiet_ones_reply_is_not_unread_and_pushes_nothing_but_it_is_kept(h) -> None:
    devices(h)
    chats = _child(h, h.topic(), "Chats", quiet=True)
    cid = conversation(h, topic_id=chats)
    say(h, cid, "She wrote back.")
    c = _conv(h, cid)
    assert (c["attention"], c["unread"], c["quiet"], c["ephemeral"]) == ("none", 1, True, False)
    assert fcm(h, "tok-phone") == []
    assert h.store.conversations.expired(now=c["last_activity_at"] + 10 * 86400) == []


def test_turning_it_on_or_off_reaches_the_conversations_already_there_through_the_feed(h) -> None:
    chats = _child(h, h.topic(), "Chats")
    cid = conversation(h, topic_id=chats)
    say(h, cid, "She wrote back.")
    assert _conv(h, cid)["attention"] != "none"
    after = h.get("/sync").json()["seq"]
    _set(h, h.topic(), quiet=True)  # an ancestor: inherited
    items = h.get(f"/changes?after={after}").json()["items"]
    changed = [i["conversation"] for i in items if i.get("type") == "conversation" and i["conversation"]["id"] == cid]
    assert changed and changed[-1]["quiet"] is True and changed[-1]["attention"] == "none", items
    _set(h, chats, quiet=False)
    assert _conv(h, cid)["attention"] != "none" and _conv(h, cid)["quiet"] is False


def test_ephemeral_alone_no_longer_silences_replies(h) -> None:
    devices(h)
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = conversation(h, topic_id=home)
    say(h, cid, "The lights are off.")
    c = _conv(h, cid)
    assert (c["ephemeral"], c["quiet"]) == (True, False) and c["attention"] != "none"
    assert len(fcm(h, "tok-phone")) == 1
