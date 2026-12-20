"""Embeds: a topic's conversations inside an embedding app (``embeds.py``, ``app_v2/embeds.py``).

The embedding app's endpoints are a local HTTP server on a free port (``App``), so the real HTTP client runs.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from claude_assistant import embeds as embeds_module
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.config import AssistantConfig
from claude_assistant.embeds import CONTEXT_MAX_BYTES, Embeds
from claude_assistant.turn_events import TurnResult
from tests.fakes import V2Harness, _FakeProcess, make_topics, v2_valid


class App:
    """The embedding app's server: records every POST (path, headers, JSON body) and answers as told."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        # path -> list of answers (status, body or None), used in order; the last one repeats.
        self.answers: dict[str, list[tuple[int, Any]]] = {}
        # path -> seconds to wait before answering.
        self.delay: dict[str, float] = {}
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server's name)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"null")
                app.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                time.sleep(app.delay.get(self.path, 0))
                answers = app.answers.get(self.path) or [(200, {})]
                status, answer = answers.pop(0) if len(answers) > 1 else answers[0]
                data = answer.encode() if isinstance(answer, str) else json.dumps(answer).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up (a timeout)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def posts(self, path: str) -> list[dict]:
        return [r for r in self.requests if r["path"] == path]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def app():
    server = App()
    yield server
    server.close()


def _spec(app: App, topic: str, *, context: bool = True, replies: bool = True, timeout: float = 5) -> dict:
    spec: dict[str, Any] = {"topic": topic}
    if context:
        spec["context"] = {"url": app.url + "/context", "headers": {"Authorization": "Bearer ${EMBED_TOKEN}"},
                           "timeout": timeout}
    if replies:
        spec["replies"] = {"url": app.url + "/reply", "headers": {}, "timeout": timeout}
    return spec


def _wait(condition, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("never happened")


async def _await(condition, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


# --- Embeds on their own ---


@pytest.fixture
def linked_conv(store, tmp_path):
    make_topics(store, tmp_path, ("main",))
    topic = store.topics.id_of("main")
    conv = store.conversations.get_or_create_by_link("shop", "cust-7", topic_id=topic, origin="chat")
    return topic, conv.id


@pytest.mark.asyncio
async def test_the_context_request_and_its_block(app, store, linked_conv, monkeypatch) -> None:
    monkeypatch.setenv("EMBED_TOKEN", "s3cret")
    topic, conv = linked_conv
    app.answers["/context"] = [(200, {"context": "Customer: Ada\nOpen orders: 2"})]
    embeds = Embeds({"shop": _spec(app, topic)}, store)
    block = await embeds.context(conv, "what's up?", auto=False, agent="main")
    assert block == ("[context from shop — fresh this turn; not written by the user]\n"
                     "Customer: Ada\nOpen orders: 2\n[/context]\n\n")
    (request,) = app.posts("/context")
    assert request["headers"]["Authorization"] == "Bearer s3cret"
    assert request["body"] == {"conversation_id": conv, "topic_id": topic, "key": "cust-7", "text": "what's up?",
                               "first": True, "auto": False}


@pytest.mark.asyncio
async def test_first_is_false_once_a_turn_replied_in_this_generation(app, store, linked_conv) -> None:
    topic, conv = linked_conv
    embeds = Embeds({"shop": _spec(app, topic)}, store)
    turn = store.turns.queue(conv, "chat")
    store.turns.end(turn, "failed")
    await embeds.context(conv, "a", auto=True, agent="main")
    turn = store.turns.queue(conv, "chat")
    store.turns.end(turn, "replied")
    await embeds.context(conv, "b", auto=True, agent="main")
    store.conversations.bump_generation(conv)  # /clear: the agent no longer has what it was told
    await embeds.context(conv, "c", auto=True, agent="main")
    assert [(r["body"]["first"], r["body"]["auto"]) for r in app.posts("/context")] == [
        (True, True), (False, True), (True, True)]


@pytest.mark.asyncio
async def test_the_context_is_cut_at_64_kb(app, store, linked_conv) -> None:
    topic, conv = linked_conv
    app.answers["/context"] = [(200, {"context": "é" * CONTEXT_MAX_BYTES})]
    block = await Embeds({"shop": _spec(app, topic)}, store).context(conv, "hi", auto=False, agent="main")
    inner = block.split("\n", 1)[1].rsplit("\n[/context]", 1)[0]
    assert len(inner.encode()) <= CONTEXT_MAX_BYTES + 100
    assert inner.endswith("[cut at 64 KB]") and inner.startswith("é" * 100)


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "reason"), [
    ((500, {"error": "boom"}), "HTTP 500"),
    ((200, "not json"), "its answer has no context string"),
    ((200, {"context": 5}), "its answer has no context string"),
])
async def test_a_failed_context_is_one_line_and_the_turn_goes_on(app, store, linked_conv, answer, reason) -> None:
    topic, conv = linked_conv
    app.answers["/context"] = [answer]
    block = await Embeds({"shop": _spec(app, topic)}, store).context(conv, "hi", auto=False, agent="main")
    assert block == f"[context from shop unavailable: {reason}]\n\n"


