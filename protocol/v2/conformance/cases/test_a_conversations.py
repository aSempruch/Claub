"""Group A: conversation lists and message paging (spec section 7 "Conversations", "Messages")."""
import pytest

from client import Client, top_level


def _three(client: Client) -> tuple[dict, dict, list[dict]]:
    """Two topics; three conversations in the first, one in the second, newest last."""
    first, second = top_level(client.sync())[:2]
    convs = [client.test("POST", "/agent_message", {"topic_id": first["id"], "text": f"Index fund {i}"},
                         expect=201)["conversation"] for i in range(3)]
    client.test("POST", "/agent_message", {"topic_id": second["id"], "text": "Garden hose"}, expect=201)
    return first, second, convs


@pytest.mark.needs("conversations.list")
def test_the_list_is_newest_activity_first(client: Client) -> None:
    first, _, convs = _three(client)
    listed = client.get("/conversations", params={"topic": first["id"]}, expect=200)["conversations"]
    assert [c["id"] for c in listed] == [c["id"] for c in reversed(convs)]
    stamps = [c["last_activity_at"] for c in listed]
    assert stamps == sorted(stamps, reverse=True)


@pytest.mark.needs("conversations.list")
def test_pages_follow_the_cursor_and_cover_everything_once(client: Client) -> None:
    _three(client)
    seen, cursor = [], None
    while True:
        params = {"limit": 2, "scope": "all"} | ({"cursor": cursor} if cursor else {})
        page = client.get("/conversations", params=params, expect=200).body
        assert len(page["conversations"]) <= 2
        seen += [c["id"] for c in page["conversations"]]
        cursor = page["next"]
        if cursor is None:
            break
    everything = client.get("/conversations", params={"scope": "all", "limit": 200}, expect=200)["conversations"]
    assert sorted(seen) == sorted(c["id"] for c in everything)
    assert len(seen) == len(set(seen))


@pytest.mark.needs("conversations.list")
def test_q_filters_by_title_ignoring_case(client: Client) -> None:
    _three(client)
    listed = client.get("/conversations", params={"q": "INDEX FUND", "scope": "all"}, expect=200)["conversations"]
    assert len(listed) == 3 and all("index fund" in c["title"].lower() for c in listed)


@pytest.mark.needs("conversations.list")
def test_topic_lists_its_own_and_subtree_adds_the_ones_below(client: Client) -> None:
    sync = client.sync()
    parent = next(t for t in top_level(sync) if any(c["parent_id"] == t["id"] for c in sync["topics"]))
    child = next(t for t in sync["topics"] if t["parent_id"] == parent["id"])
    above = client.test("POST", "/agent_message", {"topic_id": parent["id"], "text": "up"}, expect=201)["conversation"]
    below = client.test("POST", "/agent_message", {"topic_id": child["id"], "text": "down"}, expect=201)["conversation"]
    own = client.get("/conversations", params={"topic": parent["id"]}, expect=200)["conversations"]
    deep = client.get("/conversations", params={"topic": parent["id"], "subtree": "true"}, expect=200)["conversations"]
    assert [c["id"] for c in own] == [above["id"]]
    assert {c["id"] for c in deep} == {above["id"], below["id"]}


@pytest.mark.needs("conversations.list")
def test_an_unknown_conversation_is_404(client: Client) -> None:
    r = client.get("/conversations/c_nosuchconversation")
    assert r.status == 404 and r["error"] in ("unknown_conversation", "not_found")


def _filled(client: Client, n: int) -> tuple[str, list[dict]]:
    topic = top_level(client.sync())[0]
    made = client.test("POST", "/agent_message", {"topic_id": topic["id"], "text": "line", "count": n}, expect=201)
    cid = made["conversation"]["id"]
    every = client.messages(cid, limit=200)["messages"]
    assert len(every) == min(n, 200)
    return cid, every


@pytest.mark.needs("messages.page")
def test_messages_are_oldest_first_with_the_newest_page_by_default(client: Client) -> None:
    cid, every = _filled(client, 12)
    orders = [m["order"] for m in every]
    assert orders == sorted(orders) and len(set(orders)) == len(orders)
    page = client.messages(cid, limit=5)
    assert page["messages"] == every[-5:]
    assert page["has_before"] is True and page["has_after"] is False


@pytest.mark.needs("messages.page")
def test_before_and_after_page_away_from_a_message(client: Client) -> None:
    cid, every = _filled(client, 12)
    before = client.messages(cid, before=every[6]["id"], limit=4)
    assert before["messages"] == every[2:6] and before["has_before"] and before["has_after"]
    after = client.messages(cid, after=every[6]["id"], limit=4)
    assert after["messages"] == every[7:11] and after["has_before"] and after["has_after"]
    last = client.messages(cid, after=every[9]["id"], limit=4)
    assert last["messages"] == every[10:] and not last["has_after"]
    first = client.messages(cid, before=every[2]["id"], limit=4)
    assert first["messages"] == every[:2] and not first["has_before"]


@pytest.mark.needs("messages.page")
def test_around_centres_the_page_on_a_message(client: Client) -> None:
    cid, every = _filled(client, 12)
    page = client.messages(cid, around=every[6]["id"], limit=5)
    ids = [m["id"] for m in page["messages"]]
    assert len(ids) == 5 and every[6]["id"] in ids
    i = ids.index(every[6]["id"])
    assert abs(i - (len(ids) - 1 - i)) <= 1
    edge = client.messages(cid, around=every[0]["id"], limit=5)
    assert edge["messages"] == every[:5] and not edge["has_before"] and edge["has_after"]


@pytest.mark.needs("messages.page")
def test_limit_is_at_most_200(client: Client) -> None:
    cid, _ = _filled(client, 205)
    assert len(client.messages(cid, limit=500)["messages"]) == 200
