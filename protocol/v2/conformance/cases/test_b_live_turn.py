"""Group B: the live turn, activity and reply deltas (spec section 5, "Live")."""
import pytest

from client import Client, open_topic


@pytest.mark.needs("activity", "reply_delta", "run", "events")
def test_a_slow_turn_shows_activity_then_appended_deltas_then_the_stored_reply(client: Client) -> None:
    """Activity frames come while the turn runs; reply_delta chunks, appended, are the reply, and come before the
    stored message, which replaces them; the activity notice and the reply share the turn's id."""
    topic = open_topic(client.sync())
    client.test("POST", "/script", {"conversation_id": None, "turns": [
        {"outcome": "reply", "run_s": 1.0, "text": "The blue one is cheaper over ten years.",
         "activity": [{"tool": "Read", "detail": "notes/funds.md"}, {"tool": "WebSearch", "detail": "fund fees"}]}]},
        expect=200)
    cursor = client.sync()["seq"]
    with client.events(after=cursor) as ev:
        ev.recv()
        ev.until(lambda f: f["type"] == "caught_up")
        cid = client.start("which fund?", topic["id"])["conversation"]["id"]
        reply = ev.until(lambda f: f["type"] == "message" and f["message"]["conversation_id"] == cid
                         and f["message"]["role"] == "agent", timeout=15)
    frames = ev.frames
    activity = [f for f in frames if f["type"] == "activity" and f["conversation_id"] == cid]
    deltas = [f for f in frames if f["type"] == "reply_delta" and f["conversation_id"] == cid]
    assert activity and frames.index(activity[0]) < frames.index(reply)
    assert len(deltas) >= 2 and "".join(d["text"] for d in deltas) == reply["message"]["text"]
    assert all(frames.index(d) < frames.index(reply) for d in deltas)
    turn = reply["message"]["turn_id"]
    assert {f["turn_id"] for f in activity + deltas} == {turn}
    notices = [m for m in client.messages(cid)["messages"] if m["kind"] == "activity"]
    assert notices and all(m["turn_id"] == turn for m in notices)