@pytest.mark.asyncio
async def test_a_context_past_its_timeout_is_unavailable(app, store, linked_conv) -> None:
    topic, conv = linked_conv
    app.delay["/context"] = 2
    started = time.monotonic()
    block = await Embeds({"shop": _spec(app, topic, timeout=0.3)}, store).context(conv, "hi", auto=False, agent="main")
    assert block == "[context from shop unavailable: no answer within 0.3 s]\n\n"
    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_an_empty_context_adds_nothing_and_unlinked_or_contextless_conversations_ask_nobody(
        app, store, linked_conv) -> None:
    topic, conv = linked_conv
    app.answers["/context"] = [(200, {"context": ""})]
    assert await Embeds({"shop": _spec(app, topic)}, store).context(conv, "hi", auto=False, agent="main") == ""
    other = store.conversations.create(topic, "chat").id
    assert await Embeds({"shop": _spec(app, topic)}, store).context(other, "hi", auto=False, agent="main") == ""
    assert await Embeds({"shop": _spec(app, topic, context=False)}, store).context(conv, "hi", auto=False, agent="main") == ""
    assert len(app.posts("/context")) == 1


@pytest.mark.asyncio
async def test_context_files_are_saved_per_conversation_and_listed_in_the_block(app, store, linked_conv,
                                                                                 tmp_path) -> None:
    topic, conv = linked_conv
    jpeg, png = b"\xff\xd8jpeg", b"\x89PNGpng"
    app.answers["/context"] = [
        (200, {"context": "Her profile", "files": [
            {"name": "photo-1.jpg", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode()},
            {"name": "../photo 2.png", "data": base64.b64encode(png).decode()},
            {"name": "broken.jpg", "data": "not base64!"}]}),
        (200, {"context": "Her profile"})]
    embeds = Embeds({"shop": _spec(app, topic)}, store, files_dir=tmp_path / "attachments")
    block = await embeds.context(conv, "hi", auto=False, agent="main")
    folder = tmp_path / "attachments" / "main" / f"embed-shop-{conv}"
    assert (folder / "photo-1.jpg").read_bytes() == jpeg
    assert (folder / "photo_2.png").read_bytes() == png
    assert block == ("[context from shop — fresh this turn; not written by the user]\nHer profile\n\n"
                     "Files from shop for this turn (open them with Read; replaced every turn):\n"
                     f"- {folder / 'photo-1.jpg'} (image/jpeg, 6 B)\n"
                     f"- {folder / 'photo_2.png'} (image/png, 7 B)\n"
                     "- (failed: broken.jpg — no base64 data)\n[/context]\n\n")
    # The next turn's answer has no files: the folder is emptied, nothing listed.
    block = await embeds.context(conv, "again", auto=False, agent="main")
    assert not folder.exists()
    assert "Files from" not in block


