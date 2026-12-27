"""Group A: bootstrap, auth and the client version (spec sections 2, 3, 5 "Bootstrap")."""
import time

import pytest

from client import Client, top_level


@pytest.mark.needs("sync")
def test_sync_holds_the_whole_tree_with_one_root_and_the_server(client: Client) -> None:
    """GET /sync returns the whole tree, the pins, the settings and the server; the root is the one topic without a parent."""
    sync = client.sync()
    roots = [t for t in sync["topics"] if t["parent_id"] is None]
    assert len(roots) == 1
    assert [t["id"] for t in sync["topics"] if t["root"]] == [roots[0]["id"]], "the root says it is the root"
    ids = {t["id"] for t in sync["topics"]}
    assert all(t["parent_id"] in ids for t in sync["topics"] if t["parent_id"] is not None)
    assert sync["server"]["protocol"]["major"] == 2
    assert abs(sync["now"] - time.time()) < 60, "the server's clock, for a client to correct its skew"
    assert sync["pins"]["seq"] <= sync["seq"] and sync["settings"]["seq"] <= sync["seq"]
    assert all(t["seq"] <= sync["seq"] for t in sync["topics"])


@pytest.mark.needs("sync", "changes")
def test_nothing_follows_the_bootstrap_cursor(client: Client) -> None:
    """The bootstrap's seq is the cursor to continue from: nothing has changed after it."""
    sync = client.sync()
    page = client.changes(sync["seq"])
    assert page == {"items": [], "seq": sync["seq"], "more": False}


@pytest.mark.needs("sync")
def test_sync_lists_live_conversations_and_not_closed_ones(client: Client) -> None:
    """The bootstrap holds every live conversation; a closed one is not live and is not there."""
    topic = top_level(client.sync())[0]
    started = client.start("hello", topic["id"])["conversation"]
    sync = client.sync()
    listed = {c["id"]: c for c in sync["conversations"]}
    assert started["id"] in listed
    assert all(c["live"] or c["pinned"] for c in sync["conversations"])


@pytest.mark.needs("sync")
def test_a_brief_sync_leaves_out_what_a_list_of_topics_does_not_need(client: Client) -> None:
    """`?brief=1` (2.50): the same topics and conversations, without messages, connections, reminders or schedules."""
    client.start("hello", top_level(client.sync())[0]["id"])
    full, brief = client.sync(), client.get("/sync", params={"brief": 1}, expect=200).body
    assert [t["id"] for t in brief["topics"]] == [t["id"] for t in full["topics"]]
    assert [t["resolved"].get("color") for t in brief["topics"]] == [t["resolved"].get("color") for t in full["topics"]]
    assert all(set(t["resolved"]) <= {"color"} and t["grantable"] == [] and "tools" not in t for t in brief["topics"])
    timing = [(c["id"], c["live"], c["last_activity_at"]) for c in full["conversations"]]
    assert timing and [(c["id"], c["live"], c["last_activity_at"]) for c in brief["conversations"]] == timing
    assert all(c["last_message"] is None for c in brief["conversations"])
    assert brief["reminders"] == [] and brief["schedules"] == []


@pytest.mark.needs("auth")
@pytest.mark.parametrize("path", ["/sync", "/topics", "/conversations"])
def test_a_request_without_credentials_is_401(client: Client, path: str) -> None:
    r = client.get(path, auth=False)
    assert r.status == 401 and r["error"] == "unauthorized"


@pytest.mark.needs("auth", "events")
def test_the_events_upgrade_without_credentials_is_refused(client: Client) -> None:
    from websockets.exceptions import InvalidStatus

    with pytest.raises(InvalidStatus) as refused:
        client.events(auth=False)
    assert refused.value.response.status_code == 401


@pytest.mark.needs("client_version")
def test_a_client_too_old_is_426_with_the_minimum(client: Client) -> None:
    """A client below the minimum build gets 426 client_too_old naming the minimum."""
    r = client.get("/sync", headers={"X-Claub-Client": "conformance/0"})
    assert r.status == 426
    assert r["error"] == "client_too_old"
    assert r["details"]["min"] == "conformance/1"


@pytest.mark.needs("client_version")
@pytest.mark.parametrize("client_header", ["conformance/2026.11.20", "conformance/beta-3", "someone-else/0"])
def test_a_build_that_is_not_a_number_or_has_no_minimum_is_served(client: Client, client_header: str) -> None:
    """Only a numeric build of a client name with a minimum is compared; `web/2026.11.20` (the spec's example) is served."""
    assert client.get("/sync", headers={"X-Claub-Client": client_header}).status == 200


@pytest.mark.needs("auth", "events")
def test_in_token_mode_a_page_sends_the_token_on_the_events_url(client: Client, target: dict) -> None:
    """A browser's WebSocket cannot set Authorization: in token mode (tests, the fake) `?access_token=` works on
    /events; production goes through Cloudflare Access's cookie."""
    with client.events(auth=False, query_token=target["token"]) as ev:
        assert ev.recv()["type"] == "hello"
    from websockets.exceptions import InvalidStatus

    with pytest.raises(InvalidStatus) as refused:
        client.events(auth=False, query_token="wrong")
    assert refused.value.response.status_code == 401
