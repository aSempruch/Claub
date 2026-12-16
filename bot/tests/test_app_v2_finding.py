"""Protocol v2, slice 4: search, schedules, reminders, and the reminder ceiling as a topic setting."""
from __future__ import annotations

import time

import pytest

from claude_assistant.reach import Step
from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _conversation(h: V2Harness, topic_id: str, title: str, *texts: str, origin: str = "chat", shown: bool = True) -> str:
    cid = h.store.conversations.create(topic_id, origin, link=("app", None), title=title).id
    for text in texts:
        h.store.messages.record(cid, "agent", origin, shown=text if shown else None, said=text)
    return cid


# --- Search ---


def test_hits_rank_the_topic_then_its_ancestors_then_the_rest_open_before_closed(h) -> None:
    main, research = h.topic(), h.topic("research")
    child = h.store.topics.create_child(main, "Trips", actor="test")
    gone = h.store.topics.create_child(research, "Old", actor="test")
    in_child = _conversation(h, child.id, "Rome", "the pantheon is free on sundays")
    in_main = _conversation(h, main, "General", "pantheon tickets")
    in_research = _conversation(h, research, "Reading", "a book on the pantheon")
    in_closed = _conversation(h, gone.id, "Past", "pantheon, long ago")
    h.store.topics.close(gone.id, actor="test")
    r = h.get("/search", params={"q": "pantheon", "topic": child.id})
    assert r.status_code == 200, r.text
    v2_valid("SearchResponse", r.json())
    hits = r.json()["hits"]
    assert [x["conversation_id"] for x in hits] == [in_child, in_main, in_research, in_closed]
    first = hits[0]
    assert first["kind"] == "message" and first["topic_id"] == child.id and first["title"] == "Rome"
    assert first["role"] == "agent" and "«pantheon»" in first["snippet"] and first["message_id"].startswith("m_")
    # subtree limits; subtree=0 is the topic alone; a conversation limits to itself
    under = h.get("/search", params={"q": "pantheon", "topic": main, "subtree": "1"}).json()["hits"]
    assert [x["conversation_id"] for x in under] == [in_main, in_child]
    alone = h.get("/search", params={"q": "pantheon", "topic": main, "subtree": "0"}).json()["hits"]
    assert [x["conversation_id"] for x in alone] == [in_main]
    one = h.get("/search", params={"q": "pantheon", "conversation": in_research}).json()["hits"]
    assert [x["conversation_id"] for x in one] == [in_research]


def test_a_hit_opens_in_place_with_around(h) -> None:
    cid = _conversation(h, h.topic(), "Long", *[f"line {i}" for i in range(30)], "the needle is here",
                        *[f"more {i}" for i in range(30)])
    hit = h.get("/search", params={"q": "needle"}).json()["hits"][0]
    page = h.get(f"/conversations/{cid}/messages", params={"around": hit["message_id"], "limit": 5}).json()
    assert hit["message_id"] in [m["id"] for m in page["messages"]] and page["has_before"] and page["has_after"]


def test_a_message_that_was_never_shown_or_is_in_no_app_conversation_is_not_a_hit(h) -> None:
    _conversation(h, h.topic(), "Hidden", "the zebra crossing", shown=False)
    other = h.store.conversations.create(h.topic(), "chat", link=("discord", "555")).id
    h.store.messages.record(other, "agent", "chat", shown="zebra in discord", said="zebra in discord")
    assert h.get("/search", params={"q": "zebra"}).json()["hits"] == []


