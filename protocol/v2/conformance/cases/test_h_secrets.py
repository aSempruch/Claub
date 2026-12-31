"""Group H: secret requests (2.18). An agent's tool asks the user for a password; the app answers it with
`POST /secrets/{id}`, and the request's notice keeps only its label and state."""
import pytest

from client import Client, top_level, validate
from sealing import seal, verify


def _ask(client: Client, cid: str, **extra) -> dict:
    return client.test("POST", "/secret", {"conversation_id": cid, "label": "GitHub password",
                                           "reason": "to sign in", **extra}, expect=200).body


def _notice(client: Client, cid: str, message_id: str) -> dict:
    messages = client.get(f"/conversations/{cid}/messages", expect=200).body["messages"]
    return next(m for m in messages if m["id"] == message_id)


@pytest.mark.needs("secrets", "send")
def test_a_secret_is_answered_once_and_never_shown(client: Client) -> None:
    cid = client.start("log in for me", top_level(client.sync())[0]["id"])["conversation"]["id"]
    asked = _ask(client, cid)
    notice = _notice(client, cid, asked["message_id"])
    validate("Message", notice)
    assert notice["role"] == "notice" and notice["kind"] == "secret"
    assert notice["secret"]["state"] == "pending" and notice["secret"]["label"] == "GitHub password"
    sid = asked["secret"]["id"]
    verify(notice["secret"])
    in_the_clear = client.post(f"/secrets/{sid}", {"value": "hunter2"}, expect=400).body
    assert in_the_clear["error"] == "sealing_required"
    assert client.post(f"/secrets/{sid}", {"value": None, "sealed": seal(notice["secret"], "")}, expect=400)
    other = _ask(client, cid)["secret"]
    assert client.post(f"/secrets/{sid}", {"value": None, "sealed": seal(other, "hunter2")}, expect=400), \
        "a value sealed for another request"
    answered = client.post(f"/secrets/{sid}", {"value": None, "sealed": seal(notice["secret"], "hunter2")},
                           expect=200).body
    assert answered["secret"]["state"] == "provided"
    again = client.post(f"/secrets/{sid}", {"value": None, "sealed": seal(notice["secret"], "twice")}, expect=409).body
    assert again["error"] == "secret_closed" and again["details"]["state"] == "provided"
    after = _notice(client, cid, asked["message_id"])
    assert after["secret"]["state"] == "provided" and after["seq"] > notice["seq"], "the change is in the feed"
    assert "hunter2" not in str(after) and "seal" not in after["secret"]
    assert client.test("GET", f"/secret/{sid}", expect=200).body["value"] == "hunter2"


@pytest.mark.needs("secrets", "send")
def test_a_skipped_or_unknown_request(client: Client) -> None:
    cid = client.start("log in for me", top_level(client.sync())[0]["id"])["conversation"]["id"]
    sid = _ask(client, cid)["secret"]["id"]
    assert client.post(f"/secrets/{sid}", {"value": None}, expect=200).body["secret"]["state"] == "skipped"
    assert client.post("/secrets/sec_nope", {"value": None}, expect=404).body["error"] == "not_found"