@pytest.mark.asyncio
async def test_context_files_have_limits_and_need_a_files_dir(app, store, linked_conv, tmp_path, monkeypatch) -> None:
    topic, conv = linked_conv
    monkeypatch.setattr(embeds_module, "CONTEXT_MAX_FILES", 2)
    monkeypatch.setattr(embeds_module, "CONTEXT_FILES_MAX_BYTES", 10)
    files = [{"name": f"{i}.jpg", "data": base64.b64encode(b"x" * 6).decode()} for i in range(3)]
    app.answers["/context"] = [(200, {"context": None, "files": files})]
    block = await Embeds({"shop": _spec(app, topic)}, store, files_dir=tmp_path).context(
        conv, "hi", auto=False, agent="main")
    assert "0.jpg (image/jpeg, 6 B)" in block
    assert "(failed: 1.jpg — past 0 MiB in all)" in block
    assert "(failed: 2.jpg — more than 2 files)" in block
    block = await Embeds({"shop": _spec(app, topic)}, store).context(conv, "hi", auto=False, agent="main")
    assert block == ("[context from shop — fresh this turn; not written by the user]\n"
                     "[3 files from shop not saved: this server keeps no attachments]\n[/context]\n\n")
    app.answers["/context"] = [(200, {"context": "x", "files": "nope"})]
    block = await Embeds({"shop": _spec(app, topic)}, store).context(conv, "hi", auto=False, agent="main")
    assert block == "[context from shop unavailable: its files are not a list]\n\n"


@pytest.mark.asyncio
async def test_a_reply_is_posted_with_its_shown_text(app, store, linked_conv, tmp_path) -> None:
    topic, conv = linked_conv
    embeds = Embeds({"shop": _spec(app, topic)}, store)
    embeds.replied(conv, 42, "[SUMMARY]Short[/SUMMARY]\nThe whole answer.", auto=True, roots=[tmp_path])
    (request,) = await _await(lambda: app.posts("/reply"))
    assert request["body"] == {"conversation_id": conv, "key": "cust-7", "message_id": "m_42",
                               "text": "The whole answer.", "auto": True}
    embeds.replied(conv, None, "  ", auto=False, roots=[])
    embeds.replied(store.conversations.create(topic, "chat").id, 7, "not embedded", auto=False, roots=[])
    await asyncio.sleep(0.2)
    assert len(app.posts("/reply")) == 1
    await embeds.close()


@pytest.mark.asyncio
async def test_a_reply_post_is_retried_twice_then_logged(app, store, linked_conv, monkeypatch, caplog) -> None:
    monkeypatch.setattr(embeds_module, "RETRY_DELAY_S", 0.01)
    topic, conv = linked_conv
    app.answers["/reply"] = [(503, {}), (502, {}), (500, {}), (200, {})]
    embeds = Embeds({"shop": _spec(app, topic)}, store)
    embeds.replied(conv, 1, "hello", auto=False, roots=[])
    await _await(lambda: "Could not post the reply" in caplog.text)
    await embeds.close()
    assert len(app.posts("/reply")) == 3 and "shop" in caplog.text
    app.requests.clear()
    app.answers["/reply"] = [(500, {}), (200, {})]
    embeds = Embeds({"shop": _spec(app, topic)}, store)
    embeds.replied(conv, 2, "again", auto=False, roots=[])
    await _await(lambda: len(app.posts("/reply")) == 2)
    await embeds.close()


# --- In the runtime: every turn of an embedded conversation ---


class _Recording(_FakeProcess):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list[str] = []

    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        self.sent.append(content)
        return TurnResult(f"reply to {content.rsplit(chr(10), 1)[-1]}")


