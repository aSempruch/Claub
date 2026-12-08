"""Gaps the web and Android clients found between the fake and the server (2026-11-15)."""
import hashlib

import pytest

from client import Client, open_topic, top_level

NO_FILE = '"' + hashlib.sha1(b"").hexdigest() + '"'


@pytest.mark.needs("schedules.summary")
@pytest.mark.parametrize(("cron", "words"), [
    ("30 9 * * 1-5", "Weekdays 9:30"),
    ("0 7 * * *", "Daily 7:00"),
    ("0 10 * * 0,6", "Weekends 10:00"),
    ("15 8 1 * *", "Monthly on the 1st, 8:15"),
    ("*/15 * * * *", "Every 15 minutes"),
    ("5 4 * 2 *", "Cron 5 4 * 2 *"),
])
def test_a_schedule_summary_is_words_on_both(client: Client, cron: str, words: str) -> None:
    topic = top_level(client.sync())[0]
    made = client.test("POST", "/schedule", {"topic_id": topic["id"], "kind": "cron", "cron": cron,
                                             "prompt": "brief"}, expect=201).body
    assert made["summary"] == words


@pytest.mark.needs("sync")
def test_the_test_agent_message_refuses_the_root(client: Client) -> None:
    root = next(t for t in client.sync()["topics"] if t["root"])
    r = client.test("POST", "/agent_message", {"topic_id": root["id"], "text": "where?"})
    assert r.status == 400 and r["error"] == "bad_request"


@pytest.mark.needs("sync")
def test_the_roots_title_is_empty_clients_use_root(client: Client) -> None:
    roots = [t for t in client.sync()["topics"] if t["root"]]
    assert len(roots) == 1 and roots[0]["title"] == ""


@pytest.mark.needs("instructions")
def test_instructions_need_if_match_even_with_no_file_and_stop_at_4kb(client: Client) -> None:
    topic = open_topic(client.sync())
    path = f"/topics/{topic['id']}/instructions"
    got = client.get(path, expect=200)
    assert got.headers["etag"] == NO_FILE and got.content == b"" and "x-claub-over-cap" not in got.headers
    md = {"Content-Type": "text/markdown"}
    assert client.put(path, content="# Trips\n", headers=md).status == 412, "If-Match is required, also for no file"
    put = client.put(path, content="# Trips\n", headers={**md, "If-Match": NO_FILE}, expect=200)
    assert put.headers["etag"] != NO_FILE and put.content == b"# Trips\n"
    over = client.put(path, content="x" * 4097, headers={**md, "If-Match": put.headers["etag"]})
    assert over.status == 413 and over["error"] == "too_large"


@pytest.mark.needs("instructions", "capabilities_switch")
def test_without_the_instructions_capability_the_endpoint_is_unavailable(client: Client) -> None:
    caps = client.sync()["server"]["capabilities"]
    client.test("POST", "/capabilities", {"capabilities": [c for c in caps if c != "instructions"]}, expect=200)
    assert "instructions" not in client.sync()["server"]["capabilities"]
    r = client.get(f"/topics/{open_topic(client.sync())['id']}/instructions")
    assert r.status == 503 and r["error"] == "unavailable"