def test_search_finds_notes_pages_and_checks_its_parameters(h) -> None:
    main = h.topic()
    h.store.db.execute("INSERT INTO notes(topic_id, path, heading, text) VALUES (?, 'memory/funds.md', 'Roth', "
                       "'a total market fund is cheap')", (main,))
    for i in range(5):
        _conversation(h, main, f"Talk {i}", f"which fund number {i}")
    body = h.get("/search", params={"q": "fund", "limit": 3}).json()
    v2_valid("SearchResponse", body)
    note = body["hits"][0]
    assert note["kind"] == "note" and note["path"] == "memory/funds.md" and note["heading"] == "Roth"
    assert note["topic_id"] == main and note["conversation_id"] is None and "«fund»" in note["snippet"]
    assert len(body["hits"]) == 3 and body["next"]
    rest = h.get("/search", params={"q": "fund", "limit": 3, "cursor": body["next"]}).json()
    assert len(rest["hits"]) == 3 and rest["next"] is None
    assert {x["kind"] for x in h.get("/search", params={"q": "fund", "kinds": "message"}).json()["hits"]} == {"message"}
    assert {x["kind"] for x in h.get("/search", params={"q": "fund", "kinds": "note"}).json()["hits"]} == {"note"}
    assert h.get("/search").status_code == 400
    assert h.get("/search", params={"q": "fund", "kinds": "tweet"}).status_code == 400
    assert h.get("/search", params={"q": "fund", "cursor": "x"}).status_code == 400
    assert h.get("/search", params={"q": "fund", "topic": "t_none"}).status_code == 404
    assert h.get("/search", params={"q": "\"", "limit": 3}).json() == {"hits": [], "next": None}


def test_when_no_message_holds_every_term_any_term_will_do(h) -> None:
    cid = _conversation(h, h.topic(), "Pets", "the cat sat")
    assert [x["conversation_id"] for x in h.get("/search", params={"q": "cat dog"}).json()["hits"]] == [cid]


# --- Schedules ---


def _schedule(h: V2Harness, topic_id: str, **kw):
    at = time.time() + 3600
    return h.store.schedules.create(topic_id, kind="cron", cron="30 9 * * 1-5", prompt="Market open", fire_at=at,
                                    next_fire_at=at, **kw)


def test_without_schedules_the_app_lists_none_and_refuses_their_endpoints(tmp_path, monkeypatch) -> None:
    """``schedules.enabled: false``: one made before it was turned off neither shows nor changes."""
    h = V2Harness(tmp_path, monkeypatch, config={"schedules_enabled": False})
    try:
        s = _schedule(h, h.topic())
        assert h.get("/sync").json()["schedules"] == []
        for response in (h.get("/schedules"), h.post(f"/schedules/{s.id}/pause"), h.post(f"/schedules/{s.id}/resume"),
                         h.client.delete(f"/app/v2/schedules/{s.id}", headers=h.headers)):
            assert response.status_code == 503 and response.json()["error"] == "unavailable"
        assert h.store.schedules.get(s.id).state == "active"
    finally:
        h.close()


def test_schedules_are_listed_by_topic_and_subtree(h) -> None:
    main = h.topic()
    child = h.store.topics.create_child(main, "Trips", actor="test")
    a, b, c = _schedule(h, main), _schedule(h, child.id), _schedule(h, h.topic("research"))
    h.store.schedules.set_state(c.id, "done")
    body = h.get("/schedules").json()
    v2_valid("SchedulesResponse", body)
    assert {s["id"] for s in body["schedules"]} == {a.id, b.id}
    assert [s["id"] for s in h.get("/schedules", params={"topic": main}).json()["schedules"]] == [a.id]
    both = h.get("/schedules", params={"topic": main, "subtree": "1"}).json()["schedules"]
    assert {s["id"] for s in both} == {a.id, b.id}
    assert h.get("/schedules", params={"topic": "t_none"}).status_code == 404


