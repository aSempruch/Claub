"""Group G: a day replayed from the feed equals a bootstrap (plan step 4, review focus 2).

A seeded random sequence of operations, outside writes and restarts included, is applied; then a client that
applied every feed item from cursor 0 must hold exactly what a fresh `GET /sync` plus each conversation's
message pages say. The client rule for what the feed carries beyond the bootstrap: a conversation is on Home
while `live` or `pinned`, a reminder while open or snoozed, a schedule while active or paused. Each slice adds
its operations; slice 7 adds deletion.
"""
import random
import time

import pytest

from client import Client, new_client_id, top_level

SEED = 20261114


def _replay(client: Client) -> dict:
    """What a client holds after applying every item from cursor 0, in order."""
    items, _ = client.drain(0)
    held: dict = {"topic": {}, "conversation": {}, "message": {}, "reminder": {}, "schedule": {}}
    for item in items:
        kind = item["type"]
        if kind == "deleted":
            held.get(item["kind"], {}).pop(item["id"], None)
        elif kind in ("pins", "settings"):
            held[kind] = item[kind]
        else:
            held[kind][item[kind]["id"]] = item[kind]
    return held


def _bootstrap(client: Client) -> tuple[dict, dict[str, list[dict]]]:
    sync = client.sync()
    pages: dict[str, list[dict]] = {}
    for c in sync["conversations"]:
        msgs, before = [], None
        while True:
            page = client.messages(c["id"], limit=200, **({"before": before} if before else {}))
            msgs = page["messages"] + msgs
            if not page["has_before"]:
                break
            before = page["messages"][0]["id"]
        pages[c["id"]] = msgs
    return sync, pages


def _settled(client: Client) -> None:
    """Every conversation idle, and a moment for the last writes (titles, the reply's show) to land."""
    deadline = time.monotonic() + 30
    while True:
        convs = client.get("/conversations", params={"scope": "all", "limit": 200}, expect=200)["conversations"]
        if all(c["run"] == "idle" for c in convs):
            break
        assert time.monotonic() < deadline, "turns never ended"
        time.sleep(0.1)
    time.sleep(0.5)


def _compare(client: Client) -> None:
    _settled(client)
    held = _replay(client)
    sync, pages = _bootstrap(client)
    assert held["topic"] == {t["id"]: t for t in sync["topics"]}
    home = {cid: c for cid, c in held["conversation"].items() if c["live"] or c["pinned"]}
    assert home == {c["id"]: c for c in sync["conversations"]}
    for cid, messages in pages.items():
        replayed = sorted((m for m in held["message"].values() if m["conversation_id"] == cid), key=lambda m: m["order"])
        assert replayed == messages, cid
    assert {r["id"]: r for r in held["reminder"].values() if r["state"] in ("open", "snoozed")} == {
        r["id"]: r for r in sync["reminders"]}
    assert {s["id"]: s for s in held["schedule"].values() if s["state"] in ("active", "paused")} == {
        s["id"]: s for s in sync["schedules"]}
    assert held.get("pins", sync["pins"]) == sync["pins"] and held.get("settings", sync["settings"]) == sync["settings"]


def _day(client: Client, rng: random.Random, steps: int, *, clock: bool) -> None:
    tops = top_level(client.sync())
    convs: list[str] = []
    for _ in range(steps):
        op = rng.choice(["start", "send", "agent", "rename", "interrupt", "restart"] + (["clock"] * 2 if clock else []))
        topic = rng.choice(tops)["id"]
        if op == "start" or not convs:
            client.test("POST", "/script", {"conversation_id": None, "turns": [
                {"outcome": rng.choice(["reply", "reply", "fail", "silent"]), "run_s": rng.choice([0.1, 0.3])}]},
                expect=200)
            convs.append(client.start(f"day {len(convs)}", topic)["conversation"]["id"])
        elif op == "send":
            cid = rng.choice(convs)
            client.post(f"/conversations/{cid}/messages", {"client_id": new_client_id(), "text": "and then?"}, expect=201)
        elif op == "agent":
            target = rng.choice(convs + [None])
            body = {"conversation_id": target} if target else {"topic_id": topic, "origin": "schedule"}
            made = client.test("POST", "/agent_message", {**body, "text": "brief"}, expect=201)
            convs.append(made["conversation"]["id"])
        elif op == "rename":
            client.test("POST", "/admin", {"argv": ["rename", topic, f"Renamed {rng.randint(0, 99)}"]}, expect=200)
        elif op == "interrupt":
            client.post(f"/conversations/{rng.choice(convs)}/interrupt", expect=200)
        elif op == "restart":
            _settled(client)
            client.test("POST", "/restart", expect=200)
        elif op == "clock":
            client.test("POST", "/clock", {"advance_s": rng.choice([600, 3600, 30000])}, expect=200)
        time.sleep(rng.choice([0, 0.05]))


@pytest.mark.needs("sync", "changes", "send", "run", "interrupt", "admin", "restart")
def test_a_day_without_the_clock_replayed_equals_a_bootstrap(client: Client) -> None:
    _day(client, random.Random(SEED), 25, clock=False)
    _compare(client)


@pytest.mark.needs("sync", "changes", "send", "run", "interrupt", "admin", "restart", "clock", "read_marks")
def test_a_day_replayed_equals_a_bootstrap(client: Client) -> None:
    """With the clock moving: conversations leave the live list after 24 hours, as feed items (the sweep)."""
    _day(client, random.Random(SEED + 1), 30, clock=True)
    _compare(client)
