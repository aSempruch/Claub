"""Group I: subagents (2.35). A conversation's agent starts a background subagent; its card is a `subagent`
notice that follows it, it is a background task of the conversation while it runs, and its transcript is read
through the conversation, never through a list."""
import pytest

from client import Client, top_level, validate


def _card(client: Client, cid: str, message_id: str) -> dict:
    messages = client.get(f"/conversations/{cid}/messages", expect=200).body["messages"]
    return next(m for m in messages if m["id"] == message_id)


@pytest.mark.needs("subagents", "send")
def test_a_subagent_card_runs_ends_and_reads_its_transcript(client: Client) -> None:
    cid = client.start("audit for me", top_level(client.sync())[0]["id"])["conversation"]["id"]
    made = client.test("POST", "/subagent", {"conversation_id": cid, "description": "Audit the deps",
                                             "prompt": "List the stale ones", "model": "sonnet"}, expect=200).body
    sid = made["subagent"]["id"]
    notice = _card(client, cid, made["message_id"])
    validate("Message", notice)
    assert notice["role"] == "notice" and notice["kind"] == "subagent"
    assert notice["subagent"]["status"] == "running" and notice["subagent"]["model"] == "sonnet"
    conversation = client.get(f"/conversations/{cid}", expect=200).body
    assert [(t["id"], t["kind"]) for t in conversation["background_tasks"]] == [(sid, "subagent")]
    assert sid not in [c["id"] for c in client.get("/conversations", params={"scope": "all", "limit": 200}, expect=200)["conversations"]]
    client.test("POST", f"/subagent/{sid}", {"status": "completed", "reply": "Three are stale.\nMore below."},
                expect=200)
    after = _card(client, cid, made["message_id"])
    assert after["seq"] > notice["seq"], "the change is in the feed"
    assert after["subagent"]["status"] == "completed" and after["subagent"]["summary"] == "Three are stale."
    assert after["subagent"]["ended_at"] is not None
    assert client.get(f"/conversations/{cid}", expect=200).body["background_tasks"] == []
    listed = client.get(f"/conversations/{cid}/subagents", expect=200).body["subagents"]
    assert [s["id"] for s in listed] == [sid]
    transcript = client.get(f"/conversations/{cid}/subagents/{sid}", expect=200).body
    assert [(m["role"], m["text"]) for m in transcript["messages"]] == [
        ("user", "List the stale ones"), ("agent", "Three are stale.\nMore below.")]
    assert transcript["subagent"]["status"] == "completed"


@pytest.mark.needs("subagents", "send")
def test_an_unknown_or_foreign_subagent_is_not_found(client: Client) -> None:
    topic = top_level(client.sync())[0]["id"]
    cid = client.start("one", topic)["conversation"]["id"]
    other = client.start("two", topic)["conversation"]["id"]
    sid = client.test("POST", "/subagent", {"conversation_id": cid, "description": "Look", "prompt": "Look around"},
                      expect=200).body["subagent"]["id"]
    assert client.get(f"/conversations/{cid}/subagents/c_nope", expect=404).body["error"] == "not_found"
    assert client.get(f"/conversations/{other}/subagents/{sid}", expect=404).body["error"] == "not_found"
    assert client.get(f"/conversations/{other}/subagents", expect=200).body["subagents"] == []
