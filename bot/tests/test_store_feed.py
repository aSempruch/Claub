"""The change feed over the stamps, the derived fields' facts, conversation lists and message pages (task 5)."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from claude_assistant.store import ResyncRequired, Store
from tests.fakes import make_topics


@pytest.fixture
def s(store: Store, tmp_path: Path) -> Store:
    make_topics(store, tmp_path, ("main", "research"))
    return store


def _app(store: Store, agent: str = "main", title: str | None = None, origin: str = "chat") -> str:
    return store.conversations.create(store.topics.id_of(agent), origin, link=("app", None), title=title).id


def _keys(page) -> list[tuple[str, str]]:
    return [(r.kind, r.id) for r in page.rows]


def test_a_resource_changed_five_times_appears_once(s: Store) -> None:
    start = s.feed.newest()
    cid = _app(s)
    for i in range(5):
        s.messages.record(cid, "agent", "chat", shown=f"m{i}", said=f"m{i}")
    page = s.feed.items(start)
    keys = _keys(page)
    assert keys.count(("conversation", cid)) == 1 and len(keys) == len(set(keys))
    assert sum(1 for k, _ in keys if k == "message") == 5
    assert keys[-1] == ("conversation", cid), "a message restamps its conversation after itself"
    assert page.seq == s.feed.newest() == page.rows[-1].seq and not page.more


def test_only_what_v2_shows_is_in_the_feed(s: Store) -> None:
    start = s.feed.newest()
    discord = s.conversations.create(s.topics.id_of("main"), "chat", link=("discord", "42")).id
    hidden = s.conversations.create(s.topics.id_of("main"), "memory", link=("app", None)).id
    s.messages.record(discord, "user", "chat", shown="in discord", said="x")
    s.messages.record(hidden, "user", "memory", shown="fold up", said="x")
    shown = _app(s)
    s.messages.record(shown, "agent", "chat", said="said only")
    keys = _keys(s.feed.items(start))
    assert {k for k in keys if k[0] == "conversation"} == {("conversation", shown)}
    assert not any(k == "message" for k, _ in keys), "a said-only message is not shown"


def test_deleted_rows_and_settings_rows_are_items(s: Store) -> None:
    cid = _app(s)
    start = s.feed.newest()
    s.db.execute("INSERT INTO settings(key, value) VALUES ('reach', '{}')")
    s.db.execute("INSERT INTO settings(key, value) VALUES ('pins', '{\"items\": []}')")
    s.db.execute("INSERT INTO settings(key, value) VALUES ('other', '1')")
    s.db.execute("DELETE FROM conversations WHERE id=?", (cid,))
    assert _keys(s.feed.items(start)) == [("settings", "reach"), ("pins", "pins"), ("deleted.conversation", cid)]


def test_limit_pages_with_more_and_the_last_rows_seq(s: Store) -> None:
    start = s.feed.newest()
    for _ in range(4):
        _app(s)
    every = s.feed.items(start).rows
    page = s.feed.items(start, limit=3)
    assert page.more and page.rows == every[:3] and page.seq == every[2].seq
    rest = s.feed.items(page.seq, limit=3)
    assert not rest.more and rest.rows == every[3:] and rest.seq == s.feed.newest()


def test_paging_never_loses_a_row_that_changes_between_pages(s: Store) -> None:
    start = s.feed.newest()
    a, b, c = _app(s), _app(s), _app(s)
    first = s.feed.items(start, limit=1)
    assert _keys(first) == [("conversation", a)]
    s.conversations.set_title(b, "moved on")  # b restamps above c while the client pages
    seen = list(first.rows)
    cursor = first.seq
    while True:
        page = s.feed.items(cursor, limit=1)
        seen += page.rows
        cursor = page.seq
        if not page.more:
            break
    assert {k for k in _keys(type(first)(seen, 0, False))} == {("conversation", x) for x in (a, b, c)}


def test_feed_order_is_commit_order_across_two_connections(tmp_path: Path) -> None:
    """Two writers (two connections on the file) and a reader paging: no row ever arrives below a cursor the
    reader has passed, and the reader ends with every write."""
    path = tmp_path / "claub.sqlite3"
    w1, w2, reader = Store.open(path), Store.open(path), Store.open(path)
    try:
        make_topics(w1, tmp_path, ("main", "research"))
        topic = w1.topics.id_of("main")
        made: list[str] = []
        lock = threading.Lock()

        def write(store: Store, tag: str) -> None:
            for i in range(30):
                cid = store.conversations.create(topic, "chat", link=("app", None)).id
                with lock:
                    made.append(cid)

        threads = [threading.Thread(target=write, args=(w, tag)) for w, tag in ((w1, "a"), (w2, "b"))]
        for t in threads:
            t.start()
        cursor, got = 0, {}
        while any(t.is_alive() for t in threads) or cursor < reader.feed.newest():
            page = reader.feed.items(cursor, limit=7)
            for row in page.rows:
                assert row.seq > cursor
                got[row.id] = row.seq
            cursor = page.seq
            time.sleep(0.001)
        for t in threads:
            t.join()
        rest = reader.feed.items(cursor, limit=2000)
        got.update((r.id, r.seq) for r in rest.rows)
        assert set(made) <= set(got)
    finally:
        for st in (w1, w2, reader):
            st.close()


def test_a_future_cursor_and_a_cursor_below_the_floor_need_a_resync(s: Store) -> None:
    _app(s)
    with pytest.raises(ResyncRequired):
        s.feed.items(s.last_seq() + 1)
    s.feed.items(s.last_seq())  # the newest number is a cursor that can be served
    s.db.execute("INSERT INTO meta(key, value) VALUES ('feed_floor', '3')")
    with pytest.raises(ResyncRequired):
        s.feed.items(2)
    assert s.feed.items(3).rows


def test_page_around_centres_and_reports_both_ends(s: Store) -> None:
    cid = _app(s)
    ids = [s.messages.record(cid, "agent", "chat", shown=f"{i}", said=f"{i}").id for i in range(12)]
    s.messages.record(cid, "agent", "chat", said="never shown")
    page, before, after = s.messages.page(cid, around=ids[6], limit=5)
    got = [m.id for m in page]
    assert got == ids[4:9] and before and after
    page, before, after = s.messages.page(cid, around=ids[0], limit=5)
    assert [m.id for m in page] == ids[:5] and not before and after
    page, before, after = s.messages.page(cid, around=ids[-1], limit=5)
    assert [m.id for m in page] == ids[-5:] and before and not after
    newest, before, after = s.messages.page(cid, limit=5)
    assert [m.id for m in newest] == ids[-5:] and before and not after
    older, before, after = s.messages.page(cid, before=ids[2], limit=4)
    assert [m.id for m in older] == ids[:2] and not before and after
    later, before, after = s.messages.page(cid, after=ids[9], limit=4)
    assert [m.id for m in later] == ids[10:] and before and not after
    with pytest.raises(KeyError):
        s.messages.page(cid, around=99999)


def test_facts_follow_the_stored_rows(s: Store) -> None:
    cid = _app(s, origin="schedule")
    user = s.messages.record(cid, "user", "chat", shown="hi", said="hi")
    s.db.execute("UPDATE conversations SET read_through=? WHERE id=?", (user.id, cid))
    reply = s.messages.record(cid, "agent", "chat", shown="answer", said="answer")
    failed = s.messages.record(cid, "notice", "chat", shown="Agent stalled: boom", notice="failure")
    turn = s.turns.queue(cid, "chat")
    facts = s.conversations.facts([cid])[cid]
    assert (facts.unread, facts.user_wrote, facts.failed_after_mark, facts.turn_id) == (1, True, True, turn)
    assert facts.last_message_id == failed.id and failed.notice == "failure"
    s.db.execute("UPDATE conversations SET read_through=? WHERE id=?", (failed.id, cid))
    s.db.execute(
        "INSERT INTO reminders(id, topic_id, conversation_id, text, reminder, step, top_step, state, snoozed_until,"
        " created_at, updated_at, outcomes, call_attempts) VALUES ('r_1', ?, ?, 'x', 1, 'bubble', 'nag', 'snoozed', 500,"
        " 1, 1, '[]', 0)", (s.topics.id_of("main"), cid))
    facts = s.conversations.facts([cid])[cid]
    assert (facts.unread, facts.failed_after_mark, facts.pending, facts.open_reminder) == (0, False, ("snooze", 500), False)
    assert reply.id < failed.id


def test_lists_are_newest_activity_first_filter_by_title_and_page_by_cursor(s: Store) -> None:
    ids = [_app(s, title=f"Index fund {i}") for i in range(3)] + [_app(s, "research", title="Garden hose")]
    for i, cid in enumerate(ids):
        s.db.execute("UPDATE conversations SET last_activity_at=? WHERE id=?", (time.time() - 100 + i, cid))
    rows, more = s.conversations.for_topic(None, scope="all", limit=10)
    assert [c.id for c, _, _ in rows] == ids[::-1] and not more
    rows, _ = s.conversations.for_topic([s.topics.id_of("main")], q="INDEX FUND", scope="all")
    assert [c.id for c, _, _ in rows] == ids[2::-1]
    first, more = s.conversations.for_topic(None, scope="all", limit=2)
    last = first[-1][0]
    second, more2 = s.conversations.for_topic(None, scope="all", limit=2, before=(last.last_activity_at, last.id))
    assert more and not more2 and [c.id for c, _, _ in first + second] == ids[::-1]


def test_paging_carries_on_past_a_conversation_with_no_activity_time(s: Store) -> None:
    """The order is by ``coalesce(last_activity_at, updated_at)``; so is the cursor, so a row with no activity
    time at the end of a batch does not end the list (scope ``live`` reads past a full batch of idle rows)."""
    now = time.time()
    idle = [_app(s, title=f"Idle {i}") for i in range(50)]
    for i, cid in enumerate(idle):
        s.db.execute("UPDATE conversations SET last_activity_at=?, updated_at=? WHERE id=?",
                     (now - 3 * 86400 - i, now - 3 * 86400 - i, cid))
    s.db.execute("UPDATE conversations SET last_activity_at=NULL WHERE id=?", (idle[-1],))
    waiting = _app(s, title="Unread")
    s.messages.record(waiting, "agent", "chat", shown="news", said="news")
    s.db.execute("UPDATE conversations SET last_activity_at=?, updated_at=? WHERE id=?",
                 (now - 5 * 86400, now - 5 * 86400, waiting))
    rows, more = s.conversations.for_topic(None, scope="live", limit=5, now=now)
    assert [c.id for c, _, _ in rows] == [waiting] and not more
    first, more = s.conversations.for_topic(None, scope="all", limit=50, now=now)
    last = first[-1][0]  # a Conversation's last_activity_at is already the coalesced value
    assert more and last.id == idle[-1] and last.last_activity_at == last.updated_at
    rest, more = s.conversations.for_topic(None, scope="all", limit=50, now=now,
                                           before=(last.last_activity_at, last.id))
    assert [c.id for c, _, _ in rest] == [waiting] and not more