def test_pause_disarms_and_resume_arms_again(h) -> None:
    s = _schedule(h, h.topic())
    before = h.store.feed.newest()
    paused = h.post(f"/schedules/{s.id}/pause")
    assert paused.status_code == 200, paused.text
    v2_valid("Schedule", paused.json())
    assert paused.json()["state"] == "paused" and paused.json()["paused_by"] == "user"
    assert paused.json()["next_fire_at"] is None and paused.json()["seq"] > before
    assert h.store.schedules.due(time.time() + 10 * 86400) == []
    assert h.post(f"/schedules/{s.id}/pause").json()["seq"] == paused.json()["seq"]  # twice changes nothing
    resumed = h.post(f"/schedules/{s.id}/resume").json()
    assert resumed["state"] == "active" and resumed["paused_by"] is None and resumed["next_fire_at"] > time.time()
    assert h.post("/schedules/nope/pause").status_code == 404
    assert h.post("/schedules/nope/resume").status_code == 404


def test_resume_does_not_rearm_a_schedule_its_closed_topic_paused(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    s = _schedule(h, child.id)
    h.store.topics.close(child.id, actor="test")
    listed = h.get("/schedules", params={"topic": child.id}).json()["schedules"][0]
    assert listed["state"] == "paused" and listed["paused_by"] == "topic_closed"
    r = h.post(f"/schedules/{s.id}/resume")
    assert r.status_code == 409 and r.json()["error"] == "topic_closed"
    assert h.store.schedules.get(s.id).state == "paused"


def test_a_resumed_one_shot_keeps_its_own_time(h) -> None:
    at = time.time() + 500
    s = h.store.schedules.create(h.topic(), kind="once", prompt="Call mum", fire_at=at, next_fire_at=at + 3)
    h.post(f"/schedules/{s.id}/pause")
    resumed = h.post(f"/schedules/{s.id}/resume").json()
    assert resumed["fire_at"] == at and resumed["next_fire_at"] >= at


def test_delete_removes_the_schedule_and_says_so_in_the_feed(h) -> None:
    s = _schedule(h, h.topic())
    before = h.store.feed.newest()
    assert h.client.delete(f"/app/v2/schedules/{s.id}", headers=h.headers).status_code == 204
    assert h.store.schedules.get(s.id) is None
    items = h.get("/changes", params={"after": before}).json()["items"]
    assert {"type": "deleted", "kind": "schedule", "id": s.id} in [{k: i[k] for k in ("type", "kind", "id")}
                                                                   for i in items if i["type"] == "deleted"]
    assert h.client.delete(f"/app/v2/schedules/{s.id}", headers=h.headers).status_code == 404


# --- Reminders ---


def _reminder(h: V2Harness, cid: str, text: str = "Take the bins out", *, step: Step = Step.BUBBLE,
              top: Step = Step.NAG, reminder: bool = True):
    agent = h.store.topics.agent_of(h.store.conversations.get(cid).topic_id)
    return h.reach.create(agent, cid, text, step, top, reminder)


def test_reminders_are_listed_open_or_all(h) -> None:
    cid = _conversation(h, h.topic(), "Chores", "hello")
    a, b = _reminder(h, cid), _reminder(h, cid, "Water the plants")
    h.run(h.core.reach_engine.reminder_action, b.id, "done")
    body = h.get("/reminders").json()
    v2_valid("RemindersResponse", body)
    assert [r["id"] for r in body["reminders"]] == [a.id]
    assert body["reminders"][0]["topic_id"] == h.topic() and body["reminders"][0]["conversation_id"] == cid
    assert {r["id"] for r in h.get("/reminders", params={"state": "all"}).json()["reminders"]} == {a.id, b.id}
    assert h.get("/reminders", params={"state": "some"}).status_code == 400


def test_a_reminder_action_changes_the_reminder_and_the_conversations_attention_in_the_feed(h) -> None:
    cid = _conversation(h, h.topic(), "Chores", "hello")
    r = _reminder(h, cid)
    assert "reminder" in h.get(f"/conversations/{cid}").json()["attention_reasons"]
    before = h.store.feed.newest()
    snoozed = h.post(f"/reminders/{r.id}/actions", {"action": "snooze", "seconds": 600})
    assert snoozed.status_code == 200, snoozed.text
    v2_valid("Reminder", snoozed.json())
    assert snoozed.json()["state"] == "snoozed" and snoozed.json()["snoozed_until"] > time.time() + 500
    done = h.post(f"/reminders/{r.id}/actions", {"action": "done"}).json()
    assert done["state"] == "done" and done["outcomes"][-1]["event"] == "done"
    items = h.get("/changes", params={"after": before}).json()["items"]
    assert any(i["type"] == "reminder" and i["reminder"]["state"] == "done" for i in items)
    assert any(i["type"] == "conversation" and i["conversation"]["id"] == cid
               and "reminder" not in i["conversation"]["attention_reasons"] for i in items)
    assert h.post(f"/reminders/{r.id}/actions", {"action": "done"}).json()["state"] == "done"  # already closed
    assert h.post("/reminders/r_none/actions", {"action": "done"}).status_code == 404
    for bad in ({"action": "replied"}, {"action": "snooze", "seconds": 0}, {"action": "snooze", "seconds": "x"}, {}):
        assert h.post(f"/reminders/{r.id}/actions", bad).status_code == 400, bad


# --- The ceiling is a topic setting ---


def test_a_reminder_belongs_to_its_conversations_topic_and_follows_it(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    cid = _conversation(h, child.id, "Rome", "hello")
    r = _reminder(h, cid)
    assert h.reach.get(r.id).topic_id == child.id and h.reach.get(r.id).agent == "main"
    h.reach.update(h.reach.get(r.id))
    assert h.reach.get(r.id).topic_id == child.id
    other = h.store.topics.create_child(h.topic(), "Chores", actor="test")
    h.store.conversations.move(cid, other.id)
    assert h.reach.get(r.id).topic_id == other.id
    assert [x["id"] for x in h.core.reach_engine.reminder_outcomes("main")] == [r.id]


def test_the_ceiling_is_the_topics_resolved_setting(h) -> None:
    main = h.topic()
    child = h.store.topics.create_child(main, "Trips", actor="test")
    assert h.reach.ceiling(child.id) is Step.NAG
    h.store.topics.set_setting(main, "ceiling", "call", actor="test")
    assert h.reach.ceiling(child.id) is Step.CALL and h.reach.ceiling(h.topic("research")) is Step.NAG
    h.store.topics.set_setting(child.id, "ceiling", "quiet", actor="test")
    assert h.reach.ceiling(child.id) is Step.QUIET
    r = _reminder(h, _conversation(h, child.id, "Rome", "hello"))
    assert h.reach.get(r.id).ceiling is Step.QUIET


def test_a_message_reaches_the_user_no_louder_than_its_topic_allows(h, monkeypatch) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    h.store.topics.set_setting(child.id, "ceiling", "quiet", actor="test")
    cid = _conversation(h, child.id, "Rome", "hello")
    monkeypatch.setattr(h.app, "outreach_ready", lambda: True)
    r = h.run(h.core.reach_engine.reach_user, "main", "Check in for the flight", step=Step.NAG, reminder=True, top_step=None,
              conversation=cid)
    assert r.step is Step.QUIET and r.top_step is Step.NAG and r.conversation_id == cid


def test_the_default_ceiling_can_be_set_and_every_topic_inherits_it(h) -> None:
    main = h.topic()
    before = h.get(f"/topics/{main}").json()
    assert before["resolved"]["ceiling"] == {"value": "nag", "from": None}
    r = h.client.patch("/app/v2/settings", json={"default_ceiling": "call"}, headers=h.headers)
    assert r.status_code == 200, r.text
    v2_valid("Settings", r.json())
    assert r.json()["default_ceiling"] == "call" and h.get("/settings").json()["default_ceiling"] == "call"
    after = h.get(f"/topics/{main}").json()
    assert after["resolved"]["ceiling"] == {"value": "call", "from": None} and after["seq"] > before["seq"]
    assert h.reach.ceiling(main) is Step.CALL
    assert h.client.patch("/app/v2/settings", json={"default_ceiling": "loud"}, headers=h.headers).status_code == 400
