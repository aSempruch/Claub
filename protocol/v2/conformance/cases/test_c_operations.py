"""Group C: topic and conversation operations, their refusals, Idempotency-Key, the outside writer (spec section 7)."""
import time
import uuid

import pytest

from client import Client, new_client_id, open_topic, top_level


def _child(client: Client, parent: dict, title: str = "Trips", **extra) -> dict:
    return client.post("/topics", {"parent_id": parent["id"], "title": title, **extra}, expect=201).body


@pytest.mark.needs("topics.create")
def test_a_new_topic_goes_last_among_its_siblings(client: Client) -> None:
    parent = open_topic(client.sync())
    a, b = _child(client, parent, "A"), _child(client, parent, "B")
    assert (a["parent_id"], a["state"], a["locked"]) == (parent["id"], "open", False)
    assert b["position"] == a["position"] + 1
    assert client.get(f"/topics/{a['id']}", expect=200).body == a


@pytest.mark.needs("topics.create", "topics.close")
def test_create_under_a_closed_parent_is_409(client: Client) -> None:
    parent = _child(client, open_topic(client.sync()))
    client.post(f"/topics/{parent['id']}/close", expect=200)
    r = client.post("/topics", {"parent_id": parent["id"], "title": "Late"})
    assert r.status == 409 and r["error"] == "parent_closed"


@pytest.mark.needs("topics.patch")
def test_patch_null_clears_the_topics_own_value_and_children_inherit_again(client: Client) -> None:
    parent = open_topic(client.sync())
    child = _child(client, parent, settings={"effort": "low"})
    assert child["resolved"]["effort"] == {"value": "low", "from": child["id"]}
    patched = client.patch(f"/topics/{child['id']}", {"settings": {"effort": None}, "title": "Trips 2026"},
                           expect=200).body
    assert "effort" not in patched["settings"] and patched["resolved"]["effort"]["from"] != child["id"]
    assert patched["title"] == "Trips 2026"
    r = client.patch(f"/topics/{child['id']}", {"settings": {"ceiling": "loudest"}}, raw=True)
    assert r.status == 400 and r["error"] == "bad_setting" and r["details"]["key"] == "ceiling"


@pytest.mark.needs("topics.patch", "topics.log")
def test_the_log_is_newest_first_and_names_the_caller(client: Client) -> None:
    child = _child(client, open_topic(client.sync()))
    client.patch(f"/topics/{child['id']}", {"locked": True}, expect=200)
    client.patch(f"/topics/{child['id']}", {"title": "Renamed"}, expect=200)
    entries = client.get(f"/topics/{child['id']}/log", expect=200)["entries"]
    assert [e["action"] for e in entries[:3]] == ["rename", "lock", "create"]
    assert entries[0]["before"] == "Trips" and entries[0]["after"] == "Renamed"
    assert entries[0]["actor"] == "dev"


@pytest.mark.needs("topics.move")
def test_move_into_itself_or_below_is_409_cycle_and_reorder_keeps_positions_dense(client: Client) -> None:
    parent = open_topic(client.sync())
    a, b, c = (_child(client, parent, t) for t in "ABC")
    below = _child(client, a, "Below A")
    for target in (a, below):
        r = client.post(f"/topics/{a['id']}/move", {"parent_id": target["id"], "before_id": None})
        assert r.status == 409 and r["error"] == "cycle"
    moved = client.post(f"/topics/{c['id']}/move", {"parent_id": parent["id"], "before_id": a["id"]}, expect=200).body
    assert moved["restarts"] == 0
    siblings = sorted((t for t in client.sync()["topics"] if t["parent_id"] == parent["id"]), key=lambda t: t["position"])
    assert [t["position"] for t in siblings] == list(range(len(siblings)))
    titles = [t["title"] for t in siblings]
    assert titles.index("C") + 1 == titles.index("A") and titles.index("A") + 1 == titles.index("B")


@pytest.mark.needs("topics.move", "topics.create")
def test_a_child_moves_to_another_parent_below_the_same_top(client: Client) -> None:
    parent = open_topic(client.sync())
    a, b = _child(client, parent, "A"), _child(client, parent, "B")
    moved = client.post(f"/topics/{b['id']}/move", {"parent_id": a["id"], "before_id": None}, expect=200)["topic"]
    assert moved["parent_id"] == a["id"] and moved["position"] == 0


