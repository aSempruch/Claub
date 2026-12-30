"""Pinned links: what an agent pins at the top of a conversation (``pin_link``, a published page), on the wire as
``Conversation.pinned_links`` (2.13); the user unpins or reorders them with ``PATCH``."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_assistant.features import Pages
from claude_assistant.store import Store
from claude_assistant.store.conversations import MAX_LINK_TITLE, MAX_PINNED_LINKS, clean_link
from claude_assistant.store.db import Database
from claude_assistant.store.schema import MIGRATIONS
from tests.fakes import V2Harness, harness_auth, harness_request
from tests.test_app_v2_operations import _started


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _conversation(h) -> str:
    return h.store.conversations.create(h.topic(), "chat").id


# --- Store ---

def test_a_link_is_pinned_once_keeping_its_place_and_taking_a_new_title(h) -> None:
    cid = _conversation(h)
    seq = h.store.conversations.get(cid).seq
    h.store.conversations.pin_link(cid, "https://a.example/x", "A", at=1.0)
    h.store.conversations.pin_link(cid, "https://b.example/", None, at=2.0)
    links = h.store.conversations.pin_link(cid, "https://a.example/x", "A again", at=3.0)
    assert [(link["url"], link["title"], link["at"]) for link in links] == [
        ("https://a.example/x", "A again", 1.0), ("https://b.example/", "b.example", 2.0)]
    stamped = h.store.conversations.get(cid)
    assert stamped.pinned_links == links and stamped.seq > seq, "the feed announces it"
    h.store.conversations.pin_link(cid, "https://a.example/x", "A again")
    assert h.store.conversations.get(cid).seq == stamped.seq, "nothing changed, nothing announced"


def test_past_the_cap_the_oldest_link_goes(h) -> None:
    cid = _conversation(h)
    for i in range(MAX_PINNED_LINKS + 2):
        h.store.conversations.pin_link(cid, f"https://x.example/{i}", f"L{i}")
    assert [link["title"] for link in h.store.conversations.get(cid).pinned_links] == [
        f"L{i}" for i in range(2, MAX_PINNED_LINKS + 2)]


def test_unpin_and_set_the_whole_list(h) -> None:
    cid = _conversation(h)
    h.store.conversations.pin_link(cid, "https://a.example/", "A", at=1.0)
    h.store.conversations.pin_link(cid, "https://b.example/", "B", at=2.0)
    assert h.store.conversations.unpin_link(cid, "https://nope.example/") is False
    assert h.store.conversations.unpin_link(cid, "https://a.example/") is True
    assert [link["url"] for link in h.store.conversations.get(cid).pinned_links] == ["https://b.example/"]
    links = h.store.conversations.set_pinned_links(cid, [{"url": "https://c.example/", "title": "C"},
                                                         {"url": "https://b.example/", "title": "B2"}])
    assert [(link["url"], link["title"]) for link in links] == [("https://c.example/", "C"), ("https://b.example/", "B2")]
    assert links[1]["at"] == 2.0, "a link pinned before keeps when it was pinned"
    h.store.conversations.set_pinned_links(cid, [])
    assert h.store.conversations.get(cid).pinned_links == ()
    with pytest.raises(LookupError):
        h.store.conversations.pin_link("c_missing", "https://a.example/")


@pytest.mark.parametrize("url", ["", "ftp://a.example/", "javascript:alert(1)", "/app/pages/x",
                                 "https://a.example/" + "x" * 2048, 5])
def test_only_http_links_are_pinned(url) -> None:
    with pytest.raises(ValueError):
        clean_link(url)


def test_a_title_is_one_line_and_short() -> None:
    assert clean_link(" https://a.example/b/ ", "  two\n lines ") == ("https://a.example/b/", "two lines")
    url, title = clean_link("https://a.example/", "t" * 200)
    assert len(title) == MAX_LINK_TITLE and title.endswith("…")


def test_version_12_adds_pinned_links(tmp_path: Path) -> None:
    path = tmp_path / "claub.sqlite3"
    db = Database(path, migrations=MIGRATIONS[:8])
    assert db.schema_version == 11
    db.execute("INSERT INTO topics(id, title, settings, created_at, updated_at) VALUES ('t_root', 'Inbox', '{}', 0, 0)")
    db.execute("INSERT INTO conversations(id, topic_id, origin, created_at, updated_at) VALUES ('c_1', 't_root', 'chat', 0, 0)")
    db.close()
    store = Store(Database(path))
    try:
        assert store.db.schema_version == 29
        assert store.conversations.get("c_1").pinned_links == ()
        seq = store.conversations.get("c_1").seq
        store.conversations.pin_link("c_1", "https://a.example/", "A")
        assert store.conversations.get("c_1").seq > seq
    finally:
        store.close()


# --- The wire ---

def test_the_wire_carries_them_and_patch_unpins(h) -> None:
    cid = _started(h, h.topic())
    h.store.conversations.pin_link(cid, "https://a.example/", "A", at=1.0)
    h.store.conversations.pin_link(cid, "https://b.example/", "B", at=2.0)
    got = h.get(f"/conversations/{cid}").json()
    assert got["pinned_links"] == [{"url": "https://a.example/", "title": "A", "at": 1.0},
                                   {"url": "https://b.example/", "title": "B", "at": 2.0}]
    r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers,
                       json={"pinned_links": [{"url": "https://b.example/", "title": "B"}]})
    assert r.status_code == 200 and r.json()["pinned_links"] == [{"url": "https://b.example/", "title": "B", "at": 2.0}]
    for bad in ([{"url": "ftp://x", "title": "x"}], "nope", [{"url": f"https://x.example/{i}", "title": "x"}
                                                             for i in range(MAX_PINNED_LINKS + 1)]):
        r = h.client.patch(f"/app/v2/conversations/{cid}", headers=h.headers, json={"pinned_links": bad})
        assert r.status_code == 400, bad
    assert len(h.store.conversations.get(cid).pinned_links) == 1, "a refused patch changes nothing"


# --- Pages and the tools ---

DECK = '<!doctype html><html><head><meta charset="utf-8"><title>Tray preview</title></head><body></body></html>'


def test_a_published_page_pins_itself_in_its_conversation_once(h) -> None:
    cid = _conversation(h)
    folder = h.core.runtime.layout.agent_dir("main") / "preview"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text(DECK)
    out = h.run(h.core.feature(Pages).host.publish, "main", cid, str(folder))
    h.run(h.core.feature(Pages).host.publish, "main", cid, str(folder))
    assert [(link["url"], link["title"]) for link in h.store.conversations.get(cid).pinned_links] == [
        (out["url"], "Tray preview")]


def test_the_pin_tools_act_on_the_calling_conversation(h) -> None:
    from claude_assistant.pages_server import create_pages_server

    cid, other = _conversation(h), _conversation(h)
    folder = h.core.runtime.layout.agent_dir("main") / "preview"
    folder.mkdir(parents=True)
    (folder / "index.html").write_text(DECK)
    server = create_pages_server(h.core.feature(Pages).host, h.core.runtime.known, auth=harness_auth())
    request = harness_request("main", cid)

    async def calls():
        tools = {name: await server.get_tool(name) for name in ("pin_link", "unpin_link", "publish_page")}
        pinned = json.loads(await tools["pin_link"].fn(url="https://github.com/x/y/pull/1", title="PR 1",
                                                        request=request))
        bad = await tools["pin_link"].fn(url="file:///etc/passwd", request=request)
        page = json.loads(await tools["publish_page"].fn(path=str(folder), request=request))
        by_id = json.loads(await tools["unpin_link"].fn(url=page["id"], request=request))
        missing = await tools["unpin_link"].fn(url="https://nope.example/", request=request)
        return tools, pinned, bad, page, by_id, missing

    tools, pinned, bad, page, by_id, missing = h.run(calls)
    assert pinned == {"pinned": [{"url": "https://github.com/x/y/pull/1", "title": "PR 1"}]}
    assert bad.startswith("Error: ") and "http(s)" in bad
    assert page["pinned"] == [*pinned["pinned"], {"url": page["url"], "title": "Tray preview"}], (
        "publishing shows what is pinned, so the agent can tidy it")
    assert by_id == pinned, "a page's id unpins its link"
    assert missing.startswith("Error: ") and "not pinned" in missing
    assert h.store.conversations.get(other).pinned_links == ()
    assert "pinned at the top" in tools["publish_page"].description
    for name in ("publish_page", "pin_link"):
        assert "Keep the pinned links few" in tools[name].description
