"""Ephemeral conversations (protocol 2.32, schema 21): a topic's ``ephemeral`` setting, Keep, and the expiry."""
from __future__ import annotations

import time
import uuid

import pytest

from claude_assistant.ephemeral import remove_transcripts
from claude_assistant.store.conversations import EPHEMERAL_S
from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _child(h, parent: str, title: str, **settings) -> str:
    r = h.post("/topics", {"parent_id": parent, "title": title, **({"settings": settings} if settings else {})})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _set(h, topic: str, **settings) -> None:
    r = h.client.patch(f"/app/v2/topics/{topic}", headers=h.headers, json={"settings": settings})
    assert r.status_code == 200, r.text


def _started(h, topic: str, text: str = "turn off the lights") -> str:
    cid = h.post("/conversations", {"topic_id": topic, "client_id": str(uuid.uuid4()), "text": text}
                 ).json()["conversation"]["id"]
    deadline = time.monotonic() + 10
    while h.get(f"/conversations/{cid}").json()["run"] != "idle":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return cid


def _age(h, cid: str, seconds: float = EPHEMERAL_S + 60) -> None:
    then = time.time() - seconds
    h.store.db.execute("UPDATE conversations SET last_activity_at=?, updated_at=? WHERE id=?", (then, then, cid))


def test_the_setting_takes_true_or_false_and_children_inherit_it(h) -> None:
    home = _child(h, h.topic(), "Home")
    r = h.client.patch(f"/app/v2/topics/{home}", headers=h.headers, json={"settings": {"ephemeral": "yes"}})
    assert r.status_code == 400 and r.json()["details"]["key"] == "ephemeral"
    _set(h, home, ephemeral=True)
    below = _child(h, home, "Lights")
    kept = _child(h, home, "Projects", ephemeral=False)
    assert h.get(f"/topics/{below}").json()["resolved"]["ephemeral"]["value"] is True
    made = {t: h.get(f"/conversations/{_started(h, t)}").json() for t in (home, below, kept, h.topic())}
    for conversation in made.values():
        v2_valid("Conversation", conversation)
    assert [made[t]["ephemeral"] for t in (home, below, kept, h.topic())] == [True, True, False, False]


def test_turning_the_setting_off_leaves_the_conversations_it_made(h) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = _started(h, home)
    _set(h, home, ephemeral=False)
    assert h.get(f"/conversations/{cid}").json()["ephemeral"] is True
    assert h.get(f"/conversations/{_started(h, home)}").json()["ephemeral"] is False


def test_keep_makes_it_an_ordinary_conversation_and_stamps_it(h) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = _started(h, home)
    before = h.store.conversations.get(cid).seq
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": False})
    assert r.status_code == 200 and r.json()["ephemeral"] is False and r.json()["seq"] > before
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": "no"})
    assert r.status_code == 400
    _age(h, cid)
    h.run(h.app.v2.sweep_once)
    assert h.store.conversations.get(cid) is not None


def test_the_sweep_deletes_a_quiet_one_with_its_transcripts_and_says_so_in_the_feed(h, tmp_path) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = _started(h, home)
    fresh = _started(h, home)
    ordinary = _started(h, h.topic())
    session = h.store.sessions.current_id(cid) or "s-1"
    h.store.sessions.set(cid, session, "/claub/workspace")
    projects = tmp_path / "claude-home" / "projects"
    (projects / "-claub-workspace" / session / "subagents").mkdir(parents=True)
    (projects / "-claub-workspace" / f"{session}.jsonl").write_text("{}\n")
    (projects / "-claub-workspace" / "other.jsonl").write_text("{}\n")
    after = h.get("/sync").json()["seq"]
    for c in (cid, ordinary):
        _age(h, c)
    h.run(h.app.v2.sweep_once)
    assert h.store.conversations.get(cid) is None
    assert h.store.conversations.get(fresh) is not None and h.store.conversations.get(ordinary) is not None
    assert h.store.db.one("SELECT count(*) FROM messages WHERE conversation_id=?", (cid,))[0] == 0
    assert not (projects / "-claub-workspace" / f"{session}.jsonl").exists()
    assert not (projects / "-claub-workspace" / session).exists()
    assert (projects / "-claub-workspace" / "other.jsonl").exists()
    items = h.get(f"/changes?after={after}").json()["items"]
    assert any(i.get("type") == "deleted" and i.get("id") == cid for i in items), items
    assert h.get(f"/conversations/{cid}").status_code == 404