@pytest.mark.needs("topics.close", "topics.reopen", "run")
def test_close_takes_conversations_out_and_reopen_restores_only_what_it_closed(client: Client) -> None:
    parent = open_topic(client.sync())
    child = _child(client, parent)
    sub = _child(client, child, "Sub")
    cid = client.start("in the child", child["id"])["conversation"]["id"]
    client.wait_idle(cid)
    closed = client.post(f"/topics/{child['id']}/close", expect=200)["closed"]
    assert set(closed) == {child["id"], sub["id"]}
    conv = client.conversation(cid)
    assert conv["closed"] and not conv["live"] and conv["bucket"] is None
    assert cid not in {c["id"] for c in client.sync()["conversations"]}
    assert conv["trashed_at"] is None, "closed with its topic is not the trash"
    r = client.post(f"/conversations/{cid}/messages", {"client_id": new_client_id(), "text": "hello?"})
    assert r.status == 409 and r["error"] == "topic_closed"
    r = client.post(f"/topics/{sub['id']}/reopen")
    assert r.status == 409 and r["error"] == "parent_closed"
    reopened = client.post(f"/topics/{child['id']}/reopen", expect=200)["reopened"]
    assert set(reopened) == {child["id"], sub["id"]} and client.conversation(cid)["closed"] is False


@pytest.mark.needs("topics.close", "run")
def test_close_interrupts_a_running_turn_first(client: Client) -> None:
    child = _child(client, open_topic(client.sync()))
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 5.0}]}, expect=200)
    cid = client.start("long", child["id"])["conversation"]["id"]
    client.wait_conversation(cid, lambda c: c["run"] == "running")
    client.post(f"/topics/{child['id']}/close", expect=200)
    done = client.wait_idle(cid, timeout=15)
    assert done["closed"] is True, "it stays closed after its turn ends"


@pytest.mark.needs("topics.close")
def test_the_root_cannot_close_or_move(client: Client) -> None:
    sync = client.sync()
    root = next(t for t in sync["topics"] if t["root"])
    assert client.post(f"/topics/{root['id']}/close").status == 400
    other = top_level(sync)[0]
    assert client.post(f"/topics/{root['id']}/move", {"parent_id": other["id"], "before_id": None}).status in (400, 409)


@pytest.mark.needs("conversations.patch")
def test_patch_a_conversations_title_and_model(client: Client) -> None:
    cid = client.start("hello", open_topic(client.sync())["id"])["conversation"]["id"]
    c = client.patch(f"/conversations/{cid}", {"title": "Greetings", "model_override": "opus"}, expect=200).body
    assert (c["title"], c["title_provisional"], c["model_override"]) == ("Greetings", False, "opus")
    c = client.patch(f"/conversations/{cid}", {"model_override": None}, expect=200).body
    assert c["model_override"] is None


def test_a_new_conversation_starts_on_the_model_it_was_given(client: Client) -> None:
    """2.21: ``model_override`` on ``POST /conversations``, before its first turn."""
    topic = open_topic(client.sync())["id"]
    assert client.start("hello", topic, model_override="opus")["conversation"]["model_override"] == "opus"
    assert client.start("hello", topic)["conversation"]["model_override"] is None


def test_a_conversation_made_in_an_ephemeral_topic_is_ephemeral_until_kept(client: Client) -> None:
    """2.32: the topic setting ``ephemeral`` makes its new conversations ephemeral; ``PATCH ephemeral: false`` keeps one."""
    topic = open_topic(client.sync())["id"]
    child = client.post("/topics", {"parent_id": topic, "title": "Quick ones"}, expect=201).body["id"]
    assert client.patch(f"/topics/{child}", {"settings": {"ephemeral": "yes"}}, expect=400).body["details"]["key"] == "ephemeral"
    client.patch(f"/topics/{child}", {"settings": {"ephemeral": True}}, expect=200)
    started = client.start("lights off", child)["conversation"]
    assert started["ephemeral"] is True
    assert client.start("hello", topic)["conversation"]["ephemeral"] is False
    kept = client.patch(f"/conversations/{started['id']}", {"ephemeral": False}, expect=200).body
    assert kept["ephemeral"] is False


