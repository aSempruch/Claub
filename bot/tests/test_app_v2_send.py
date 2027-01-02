"""Protocol v2's sends: client_id once, dispositions, uploads, interrupt; (plan task 8)."""
from __future__ import annotations

import threading
import time
import uuid

import pytest

from claude_assistant.app_v2.messages import MessageRoutes
from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


def _cid() -> str:
    return str(uuid.uuid4())


def wait_for(condition, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("never happened")


def _start(h: V2Harness, text: str = "hello", **extra) -> dict:
    r = h.post("/conversations", {"topic_id": h.topic(), "client_id": _cid(), "text": text, **extra})
    assert r.status_code == 201, r.text
    v2_valid("CreateConversationResponse", r.json())
    return r.json()


def _idle(h: V2Harness, cid: str) -> dict:
    return wait_for(lambda: (c := h.get(f"/conversations/{cid}").json())["run"] == "idle" and c)


def _replies(h: V2Harness, cid: str) -> list[dict]:
    return [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["role"] == "agent"]


def test_a_new_conversation_runs_a_turn_and_replies(h) -> None:
    first = _start(h, "Compare index funds")
    conv = first["conversation"]
    assert conv["topic_id"] == h.topic() and conv["origin"] == "chat"
    assert first["message"]["source"] == "web" and first["message"]["text"] == "Compare index funds"
    assert first["disposition"] == "started" and first["message"]["turn_id"].startswith("u_")
    done = _idle(h, conv["id"])
    assert [m["text"] for m in _replies(h, conv["id"])] == ["echo: Compare index funds"]
    assert done["attention"] == "needs_you" and done["attention_reasons"] == ["reply"] and done["unread"] == 1
    assert done["last_message"]["role"] == "agent"


def test_a_retry_returns_200_with_the_first_body_and_starts_no_turn(h) -> None:
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    body = {"client_id": _cid(), "text": "once more"}
    first = h.post(f"/conversations/{cid}/messages", body)
    assert first.status_code == 201
    v2_valid("SendMessageResponse", first.json())
    _idle(h, cid)
    again = h.post(f"/conversations/{cid}/messages", body)
    assert again.status_code == 200 and again.json() == first.json()
    time.sleep(0.4)
    assert len(_replies(h, cid)) == 2


def test_two_posts_at_once_with_one_client_id_make_one_message(h, monkeypatch) -> None:
    """Both pass the check before either is stored; the unique index decides, and the loser answers 200."""
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    real = MessageRoutes._settled
    checked: set[str] = set()

    async def late(self, client_id):
        if client_id not in checked:
            checked.add(client_id)
            import asyncio

            await asyncio.sleep(0.2)
            return None
        if len(checked) == 1 and not getattr(late, "second", False):
            late.second = True
            return None
        return await real(self, client_id)

    monkeypatch.setattr(MessageRoutes, "_settled", late)
    body = {"client_id": _cid(), "text": "at once"}
    answers: list = []
    threads = [threading.Thread(target=lambda: answers.append(h.post(f"/conversations/{cid}/messages", body)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in answers) == [200, 201]
    assert answers[0].json() == answers[1].json()
    sent = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["client_id"] == body["client_id"]]
    assert len(sent) == 1


def test_same_client_id_with_other_text_is_409(h) -> None:
    a, b = _start(h, "a")["conversation"]["id"], _start(h, "b")["conversation"]["id"]
    body = {"client_id": _cid(), "text": "original"}
    assert h.post(f"/conversations/{a}/messages", body).status_code == 201
    for path, sent in ((f"/conversations/{a}/messages", {**body, "text": "changed"}),
                       (f"/conversations/{b}/messages", body),
                       ("/conversations", {"topic_id": h.topic(), **body})):
        r = h.post(path, sent)
        assert r.status_code == 409 and r.json()["error"] == "client_id_reused", path


def test_a_retried_new_conversation_returns_the_first_conversation(h) -> None:
    body = {"topic_id": h.topic(), "client_id": _cid(), "text": "Only once"}
    first = h.post("/conversations", body).json()
    _idle(h, first["conversation"]["id"])
    again = h.post("/conversations", body)
    assert again.status_code == 200
    assert again.json()["conversation"]["id"] == first["conversation"]["id"]
    assert again.json()["message"] == first["message"] and again.json()["disposition"] == first["disposition"]
    other_topic = h.post("/conversations", {**body, "topic_id": h.topic("research")})
    assert other_topic.status_code == 409
    listed = h.get("/conversations", params={"topic": h.topic(), "scope": "all"}).json()["conversations"]
    assert [c["id"] for c in listed] == [first["conversation"]["id"]]


def test_a_send_moves_the_read_mark_to_itself(h) -> None:
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    assert h.get(f"/conversations/{cid}").json()["unread"] == 1
    sent = h.post(f"/conversations/{cid}/messages", {"client_id": _cid(), "text": "thanks"}).json()
    conv = h.get(f"/conversations/{cid}").json()
    assert conv["read_through"] == sent["message"]["id"] and conv["unread"] == 0  # its turn runs 0.3 s


def test_steered_and_queued_dispositions(tmp_path, monkeypatch) -> None:
    h = V2Harness(tmp_path, monkeypatch, max_processes=1)
    try:
        h.scripts.set(None, [{"outcome": "reply", "run_s": 1.0}])
        busy = _start(h, "occupy")
        cid = busy["conversation"]["id"]
        running = wait_for(lambda: (c := h.get(f"/conversations/{cid}").json())["run"] == "running" and c)
        steered = h.post(f"/conversations/{cid}/messages", {"client_id": _cid(), "text": "and this"}).json()
        assert steered["disposition"] == "steered" and steered["message"]["steered"] is True
        assert steered["turn_id"] == running["turn_id"] == busy["message"]["turn_id"]
        waiting = _start(h, "wait for it")
        assert waiting["disposition"] == "queued"
        queued = h.get(f"/conversations/{waiting['conversation']['id']}").json()
        assert queued["run"] == "queued" and queued["turn_id"] == waiting["message"]["turn_id"]
        assert queued["bucket"] == "running"
        _idle(h, cid)
        _idle(h, waiting["conversation"]["id"])
        assert [m["text"] for m in _replies(h, cid)] == ["echo: occupy\nand this"]
        assert len(_replies(h, waiting["conversation"]["id"])) == 1
    finally:
        h.close()


def test_there_is_no_inbox_a_conversation_needs_a_topic_below_the_root(h) -> None:
    """The root takes no conversations (a message without a topic goes through POST /route)."""
    r = h.post("/conversations", {"topic_id": None, "client_id": _cid(), "text": "where does this go"})
    assert r.status_code == 400
    r = h.post("/conversations", {"topic_id": h.store.topics.root().id, "client_id": _cid(), "text": "here?"})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_a_new_conversation_keeps_its_start_dir(h, tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    first = _start(h, "where am I", start_dir=str(repo))
    assert h.store.conversations.get(first["conversation"]["id"]).start_dir == str(repo)
    assert h.store.conversations.get(_start(h, "and here")["conversation"]["id"]).start_dir is None


def test_a_new_conversation_can_start_on_its_own_model(h) -> None:
    """``model_override`` on ``POST /conversations`` (2.21): set before its first turn, so that turn runs on it."""
    first = _start(h, "on opus", model_override="opus")
    assert first["conversation"]["model_override"] == "opus"
    assert h.store.conversations.get(first["conversation"]["id"]).model_override == "opus"
    assert _start(h, "on the topic's")["conversation"]["model_override"] is None


def test_a_bad_model_override_is_refused_before_anything_is_made(h) -> None:
    for bad in ("", "   ", 5, None):
        r = h.post("/conversations", {"topic_id": h.topic(), "client_id": _cid(), "text": "x", "model_override": bad})
        assert r.status_code == 400 and r.json()["error"] == "bad_request", bad
    assert h.get("/conversations", params={"scope": "all"}).json()["conversations"] == []


def test_a_new_conversation_can_start_on_its_own_effort(h) -> None:
    """``effort_override`` on ``POST /conversations`` (2.23): set before its first turn."""
    first = _start(h, "at max effort", effort_override="max")
    assert first["conversation"]["effort_override"] == "max"
    assert h.store.conversations.get(first["conversation"]["id"]).effort_override == "max"
    assert _start(h, "on the topic's")["conversation"]["effort_override"] is None


def test_a_bad_effort_override_is_refused_before_anything_is_made(h) -> None:
    for bad in ("", "ultra", 5, None):
        r = h.post("/conversations", {"topic_id": h.topic(), "client_id": _cid(), "text": "x", "effort_override": bad})
        assert r.status_code == 400 and r.json()["error"] == "bad_request", bad
    assert h.get("/conversations", params={"scope": "all"}).json()["conversations"] == []


def test_a_relative_or_missing_start_dir_is_refused(h, tmp_path) -> None:
    for bad in ("repo", str(tmp_path / "nowhere"), str(tmp_path / ".." / "x"), 5):
        r = h.post("/conversations", {"topic_id": h.topic(), "client_id": _cid(), "text": "x", "start_dir": bad})
        assert r.status_code == 400 and r.json()["error"] == "bad_request", bad
    assert h.get("/conversations", params={"scope": "all"}).json()["conversations"] == []


def test_a_retry_is_replayed_even_when_its_start_dir_has_gone(h, tmp_path) -> None:
    """The retry of a create that went through answers with the first conversation; the directory it named is
    checked only for a new one."""
    import shutil
    repo = tmp_path / "repo"
    repo.mkdir()
    body = {"topic_id": h.topic(), "client_id": _cid(), "text": "here", "start_dir": str(repo)}
    first = h.post("/conversations", body)
    assert first.status_code == 201
    shutil.rmtree(repo)
    again = h.post("/conversations", body)
    assert again.status_code == 200 and again.json()["conversation"]["id"] == first.json()["conversation"]["id"]


def test_a_closed_topic_and_an_unknown_one(h) -> None:
    child = h.store.topics.create_child(h.topic(), "Trips", actor="test")
    h.store.topics.close(child.id, actor="test")
    r = h.post("/conversations", {"topic_id": child.id, "client_id": _cid(), "text": "x"})
    assert r.status_code == 409 and r.json()["error"] == "topic_closed"
    r = h.post("/conversations", {"topic_id": "t_nosuch", "client_id": _cid(), "text": "x"})
    assert r.status_code == 404 and r.json()["error"] == "unknown_topic"


def test_interrupt_stops_the_turn_with_no_failure_notice(h) -> None:
    h.scripts.set(None, [{"outcome": "reply", "run_s": 5.0}])
    cid = _start(h, "take your time")["conversation"]["id"]
    wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "running")
    r = h.post(f"/conversations/{cid}/interrupt")
    assert r.status_code == 200 and r.json() == {"interrupted": True}
    idle = _idle(h, cid)
    assert idle["turn_id"] is None
    kinds = [(m["role"], m["kind"]) for m in h.get(f"/conversations/{cid}/messages").json()["messages"]]
    assert kinds == [("user", "text")]
    assert h.post(f"/conversations/{cid}/interrupt").json() == {"interrupted": False}


def test_a_failed_turn_stores_a_failure_notice_that_needs_you(h) -> None:
    h.scripts.set(None, [{"outcome": "fail", "text": "boom"}])
    cid = _start(h, "try")["conversation"]["id"]
    _idle(h, cid)
    notice = wait_for(lambda: [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"]
                               if m["role"] == "notice"])
    assert notice[0]["kind"] == "failure" and notice[0]["text"] == "Agent stalled: boom"
    conv = h.get(f"/conversations/{cid}").json()
    assert conv["attention"] == "needs_you" and conv["attention_reasons"] == ["failed"]


def test_an_upload_is_sent_and_downloads(h) -> None:
    data = b"%PDF-1.4 receipt"
    up = h.client.post("/app/v2/uploads", headers=h.headers, files={"file": ("receipt.pdf", data, "application/pdf")})
    assert up.status_code == 201, up.text
    v2_valid("Attachment", up.json())
    sent = _start(h, "see attached", attachments=[up.json()["id"]])
    assert sent["message"]["attachments"] == [up.json()]
    got = h.get(f"/attachments/{up.json()['id']}")
    assert got.content == data and got.headers["x-content-type-options"] == "nosniff"
    again = h.post("/conversations", {"topic_id": h.topic(), "client_id": _cid(), "text": "x",
                                      "attachments": [up.json()["id"]]})
    assert again.status_code == 400 and again.json()["error"] == "unknown_attachment"
    assert len(h.get("/conversations", params={"scope": "all"}).json()["conversations"]) == 1


def test_a_send_answer_without_a_turn_has_a_null_turn_id(h) -> None:
    """Review S2: a steered message whose turn ended before it was admitted has no turn: null, never ""."""
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    m = h.store.messages.record(cid, "user", "chat", shown="late", said="late", client_id=_cid())
    m = h.store.messages.admit(m.id, turn_id=None, disposition="steered", steered=True)
    answer = h.app.v2.messages._send_answer(m)
    assert answer["turn_id"] is None
    v2_valid("SendMessageResponse", answer)


def test_a_send_stored_but_never_admitted_is_started_by_its_retry(h) -> None:
    """Review S3: a crash between storing a message and recording what its send did leaves it with no
    disposition and no turn; the retry starts its turn (at once, not after polling) and answers 200."""
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    body = {"client_id": _cid(), "text": "lost in a restart"}
    h.store.messages.record(cid, "user", "chat", shown=body["text"], said=body["text"], client_id=body["client_id"],
                            source="web")
    began = time.monotonic()
    again = h.post(f"/conversations/{cid}/messages", body)
    assert again.status_code == 200 and time.monotonic() - began < 2.0
    v2_valid("SendMessageResponse", again.json())
    assert again.json()["disposition"] == "started" and again.json()["turn_id"]
    _idle(h, cid)
    assert [m["text"] for m in _replies(h, cid)][-1] == "echo: lost in a restart"
    assert h.post(f"/conversations/{cid}/messages", body).json() == again.json()


def test_a_client_id_that_made_a_conversation_is_409_on_its_messages_endpoint(h) -> None:
    """The same client_id on another endpoint is client_id_reused, even with the same conversation and text."""
    first = _start(h, "made it")
    cid = first["conversation"]["id"]
    _idle(h, cid)
    r = h.post(f"/conversations/{cid}/messages", {"client_id": first["message"]["client_id"], "text": "made it"})
    assert r.status_code == 409 and r.json()["error"] == "client_id_reused"


def test_two_creates_at_once_with_one_client_id_make_one_conversation_and_no_phantom(h, monkeypatch) -> None:
    """Review note: the second create waits for the first (no conversation of its own is made, then deleted)."""
    up = h.client.post("/app/v2/uploads", headers=h.headers, files={"file": ("a.txt", b"a", "text/plain")}).json()
    real = h.app._copy_for_agent

    def slow(agent, uploads):
        time.sleep(0.3)
        return real(agent, uploads)

    monkeypatch.setattr(h.app, "_copy_for_agent", slow)
    body = {"topic_id": h.topic(), "client_id": _cid(), "text": "twice at once", "attachments": [up["id"]]}
    answers: list = []
    threads = [threading.Thread(target=lambda: answers.append(h.post("/conversations", body))) for _ in range(2)]
    for t in threads:
        t.start()
        time.sleep(0.05)
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in answers) == [200, 201], [r.text for r in answers]
    assert answers[0].json()["conversation"]["id"] == answers[1].json()["conversation"]["id"]
    made = h.store.db.all("SELECT id FROM conversations WHERE topic_id = ?", (h.topic(),))
    assert [r[0] for r in made] == [answers[0].json()["conversation"]["id"]]


def test_a_turn_waiting_for_its_slot_is_not_the_live_turn_yet(tmp_path, monkeypatch) -> None:
    """Second review S3: a late socket's reset frame is the running turn's, not that of a turn still waiting."""
    h = V2Harness(tmp_path, monkeypatch, max_processes=1)
    try:
        h.scripts.set(None, [{"outcome": "reply", "run_s": 1.0}])
        busy = _start(h, "occupy")
        cid = busy["conversation"]["id"]
        wait_for(lambda: h.get(f"/conversations/{cid}").json()["run"] == "running")
        waiting = _start(h, "wait for it")
        wid = waiting["conversation"]["id"]
        assert waiting["disposition"] == "queued"
        assert wid not in h.app.v2.live_turns, "queued, it has no items to show"
        assert h.app.v2.live_turns[cid].turn_id == busy["message"]["turn_id"]
        wait_for(lambda: wid in h.app.v2.live_turns)  # set just after the turn is stored as running
        assert cid not in h.app.v2.live_turns and h.app.v2.live_turns[wid].turn_id == waiting["message"]["turn_id"]
        _idle(h, wid)
        assert h.app.v2.live_turns == {}
    finally:
        h.close()


def test_a_turn_the_process_ran_on_its_own_shows_in_its_conversation(h) -> None:
    """A peer message (another Claude Code session's SendMessage) makes the CLI run a turn nobody sent; its reply
    is recorded and shown in the conversation (``AgentProcess.on_unprompted``)."""
    from claude_assistant.turn_events import TurnResult

    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    process = h.core.runtime._slots[cid].process
    h.run(process.on_unprompted, TurnResult("pong to the peer"))
    assert [m["text"] for m in _replies(h, cid)] == ["echo: hello", "pong to the peer"]
    h.run(process.on_unprompted, TurnResult("quiet [NO_POST]"))
    assert [m["text"] for m in _replies(h, cid)] == ["echo: hello", "pong to the peer"]


def test_sends_leave_no_count_behind(h) -> None:
    """The count of sends under way per client_id goes when it reaches zero, so it does not grow with every send."""
    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    for i in range(3):
        assert h.post(f"/conversations/{cid}/messages", {"client_id": _cid(), "text": f"m{i}"}).status_code == 201
        _idle(h, cid)
    assert dict(h.app.v2.messages._sending) == {}


def test_a_wait_for_a_send_under_way_wakes_when_it_ends_without_polling(h, monkeypatch) -> None:
    """``_settled`` waits on the send's end (an event per client_id), not a 50 ms poll of the database."""
    import asyncio

    messages = h.app.v2.messages
    reads: list[float] = []
    real = h.store.messages.by_client_id
    monkeypatch.setattr(h.store.messages, "by_client_id", lambda client_id: reads.append(time.monotonic())
                        or real(client_id))
    client_id = _cid()

    async def scenario():
        with messages._send_under_way(client_id):
            waiting = asyncio.create_task(messages._settled(client_id))
            await asyncio.sleep(0.3)
            assert not waiting.done()
            ended = time.monotonic()
        result = await asyncio.wait_for(waiting, 1.0)
        return result, ended

    result, ended = asyncio.run(scenario())
    assert result is None and len(reads) <= 3 and reads[-1] - ended < 0.05
    assert dict(messages._sending) == {} and not messages._send_ended


def test_a_turn_the_process_began_on_its_own_streams_like_a_sent_one(h, monkeypatch) -> None:
    """A turn the CLI began on a background task's notification streams its items and reply to the sockets, Stop
    reaches it, and its activity is kept before its reply (``AppConnector.showing_turn``)."""
    import asyncio

    from claude_assistant.turn_events import Narration, TextDelta, ToolUse

    cid = _start(h)["conversation"]["id"]
    _idle(h, cid)
    frames: list[dict] = []
    monkeypatch.setattr(h.app.v2.events, "ephemeral", frames.append)
    turn = h.store.turns.queue(cid, "own")
    seen: dict = {}

    async def scenario():
        async with h.app.showing_turn("main", cid, turn) as on_event:
            on_event(Narration("checking the e2e run"))
            on_event(ToolUse("Bash", {"command": "npm test", "description": "Run the tests"}))
            await asyncio.sleep(0.6)  # past the items' flush interval
            on_event(TextDelta("all green"))
            seen["live"] = h.app.v2.live_turns.get(cid)
            seen["stoppable"] = cid in h.app._running
        seen["after"] = (cid in h.app.v2.live_turns, cid in h.app._running)

    h.run(scenario)
    assert seen["live"] is not None and seen["live"].turn_id == f"u_{turn}" and seen["stoppable"]
    assert seen["after"] == (False, False)
    kinds = [f["type"] for f in frames]
    assert "activity" in kinds and "reply_delta" in kinds
    assert all(f["turn_id"] == f"u_{turn}" for f in frames if f["type"] in ("activity", "reply_delta"))
    [kept] = [m for m in h.store.messages.list_for_client(cid) if m.notice == "activity"]
    assert kept.turn_id == turn


def test_a_turn_the_process_began_in_an_unknown_conversation_shows_nowhere(h) -> None:
    async def scenario():
        async with h.app.showing_turn("main", "c_nowhere", None) as on_event:
            return on_event

    assert h.run(scenario) is None


def test_send_now_keeps_separate_bubbles_but_sends_one_prompt(h, monkeypatch) -> None:
    from claude_assistant.scripted import ScriptedProcess

    prompts = []
    send = ScriptedProcess.send_message

    async def no_steering(self, *args, **kwargs):
        return False

    async def capture(self, content, **kwargs):
        prompts.append(content)
        return await send(self, content, **kwargs)

    monkeypatch.setattr(ScriptedProcess, "steer", no_steering)
    monkeypatch.setattr(ScriptedProcess, "send_message", capture)
    h.scripts.set(None, [{"run_s": 30}, {"text": "Both done"}])
    cid = _start(h, "first")["conversation"]["id"]
    path = f"/conversations/{cid}"
    wait_for(lambda: prompts)
    upload = h.client.post("/app/v2/uploads", headers=h.headers, files={"file": ("receipt.pdf", b"%PDF", "application/pdf")})
    assert upload.status_code == 201
    for text, files in (("one", []), ("two", [upload.json()["id"]])):
        sent = h.post(path + "/messages", {"client_id": _cid(), "text": text, "attachments": files})
        assert sent.json()["disposition"] == "queued"
    assert h.get(path).json()["waiting"] == 2
    assert h.post(path + "/send-now").json()["interrupted"]
    assert _idle(h, cid)["waiting"] == 0
    messages = h.get(path + "/messages").json()["messages"]
    assert len(prompts) == 2 and prompts[1].startswith("one\n\ntwo") and "receipt.pdf" in prompts[1]
    assert messages[2]["attachments"] == [upload.json()]
    assert [m["text"] for m in messages] == ["first", "one", "two", "Both done"]
    assert len({m["turn_id"] for m in messages[1:]}) == 1
