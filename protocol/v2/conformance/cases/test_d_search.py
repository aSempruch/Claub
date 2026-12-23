"""Group D: search (spec section 7). Messages that were shown, ranked by where the client stands."""
import pytest

from client import Client, top_level


def said(client: Client, text: str, topic_id: str) -> dict:
    return client.test("POST", "/agent_message", {"topic_id": topic_id, "text": text}, expect=201).body


def tree(client: Client) -> tuple[dict, dict, dict]:
    """(a top-level topic with a child, that child, another top-level topic)."""
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    child = next(c for c in sync["topics"] if c["parent_id"] == parent["id"])
    other = next(t for t in top_level(sync) if t["id"] != parent["id"])
    return parent, child, other


@pytest.mark.needs("search")
def test_hits_rank_the_topic_then_its_ancestors_then_the_rest(client: Client) -> None:
    parent, child, other = tree(client)
    elsewhere = said(client, "A pantheon of index funds.", other["id"])["conversation"]["id"]
    above = said(client, "The pantheon question again.", parent["id"])["conversation"]["id"]
    here = said(client, "Visit the pantheon on Sunday.", child["id"])
    hits = client.get("/search", params={"q": "pantheon", "topic": child["id"]}, expect=200)["hits"]
    assert [h["conversation_id"] for h in hits] == [here["conversation"]["id"], above, elsewhere]
    first = hits[0]
    assert first["kind"] == "message" and first["topic_id"] == child["id"] and first["role"] == "agent"
    assert first["message_id"] == here["message"]["id"] and first["title"] == here["conversation"]["title"]
    assert "«pantheon»" in first["snippet"] and first["path"] is None and first["heading"] is None
    assert client.get("/search", params={"q": "pantheon"}, expect=200)["next"] is None
    assert client.get("/search", params={"q": "zeppelin"}, expect=200).body == {"hits": [], "next": None}


@pytest.mark.needs("search")
def test_subtree_and_conversation_limit_the_search(client: Client) -> None:
    parent, child, other = tree(client)
    elsewhere = said(client, "A lighthouse far away.", other["id"])["conversation"]["id"]
    above = said(client, "The lighthouse plan.", parent["id"])["conversation"]["id"]
    here = said(client, "A lighthouse by the sea.", child["id"])["conversation"]["id"]

    def found(**params: str) -> list[str]:
        return [h["conversation_id"] for h in client.get("/search", params={"q": "lighthouse", **params},
                                                         expect=200)["hits"]]

    assert found(topic=parent["id"], subtree="1") == [above, here]
    assert found(topic=parent["id"], subtree="0") == [above]
    assert found(conversation=elsewhere) == [elsewhere]
    assert set(found(kinds="message")) == {elsewhere, above, here}
    client.get("/search", expect=400)
    client.get("/search", params={"q": "lighthouse", "topic": "t_nowhere"}, expect=404)


@pytest.mark.needs("search", "messages.page")
def test_search_pages_and_a_hit_opens_in_place(client: Client) -> None:
    topic = top_level(client.sync())[0]
    made = client.test("POST", "/agent_message", {"topic_id": topic["id"], "text": "heron", "count": 7},
                       expect=201).body
    cid = made["conversation"]["id"]
    first = client.get("/search", params={"q": "heron", "limit": 3}, expect=200).body
    assert len(first["hits"]) == 3 and first["next"]
    seen = [h["message_id"] for h in first["hits"]]
    cursor = first["next"]
    while cursor:
        page = client.get("/search", params={"q": "heron", "limit": 3, "cursor": cursor}, expect=200).body
        seen += [h["message_id"] for h in page["hits"]]
        cursor = page["next"]
    assert len(seen) == 7 and len(set(seen)) == 7
    around = client.messages(cid, around=seen[3], limit=3)
    assert seen[3] in [m["id"] for m in around["messages"]]


@pytest.mark.needs("search", "send", "run")
def test_what_the_user_wrote_is_found_too(client: Client) -> None:
    topic = top_level(client.sync())[0]
    sent = client.start("Where is the walrus exhibit?", topic["id"])
    client.wait_idle(sent["conversation"]["id"])
    hits = client.get("/search", params={"q": "walrus"}, expect=200)["hits"]
    assert sent["message"]["id"] in [h["message_id"] for h in hits]
    assert {h["role"] for h in hits} <= {"user", "agent"}


@pytest.mark.needs("sync")
def test_a_page_that_is_not_there_has_no_title(client: Client) -> None:
    """`GET /pages/{id}` (2.46) names a hosted page; one that does not exist is 404."""
    r = client.get("/pages/00000000-0000-4000-8000-000000000000")
    assert r.status == 404 and r["error"] == "not_found"