def test_a_kept_conversation_is_not_quiet_in_a_quiet_topic(client: Client) -> None:
    """``PATCH ephemeral: false`` makes an ordinary conversation, whose replies count whatever its topic's ``quiet``."""
    topic = open_topic(client.sync())["id"]
    child = client.post("/topics", {"parent_id": topic, "title": "Quiet quick ones"}, expect=201).body["id"]
    client.patch(f"/topics/{child}", {"settings": {"ephemeral": True, "quiet": True}}, expect=200)
    started = client.start("call the plumber", child)["conversation"]
    assert started["quiet"] is True
    assert client.patch(f"/conversations/{started['id']}", {"ephemeral": False}, expect=200).body["quiet"] is False


def test_a_conversation_effort_override(client: Client) -> None:
    """2.23: ``effort_override`` on ``POST /conversations`` and ``PATCH /conversations/{id}``."""
    topic = open_topic(client.sync())["id"]
    started = client.start("hello", topic, effort_override="high")["conversation"]
    assert started["effort_override"] == "high"
    patched = client.patch(f"/conversations/{started['id']}", {"effort_override": "low"}, expect=200).body
    assert patched["effort_override"] == "low"
    cleared = client.patch(f"/conversations/{started['id']}", {"effort_override": None}, expect=200).body
    assert cleared["effort_override"] is None


@pytest.mark.needs("conversations.patch")
def test_a_conversations_voice_model_is_set_and_cleared_apart_from_its_model(client: Client) -> None:
    """2.4: the model its calls run on."""
    cid = client.start("hello", open_topic(client.sync())["id"])["conversation"]["id"]
    c = client.patch(f"/conversations/{cid}", {"voice_model_override": "sonnet"}, expect=200).body
    assert (c["voice_model_override"], c["model_override"]) == ("sonnet", None)
    c = client.patch(f"/conversations/{cid}", {"model_override": "opus"}, expect=200).body
    assert (c["voice_model_override"], c["model_override"]) == ("sonnet", "opus")
    c = client.patch(f"/conversations/{cid}", {"voice_model_override": None}, expect=200).body
    assert (c["voice_model_override"], c["model_override"]) == (None, "opus")


@pytest.mark.needs("conversations.move", "topics.create")
def test_a_conversation_moves_to_another_topic_and_says_whether_it_restarts(client: Client) -> None:
    parent = open_topic(client.sync())
    cid = client.start("hello", parent["id"])["conversation"]["id"]
    client.wait_idle(cid)
    before = client.messages(cid)["messages"]
    child = _child(client, parent)
    moved = client.post(f"/conversations/{cid}/move", {"topic_id": child["id"]}, expect=200).body
    assert moved["conversation"]["topic_id"] == child["id"] and moved["restart"] is False
    assert [s["id"] for s in moved["conversation"]["topic_path"]][-1] == child["id"]
    assert client.messages(cid)["messages"] == before, "its messages stay"


@pytest.mark.needs("conversations.promote")
def test_promote_makes_a_child_topic_and_moves_the_conversation_into_it(client: Client) -> None:
    parent = open_topic(client.sync())
    cid = client.start("a big plan", parent["id"])["conversation"]["id"]
    made = client.post(f"/conversations/{cid}/promote", {"title": "Big plan"}, expect=201).body
    assert made["topic"]["parent_id"] == parent["id"] and made["topic"]["title"] == "Big plan"
    assert made["conversation"]["topic_id"] == made["topic"]["id"]


def _topic(client: Client, tid: str) -> dict:
    return next(t for t in client.sync()["topics"] if t["id"] == tid)


@pytest.mark.needs("conversations.trash", "conversations.list", "run")
def test_trash_interrupts_lists_it_apart_and_a_send_restores_it(client: Client) -> None:
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [{"outcome": "reply", "run_s": 5.0}]}, expect=200)
    cid = client.start("long", topic["id"])["conversation"]["id"]
    client.wait_conversation(cid, lambda c: c["run"] == "running")
    trashed = client.post(f"/conversations/{cid}/trash", expect=200).body
    assert trashed["trashed_at"] is not None and trashed["closed"] is False and trashed["live"] is False
    client.wait_idle(cid, timeout=15)
    assert (_topic(client, topic["id"]).get("older"), _topic(client, topic["id"]).get("trashed")) == (0, 1)
    listed = lambda scope: [c["id"] for c in client.get(  # noqa: E731
        "/conversations", params={"topic": topic["id"], "scope": scope}, expect=200)["conversations"]]
    assert cid in listed("trash") and cid not in listed("all") and cid not in listed("live")
    client.send(cid, "again")
    assert client.conversation(cid)["trashed_at"] is None, "a message restores it"
    assert _topic(client, topic["id"]).get("trashed") == 0
    client.wait_idle(cid)
    client.post(f"/conversations/{cid}/trash", expect=200)
    restored = client.post(f"/conversations/{cid}/restore", expect=200).body
    assert restored["trashed_at"] is None and restored["live"] is True
    assert cid not in listed("trash")


