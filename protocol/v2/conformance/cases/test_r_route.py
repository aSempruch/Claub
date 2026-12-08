"""Routing: a message sent without a topic (plan step 4, "Router instead of an Inbox")."""
import pytest

from client import Client, new_client_id, top_level


def _route(client: Client, text: str = "paper towels", expect: int = 201, **extra) -> dict:
    return client.post("/route", {"client_id": new_client_id(), "text": text, **extra}, expect=expect).body


@pytest.mark.needs("route")
def test_a_routed_message_goes_where_the_router_says_and_the_answer_says_where(client: Client) -> None:
    tops = top_level(client.sync())
    client.test("POST", "/route", {"topic_id": tops[1]["id"], "conversation_id": None, "reason": "shopping"}, expect=200)
    sent = _route(client)
    routed = sent["routed"]
    assert routed["topic_id"] == tops[1]["id"] == sent["conversation"]["topic_id"]
    assert routed["conversation_id"] == sent["conversation"]["id"] == sent["message"]["conversation_id"]
    assert routed["continued"] is False and routed["reason"]
    assert sent["message"]["text"] == "paper towels" and sent["disposition"] in ("started", "queued")
    assert "route" in client.sync()["server"]["capabilities"]


@pytest.mark.needs("route", "run")
def test_it_continues_a_live_conversation_only_when_told_and_it_is_live_there(client: Client) -> None:
    tops = top_level(client.sync())
    cid = client.start("groceries list", tops[1]["id"])["conversation"]["id"]
    client.wait_idle(cid)
    client.test("POST", "/route", {"topic_id": tops[1]["id"], "conversation_id": cid}, expect=200)
    sent = _route(client, "and milk")
    assert sent["routed"]["continued"] is True and sent["conversation"]["id"] == cid
    client.wait_idle(cid)
    client.test("POST", "/route", {"topic_id": tops[0]["id"], "conversation_id": cid}, expect=200)
    elsewhere = _route(client, "what about tomorrow")
    assert elsewhere["routed"]["continued"] is False and elsewhere["conversation"]["topic_id"] == tops[0]["id"], (
        "a conversation not in the chosen topic is not continued")


@pytest.mark.needs("route")
@pytest.mark.parametrize("decision", [{"topic_id": None, "conversation_id": None},
                                      {"topic_id": "t_nosuchtopic", "conversation_id": None},
                                      {"topic_id": None, "conversation_id": None, "fail": True}],
                         ids=["nothing fits", "an unknown topic", "the router failed"])
def test_no_fit_or_a_failure_goes_to_a_new_conversation_in_the_default_topic(client: Client, decision: dict) -> None:
    default = top_level(client.sync())[0]
    client.test("POST", "/route", decision, expect=200)
    sent = _route(client)
    assert sent["routed"]["topic_id"] == default["id"] and sent["routed"]["continued"] is False


@pytest.mark.needs("route")
def test_a_retry_returns_the_stored_decision_without_routing_again(client: Client) -> None:
    tops = top_level(client.sync())
    client.test("POST", "/route", {"topic_id": tops[1]["id"], "conversation_id": None}, expect=200)
    body = {"client_id": new_client_id(), "text": "only once"}
    first = client.post("/route", body, expect=201).body
    client.test("POST", "/route", {"topic_id": tops[0]["id"], "conversation_id": None}, expect=200)
    again = client.post("/route", body, expect=200).body
    assert again["routed"] == first["routed"] and again["message"]["id"] == first["message"]["id"]
    assert client.post("/route", {**body, "text": "other"}).status == 409
    assert client.post(f"/conversations/{first['conversation']['id']}/messages", body).status == 409
    users = [m for m in client.messages(first["conversation"]["id"])["messages"] if m["client_id"] == body["client_id"]]
    assert len(users) == 1


@pytest.mark.needs("route")
def test_nothing_is_created_in_the_root(client: Client) -> None:
    root = next(t for t in client.sync()["topics"] if t["root"])
    r = client.post("/conversations", {"topic_id": root["id"], "client_id": new_client_id(), "text": "x"})
    assert r.status == 400
