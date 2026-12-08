"""Group D: schedules (spec section 7): a client reads, pauses, resumes and deletes them."""
import time

import pytest

from client import Client, top_level


def make(client: Client, topic_id: str, **extra) -> dict:
    return client.test("POST", "/schedule", {"topic_id": topic_id, "kind": "cron", "cron": "30 9 * * 1-5",
                                             "prompt": "Market open check", **extra}, expect=201).body


def child_of(sync: dict) -> tuple[dict, dict]:
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    return parent, next(c for c in sync["topics"] if c["parent_id"] == parent["id"])


@pytest.mark.needs("schedules")
def test_schedules_are_listed_by_topic_and_subtree(client: Client) -> None:
    sync = client.sync()
    parent, child = child_of(sync)
    other = next(t for t in top_level(sync) if t["id"] != parent["id"])
    a, b, c = make(client, parent["id"]), make(client, child["id"]), make(client, other["id"])

    def listed(**params: str) -> set[str]:
        return {s["id"] for s in client.get("/schedules", params=params or None, expect=200)["schedules"]}

    assert listed() == {a["id"], b["id"], c["id"]}
    assert listed(topic=parent["id"]) == {a["id"]}
    assert listed(topic=parent["id"], subtree="1") == {a["id"], b["id"]}
    assert {s["id"] for s in client.sync()["schedules"]} == {a["id"], b["id"], c["id"]}
    client.get("/schedules", params={"topic": "t_nowhere"}, expect=404)


@pytest.mark.needs("schedules", "changes")
def test_pause_and_resume_change_the_schedule_and_the_feed(client: Client) -> None:
    topic = top_level(client.sync())[0]
    s = make(client, topic["id"])
    assert s["state"] == "active" and s["next_fire_at"] is not None and s["paused_by"] is None
    cursor = client.sync()["seq"]
    paused = client.post(f"/schedules/{s['id']}/pause", expect=200).body
    assert paused["state"] == "paused" and paused["paused_by"] == "user" and paused["next_fire_at"] is None
    assert paused["seq"] > cursor
    again = client.post(f"/schedules/{s['id']}/pause", expect=200).body
    assert again["seq"] == paused["seq"], "pausing twice changes nothing"
    resumed = client.post(f"/schedules/{s['id']}/resume", expect=200).body
    assert resumed["state"] == "active" and resumed["paused_by"] is None and resumed["next_fire_at"] > time.time()
    items, _ = client.drain(cursor)
    states = [i["schedule"]["state"] for i in items if i["type"] == "schedule" and i["schedule"]["id"] == s["id"]]
    assert states[-1] == "active"
    client.post("/schedules/nope/pause", expect=404)
    client.post("/schedules/nope/resume", expect=404)


@pytest.mark.needs("schedules", "topics.close", "topics.reopen")
def test_a_schedule_its_closed_topic_paused_is_resumed_by_reopening_the_topic(client: Client) -> None:
    _, child = child_of(client.sync())
    s = make(client, child["id"])
    client.post(f"/topics/{child['id']}/close", expect=200)
    held = next(x for x in client.get("/schedules", params={"topic": child["id"]}, expect=200)["schedules"])
    assert held["id"] == s["id"] and held["state"] == "paused" and held["paused_by"] == "topic_closed"
    refused = client.post(f"/schedules/{s['id']}/resume", expect=409)
    assert refused["error"] == "topic_closed"
    client.post(f"/topics/{child['id']}/reopen", expect=200)
    back = next(x for x in client.get("/schedules", params={"topic": child["id"]}, expect=200)["schedules"])
    assert back["state"] == "active" and back["paused_by"] is None


@pytest.mark.needs("schedules", "changes")
def test_a_deleted_schedule_is_gone_and_the_feed_says_so(client: Client) -> None:
    topic = top_level(client.sync())[0]
    s = make(client, topic["id"])
    cursor = client.sync()["seq"]
    client.delete(f"/schedules/{s['id']}", expect=204)
    assert s["id"] not in {x["id"] for x in client.get("/schedules", expect=200)["schedules"]}
    items, _ = client.drain(cursor)
    assert [(i["kind"], i["id"]) for i in items if i["type"] == "deleted"] == [("schedule", s["id"])]
    client.delete(f"/schedules/{s['id']}", expect=404)