@pytest.mark.needs("conversations.clear")
def test_clear_keeps_the_messages(client: Client) -> None:
    cid = client.start("hello", open_topic(client.sync())["id"])["conversation"]["id"]
    client.wait_idle(cid)
    before = client.messages(cid)["messages"]
    assert client.post(f"/conversations/{cid}/clear", expect=200)["id"] == cid
    assert client.messages(cid)["messages"] == before


@pytest.mark.needs("conversations.compact")
def test_compact_marks_where_the_summary_starts(client: Client) -> None:
    cid = client.start("hello", open_topic(client.sync())["id"])["conversation"]["id"]
    client.wait_idle(cid)
    assert client.post(f"/conversations/{cid}/compact", expect=202)["id"] == cid
    deadline = time.monotonic() + 10
    while not [m for m in client.messages(cid)["messages"] if m["kind"] == "compaction"]:
        assert time.monotonic() < deadline, "no compaction notice"
        time.sleep(0.05)


@pytest.mark.needs("idempotency", "topics.create", "conversations.promote")
def test_a_repeated_key_returns_the_first_response_and_the_same_key_on_another_path_is_409(client: Client) -> None:
    parent = open_topic(client.sync())
    key = {"Idempotency-Key": str(uuid.uuid4())}
    first = client.post("/topics", {"parent_id": parent["id"], "title": "Once"}, headers=key, expect=201).body
    again = client.post("/topics", {"parent_id": parent["id"], "title": "Once"}, headers=key, expect=201).body
    assert again == first
    assert sum(1 for t in client.sync()["topics"] if t["title"] == "Once") == 1
    cid = client.start("x", parent["id"])["conversation"]["id"]
    r = client.post(f"/conversations/{cid}/promote", {"title": "Other"}, headers=key)
    assert r.status == 409


@pytest.mark.needs("admin", "topics.read")
def test_an_outside_writer_reaches_the_feed(client: Client) -> None:
    topic = open_topic(client.sync())
    cursor = client.sync()["seq"]
    r = client.test("POST", "/admin", {"argv": ["set", topic["id"], "effort=low"]}, expect=200).body
    assert r["exit"] == 0, r
    items, _ = client.drain(cursor)
    changed = [i["topic"] for i in items if i["type"] == "topic" and i["topic"]["id"] == topic["id"]]
    assert changed and changed[-1]["settings"]["effort"] == "low"


@pytest.mark.needs("prepare", "topics.create", "topics.close", "run")
def test_prepare_shows_nothing_and_the_next_conversation_runs_as_usual(client: Client) -> None:
    """2.33: `POST /topics/{id}/prepare` stores and shows nothing; a conversation started after it runs as usual."""
    sync = client.sync()
    assert "prepare" in sync["server"]["capabilities"]
    topic = open_topic(sync)
    r = client.post(f"/topics/{topic['id']}/prepare", expect=200).body
    assert isinstance(r["prepared"], bool) and (r["expires_at"] is None) == (not r["prepared"])
    if r["prepared"]:
        assert r["expires_at"] > time.time() - 5
    items, _ = client.drain(sync["seq"])
    assert items == [] and client.sync()["conversations"] == sync["conversations"]
    started = client.start("lights off", topic["id"])
    assert client.wait_idle(started["conversation"]["id"])["topic_id"] == topic["id"]
    root = next(t for t in sync["topics"] if t["parent_id"] is None)
    assert client.post(f"/topics/{root['id']}/prepare").status == 400
    assert client.post("/topics/t_nope404/prepare").status == 404
    closed = _child(client, topic, "Gone")
    client.post(f"/topics/{closed['id']}/close", expect=200)
    r = client.post(f"/topics/{closed['id']}/prepare")
    assert r.status == 409 and r["error"] == "topic_closed"