def test_one_still_going_on_waits(h) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    busy, pinned, reminded = (_started(h, home) for _ in range(3))
    h.store.db.execute("UPDATE conversations SET state='running' WHERE id=?", (busy,))
    r = h.post("/pins", {"kind": "conversation", "id": pinned})
    assert r.status_code in (200, 201), r.text
    now = time.time()
    h.store.db.execute(
        "INSERT INTO reminders(id, topic_id, conversation_id, text, reminder, step, top_step, state, created_at,"
        " updated_at, outcomes, call_attempts) VALUES ('r1', ?, ?, 'x', 1, 'bubble', 'bubble', 'open', ?, ?, '[]', 0)",
        (home, reminded, now, now))
    for c in (busy, pinned, reminded):
        _age(h, c)
    assert h.store.conversations.expired() == []
    h.store.db.execute("UPDATE reminders SET state='done' WHERE id='r1'")
    assert [c.id for c in h.store.conversations.expired()] == [reminded]
    h.run(h.app.v2.sweep_once)
    assert h.store.conversations.get(reminded) is None
    assert h.store.db.one("SELECT count(*) FROM reminders WHERE id='r1'")[0] == 0


def test_only_local_claude_transcripts_named_by_a_plain_session_id_go(tmp_path) -> None:
    projects = tmp_path / "projects"
    (projects / "a").mkdir(parents=True)
    for name in ("s1.jsonl", "s2.jsonl", "x.jsonl"):
        (projects / "a" / name).write_text("")
    gone = remove_transcripts([("s1", None, "claude"), ("s2", None, "codex"), ("*", None, "claude"),
                               ("../a/x", None, "claude")], projects)
    assert gone == 1
    assert sorted(p.name for p in (projects / "a").iterdir()) == ["s2.jsonl", "x.jsonl"]


def _title_settles(h, cid: str, want: str) -> dict:
    deadline = time.monotonic() + 5
    while (c := h.get(f"/conversations/{cid}").json())["title"] != want:
        assert time.monotonic() < deadline, c["title"]
        time.sleep(0.02)
    return c


def test_an_ephemeral_one_keeps_its_first_words_as_its_title_until_it_is_kept(h) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = _started(h, home, "Turn off all the lights")
    ordinary = _started(h, h.topic(), "Turn off all the lights")
    _title_settles(h, ordinary, "Drill pick")
    time.sleep(0.2)  # the generated title would have come by now
    c = h.get(f"/conversations/{cid}").json()
    assert c["title"] == "Turn off all the lights" and c["title_provisional"] is True
    h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": False})
    assert _title_settles(h, cid, "Drill pick")["title_provisional"] is False


def test_keeping_one_renamed_by_hand_leaves_its_name(h) -> None:
    home = _child(h, h.topic(), "Home", ephemeral=True)
    cid = _started(h, home)
    h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"title": "Porch light"})
    h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": False})
    time.sleep(0.2)
    assert h.get(f"/conversations/{cid}").json()["title"] == "Porch light"


def test_its_replies_count_unless_its_topic_is_quiet_and_keep_makes_them_count(h) -> None:
    """Since 2.43 ``ephemeral`` is only how long it lives; ``quiet`` (test_quiet.py) is whether replies count. A kept
    one is ordinary in every way (Alan, 2026-12-28), and making it ephemeral again gives it back to its topic."""
    home = _child(h, h.topic(), "Home", ephemeral=True)
    assert h.get(f"/conversations/{_started(h, home)}").json()["attention"] == "needs_you"
    _set(h, home, quiet=True)
    cid = _started(h, home)
    c = h.get(f"/conversations/{cid}").json()
    assert c["unread"] >= 1 and c["attention"] == "none" and c["bucket"] != "needs_you"
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": False})
    assert r.status_code == 200 and (r.json()["quiet"], r.json()["attention"]) == (False, "needs_you")
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"ephemeral": True})
    assert (r.json()["quiet"], r.json()["attention"]) == (True, "none")