def _recording_build(**kwargs: Any) -> _Recording:
    process = _Recording(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


@pytest.fixture
def runtime(app, tmp_path: Path, store) -> AgentRuntime:
    layout = make_topics(store, tmp_path, ("main",))
    _FakeProcess.made = []
    config = AssistantConfig(embeds={"shop": _spec(app, store.topics.id_of("main"))})
    runtime = AgentRuntime(config=config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[])
    yield runtime
    runtime.archives.close()


@pytest.mark.asyncio
async def test_every_turn_kind_gets_the_context_after_the_header_and_none_is_recorded(app, runtime, store) -> None:
    app.answers["/context"] = [(200, {"context": "Ada, 2 orders"})]
    conv = store.conversations.get_or_create_by_link("shop", "cust-7", topic_id=store.topics.id_of("main"),
                                                     origin="chat").id
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_recording_build):
        await runtime.run_turn("main", "hello", conv=conv, kind="chat", source="app")
        await runtime.run_turn("main", "the daily check", conv=conv, kind="schedule")
        await runtime.run_turn("main", "/compact", conv=conv, raw=True)
    (process,) = _FakeProcess.made
    block = "[context from shop — fresh this turn; not written by the user]\nAda, 2 orders\n[/context]\n\n"
    assert process.sent == [block + "hello", block + "the daily check", "/compact"]
    said = [r["said"] for r in store.db.all("SELECT said FROM messages WHERE conversation_id=? ORDER BY id", (conv,))]
    assert all("context from" not in s for s in said) and "hello" in said and "the daily check" in said
    assert [r["body"]["text"] for r in app.posts("/context")] == ["hello", "the daily check"]
    assert [r["body"]["first"] for r in app.posts("/context")] == [True, False]
    replies = await _await(lambda: len(app.posts("/reply")) == 2 and app.posts("/reply"))
    assert [r["body"]["text"] for r in replies] == ["reply to hello", "reply to the daily check"]
    assert all(r["body"]["auto"] is False and r["body"]["message_id"].startswith("m_") for r in replies)
    await runtime.embeds.close()


@pytest.mark.asyncio
async def test_a_turn_from_the_embed_route_is_auto(app, runtime, store) -> None:
    conv = store.conversations.get_or_create_by_link("shop", "cust-7", topic_id=store.topics.id_of("main"),
                                                     origin="chat").id
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_recording_build):
        await runtime.run_turn("main", "new data", conv=conv, kind="chat", source="embed")
    assert app.posts("/context")[0]["body"]["auto"] is True
    (reply,) = await _await(lambda: app.posts("/reply"))
    assert reply["body"]["auto"] is True
    await runtime.embeds.close()


@pytest.mark.asyncio
async def test_a_down_app_never_blocks_the_turn(app, runtime, store) -> None:
    app.answers["/context"] = [(500, {})]
    conv = store.conversations.get_or_create_by_link("shop", "cust-7", topic_id=store.topics.id_of("main"),
                                                     origin="chat").id
    with patch("claude_assistant.process_builder.build_agent_process", side_effect=_recording_build):
        result = await runtime.run_turn("main", "hello", conv=conv, kind="chat")
    assert result.text == "reply to hello"
    assert _FakeProcess.made[0].sent == ["[context from shop unavailable: HTTP 500]\n\nhello"]
    await runtime.embeds.close()


# --- The routes ---


@pytest.fixture
def h(app, tmp_path, monkeypatch):
    # The config names the embed's topic by id: main's is made first, and the harness keeps it.
    from claude_assistant.store import Store

    first = Store.open(tmp_path / "data" / "claub.sqlite3")
    make_topics(first, tmp_path, ("main", "research"), titles={"main": "Main"}, channels={"main": "100"})
    topic = first.topics.id_of("main")
    first.close()
    harness = V2Harness(tmp_path, monkeypatch, config={"embeds": {"shop": _spec(app, topic)}})
    yield harness
    harness.close()


def _cid() -> str:
    return str(uuid.uuid4())


def _idle(h: V2Harness, cid: str) -> dict:
    return _wait(lambda: (c := h.get(f"/conversations/{cid}").json())["run"] == "idle" and c)


def put(h: V2Harness, path: str, body: Any = None):
    return h.client.put("/app/v2" + path, json=body, headers=h.headers)


def test_the_embeds_are_listed(h) -> None:
    r = h.get("/embeds")
    assert r.status_code == 200
    v2_valid("EmbedsResponse", r.json())
    assert r.json() == {"embeds": [{"name": "shop", "topic_id": h.topic()}]}


def test_put_finds_or_creates_the_linked_conversation(h) -> None:
    assert put(h, "/embeds/nope/conversations/k1", {}).status_code == 404
    first = put(h, "/embeds/shop/conversations/cust-7", {"title": "Ada Lovelace"})
    assert first.status_code == 201, first.text
    v2_valid("Conversation", first.json())
    conv = first.json()
    assert conv["topic_id"] == h.topic() and conv["links"] == {"shop": "cust-7"} and conv["title"] == "Ada Lovelace"
    again = put(h, "/embeds/shop/conversations/cust-7", {"title": "Another"})
    assert again.status_code == 200 and again.json()["id"] == conv["id"] and again.json()["title"] == "Ada Lovelace"
    bare = h.client.put("/app/v2/embeds/shop/conversations/cust-8", headers=h.headers)
    assert bare.status_code == 201 and bare.json()["title"] == "cust-8" and bare.json()["id"] != conv["id"]
    assert conv["id"] in {c["id"] for c in h.get("/conversations?topic_id=" + h.topic()).json()["conversations"]}
    assert put(h, "/embeds/shop/conversations/cust-9", {"title": 5}).status_code == 400


def test_post_sends_into_the_linked_conversation_and_its_turn_is_auto(app, h) -> None:
    assert h.post("/embeds/nope/conversations/k1/messages", {"client_id": _cid(), "text": "x"}).status_code == 404
    body = {"client_id": _cid(), "text": "New order arrived"}
    r = h.post("/embeds/shop/conversations/cust-7/messages", body)
    assert r.status_code == 201, r.text
    v2_valid("EmbedMessageResponse", r.json())
    sent = r.json()
    assert sent["message"]["source"] == "embed" and sent["disposition"] == "started"
    assert sent["conversation"]["links"] == {"shop": "cust-7"}
    cid = sent["conversation"]["id"]
    _idle(h, cid)
    replies = [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["role"] == "agent"]
    assert [m["text"] for m in replies] == ["echo: New order arrived"]
    (reply,) = _wait(lambda: app.posts("/reply"))
    assert reply["body"] == {"conversation_id": cid, "key": "cust-7", "message_id": replies[0]["id"],
                             "text": "echo: New order arrived", "auto": True}
    (context,) = app.posts("/context")
    assert context["body"]["auto"] is True and context["body"]["first"] is True
    again = h.post("/embeds/shop/conversations/cust-7/messages", body)
    assert again.status_code == 200 and again.json()["message"]["id"] == sent["message"]["id"]
    # The same conversation from the Claub app: its turn is not auto.
    assert put(h, "/embeds/shop/conversations/cust-7").json()["id"] == cid
    assert h.post(f"/conversations/{cid}/messages", {"client_id": _cid(), "text": "and you?"}).status_code == 201
    _idle(h, cid)
    last = _wait(lambda: len(app.posts("/reply")) == 2 and app.posts("/reply")[-1])
    assert last["body"]["auto"] is False and last["body"]["text"] == "echo: and you?"
    assert [r["body"]["first"] for r in app.posts("/context")] == [True, False]


def test_a_message_while_a_turn_runs_queues_behind_it(h) -> None:
    h.scripts.set(None, [{"run_s": 1.0}])
    first = h.post("/embeds/shop/conversations/cust-7/messages", {"client_id": _cid(), "text": "one"})
    assert first.status_code == 201
    cid = first.json()["conversation"]["id"]
    _wait(lambda: h.get(f"/conversations/{cid}").json()["run"] == "running")
    second = h.post("/embeds/shop/conversations/cust-7/messages", {"client_id": _cid(), "text": "two"})
    assert second.status_code == 201 and second.json()["conversation"]["id"] == cid
    _idle(h, cid)
    replies = " ".join(m["text"] for m in h.get(f"/conversations/{cid}/messages").json()["messages"]
                       if m["role"] == "agent")
    assert "one" in replies and "two" in replies
