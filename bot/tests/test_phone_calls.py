"""Phone calls (``phone_calls``): dialing, what comes back to the conversation, and that the line is always hung up."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager

import pytest

from claude_assistant import phone_calls, phone_transfer
from claude_assistant.features import Phone, default_features
from claude_assistant.phone_calls import Line, LiveApi, PhoneCalls, PhoneError, as_text, dialable, hide, turns_of
from claude_assistant.secret_requests import SecretRequests
from claude_assistant.secret_sealing import SecretIdentity
from tests.fakes import V2Harness, sealed, v2_valid

LINE = {"openai_api_key": "sk-x", "sip_url": "sips:trunk.example.com:5061", "sip_username": "u", "sip_password": "p",
        "number": "+12125550100", "owner": "Alan", "owner_number": "+12125550199",
        "twilio_account_sid": "AC1", "twilio_key_sid": "SK1", "twilio_key_secret": "s"}
TO = "(212) 555-0123"


class FakeApi:
    """A line whose events the test sends; hanging up closes the session, as OpenAI's does."""

    def __init__(self) -> None:
        self.created: list[tuple[dict, str]] = []
        self.controls: list[tuple] = []
        self.sent: list[dict] = []
        self.events: asyncio.Queue = asyncio.Queue()
        self.fail: Exception | None = None

    async def create(self, session, to):
        if self.fail:
            raise self.fail
        self.created.append((session, to))
        return "live_1"

    async def control(self, session_id, action, body=None):
        self.controls.append((session_id, action, body))
        if action == "hangup":
            self.events.put_nowait({"type": "session.closed", "usage": {"seconds": 61}, "reason": "close_requested"})
        return None

    @asynccontextmanager
    async def attach(self, session_id):
        async def events():
            while (event := await self.events.get()) is not None:
                yield event

        async def send(event):
            self.sent.append(event)
        yield events(), send


class FakeTwilio(phone_transfer.Twilio):
    """The phone company: *user* is what the user's phone does (``taken`` or a call's final status), *moves* whether
    the other side arrives after a REFER."""

    def __init__(self, api: FakeApi) -> None:
        self._api, self.user, self.moves, self.joined, self.posts = api, "taken", True, set(), []

    async def request(self, method, path, **form):
        if method == "POST":
            self.posts.append((path, form))
            if path == "/Calls/CAthem.json":
                self.joined.add("CAthem")
            if path == "/Calls.json" and self.user == "taken":
                self.joined.add("CAuser")
            return {"sid": "CAuser"}
        if path == "/Calls/CAuser.json":
            return {"status": self.user if self.user in phone_transfer.OVER else "in-progress"}
        if path == "/Conferences.json":
            return {"conferences": [{"sid": "CF1"}] if self.joined else []}
        if path == "/Conferences/CF1/Participants.json":
            return {"participants": [{"call_sid": sid} for sid in self.joined]}
        moved = self.moves and any(c[1] == "refer" for c in self._api.controls)
        return {"calls": [{"sid": "CAthem", "direction": "inbound"}] if moved else []}


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setattr(phone_calls, "GOODBYE_S", 0)
    harness = V2Harness(tmp_path, monkeypatch)
    harness.api = FakeApi()
    harness.calls = PhoneCalls(harness.core, Line(**LINE), harness.api)
    harness.twilio = harness.calls._twilio = FakeTwilio(harness.api)
    monkeypatch.setattr(phone_transfer, "POLL_S", 0)
    yield harness
    harness.close()


def _wait(h, check, timeout: float = 10.0):
    async def value():
        return check()
    deadline = time.monotonic() + timeout
    while not (got := h.run(value)):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)
    return got


def _conversation(h) -> str:
    cid = h.post("/conversations", {"topic_id": h.topic(), "client_id": str(uuid.uuid4()), "text": "hi"}
                 ).json()["conversation"]["id"]
    _wait(h, lambda: not h.core.runtime.is_running(cid) and not h.core.runtime.is_queued(cid))
    return cid


def _place(h, cid: str, **kw) -> str:
    kw = {"to": TO, "who": "Tony's Pizza", "goal": "Order a large plain", **kw}

    async def go():
        return await h.calls.place("main", cid, **kw)
    return h.run(go)["call_id"]


def _event(h, *events: dict) -> None:
    async def go():
        for event in events:
            h.api.events.put_nowait(event)
    h.run(go)


def _heard(text: str, at: int, who: str = "input") -> dict:
    return {"type": f"session.{who}_transcript.delta", "event_id": f"{who}{at}", "delta": text, "start_ms": at,
            "end_ms": at + 200}


def _tool(name: str, **args) -> list[dict]:
    item = {"type": "function_call", "name": name, "call_id": "c1", "arguments": json.dumps(args)}
    return [{"type": "response.event", "event_id": uuid.uuid4().hex, "event": event} for event in (
        {"type": "response.output_item.done", "item": item}, {"type": "response.completed"})]


def _told(h, cid: str) -> list[str]:
    return [m.said for m in h.store.messages.said_in(cid) if m.role == "user" and "<phone-call>" in m.said]


@pytest.mark.parametrize("given", ["(212) 555-0123", "212-555-0123", "+1 212 555 0123", "12125550123"])
def test_a_number_is_dialed_in_full(given) -> None:
    assert dialable(given) == "+12125550123"


@pytest.mark.parametrize("given", ["", "911", "555-0123", "+44 20 7946 0958", "1-900-555-0123", "212-976-1234",
                                   "+2125550123"])
def test_other_numbers_are_refused(given) -> None:
    with pytest.raises(PhoneError):
        dialable(given)


def test_a_transcript_joins_fragments_into_turns() -> None:
    parts = [("Them", 1000, 1200, "Tony's"), ("Them", 1200, 1400, " Pizza"), ("Assistant", 2000, 2200, "Hi,"),
             ("Them", 2100, 2200, "hold on"), ("Assistant", 2300, 2400, " there"), ("Them", 61000, 61200, " Okay ")]
    assert as_text(turns_of(parts)) == "[0:01] Them: Tony's Pizza\n[0:02] Assistant: Hi, there\n[0:02] Them: hold on\n[1:01] Them: Okay"


def test_a_call_runs_in_the_background_and_its_transcript_comes_back(h) -> None:
    cid = _conversation(h)
    call = _place(h, cid, details="Name: Alan. Up to $30.")
    session, to = h.api.created[0]
    assert to == "+12125550123" and "Order a large plain" in session["instructions"] and "Up to $30" in session["instructions"]
    assert "transfer" not in [t["name"] for t in session["delegation"]["responses"]["tools"]], "the user's say only"
    background = h.store.conversations.get(cid).background
    assert [(b["id"], b["kind"], b["description"]) for b in background] == [(call, "phone_call", "Phone call to Tony's Pizza")]
    assert h.calls._open_file.read_text() == "live_1"
    replayed = _heard("Tony's Pizza", 1000)
    _event(h, {"type": "transport.answered", "event_id": "a"}, replayed, replayed, *_tool("hang_up", reason="All done"))
    told = _wait(h, lambda: _told(h, cid))[0]
    assert f"<call-id>{call}</call-id>" in told and "<status>completed</status>" in told
    assert "[0:01] Them: Tony's Pizza\n" in told and "All done" in told and "1 min 1 s" in told
    assert [c[1] for c in h.api.controls] == ["hangup"]
    assert not h.store.conversations.get(cid).background and not h.calls._open_file.exists()


def test_the_voice_calls_for_the_user_or_as_them() -> None:
    line = Line(**LINE)
    said = {as_user: phone_calls.session_config(line, who="Tony's", goal="Order", details="",
                                                as_user=as_user)["instructions"] for as_user in (False, True)}
    assert "on behalf of Alan" in said[False] and "on this call you are Alan" not in said[False]
    assert "on this call you are Alan" in said[True] and "on behalf of" not in said[True]
    for text in said.values():
        assert "yes, you're an AI assistant calling for Alan" in text and "{" not in text


def test_a_question_reaches_the_conversation_and_its_answer_the_call(h) -> None:
    cid = _conversation(h)
    call = _place(h, cid)
    _event(h, {"type": "transport.answered", "event_id": "a"}, _heard("We're out of plain", 1000),
           *_tool("ask", question="Is Sicilian for $34 fine?"))
    told = _wait(h, lambda: _told(h, cid))[0]
    assert "waiting for an answer" in told and "Is Sicilian for $34 fine?" in told and "out of plain" in told

    async def answer(conv=cid):
        return await h.calls.message(conv, call, "Yes")
    with pytest.raises(PhoneError, match="not a call of this conversation"):
        h.run(lambda: answer("another"))
    assert h.run(answer) == "answered"
    said = _wait(h, lambda: [e for e in h.api.sent if e["type"] == "session.commentary.append"])[0]
    assert said["content"] == "Alan answered your question (Is Sicilian for $34 fine?): Yes" and said["delegation_id"] is None
    assert h.run(answer) == "told", "a second one is news to the call"


def test_a_call_keeps_its_quick_conversation_and_says_when_it_waits_for_the_user(h) -> None:
    topic = h.topic()
    r = h.client.patch(f"/app/v2/topics/{topic}", headers=h.headers, json={"settings": {"ephemeral": True, "quiet": True}})
    assert r.status_code == 200, r.text
    cid = _conversation(h)
    assert h.get(f"/conversations/{cid}").json()["ephemeral"] is True
    call = _place(h, cid)
    c = h.get(f"/conversations/{cid}").json()
    assert (c["ephemeral"], c["quiet"]) == (False, False)
    _wait(h, lambda: not h.store.conversations.get(cid).title_provisional)  # titled, as Keep does

    def waits() -> list:
        return [t.get("waits_for_user") for t in h.store.conversations.get(cid).background]
    assert waits() == [None]
    _event(h, {"type": "transport.answered", "event_id": "a"}, *_tool("ask", question="Is Sicilian fine?"))
    _wait(h, lambda: waits() == [True])

    async def answer():
        return await h.calls.message(cid, call, "Yes")
    h.run(answer)
    _wait(h, lambda: waits() == [None])


def test_the_agent_can_tell_a_running_call_something(h) -> None:
    cid = _conversation(h)
    call = _place(h, cid)

    async def tell(text="Also ask about the box"):
        return await h.calls.message(cid, call, text)
    with pytest.raises(PhoneError, match="nobody is on the line"):
        h.run(tell)
    _event(h, {"type": "transport.answered", "event_id": "a"})
    _wait(h, lambda: h.calls.list(cid)[0]["status"] == "in progress")
    assert h.run(tell) == "told"
    sent = h.api.sent[-1]
    assert sent["type"] == "session.instructions.append" and "Also ask about the box" in sent["content"]
    with pytest.raises(PhoneError, match="characters"):
        h.run(lambda: tell("x" * 1001))
    _event(h, {"type": "session.closed", "reason": "remote_hangup"})
    _wait(h, lambda: _told(h, cid))
    with pytest.raises(PhoneError, match="is over"):
        h.run(tell)


def test_an_unanswered_question_is_given_up(h, monkeypatch) -> None:
    monkeypatch.setattr(phone_calls, "ANSWER_WAIT_S", 0.05)
    _place(h, _conversation(h))
    _event(h, *_tool("ask", question="Which size?"))
    said = _wait(h, lambda: [e for e in h.api.sent if e["type"] == "session.commentary.append"])[0]
    assert "has not answered" in said["content"]


def test_keys(h) -> None:
    _place(h, _conversation(h))
    _event(h, *_tool("press_keys", keys="1 #x"))
    _wait(h, lambda: len(h.api.sent) > 2)
    assert [e["event"] for e in h.api.sent if e["type"] == "transport.dtmf.send"] == ["1", "#"]


def _on_the_line(h) -> tuple[str, str]:
    cid = _conversation(h)
    call = _place(h, cid)
    _event(h, {"type": "transport.answered", "event_id": "a"}, _heard("Is Alan there?", 1000))
    _wait(h, lambda: h.calls.list(cid)[0]["status"] == "in progress")
    return cid, call


def _transfer(h, cid: str, call: str) -> None:
    async def go():
        h.calls.transfer(cid, call)
    h.run(go)


def test_a_transfer_moves_the_other_side_once_the_user_took_it(h) -> None:
    cid, call = _on_the_line(h)
    _transfer(h, cid, call)
    told = _wait(h, lambda: _told(h, cid))[0]
    assert "<status>transferred</status>" in told and "Alan took the call" in told and "<transferred>" in told
    assert [(c[1], c[2]) for c in h.api.controls] == [("refer", {"target_uri": "tel:+12125550100"}), ("hangup", None)]
    path, form = h.twilio.posts[0]
    assert (path, form["To"]) == ("/Calls.json", "+12125550199") and "Tony's Pizza" in form["Twiml"]
    assert not any(form.get("Status") for _, form in h.twilio.posts)


@pytest.mark.parametrize("user,why", [("no-answer", "did not pick up"), ("completed", "nobody pressed 1")])
def test_a_transfer_nobody_took_leaves_the_call_as_it_was(h, user, why) -> None:
    cid, call = _on_the_line(h)
    h.twilio.user = user
    _transfer(h, cid, call)
    told = _wait(h, lambda: _told(h, cid))[0]
    assert "still on the line" in told and why in told
    assert not h.api.controls and h.calls.list(cid)[0]["status"] == "in progress"
    assert "can't take the call" in h.api.sent[-1]["content"]


def test_a_transfer_that_lost_the_other_side_is_a_failed_call(h, monkeypatch) -> None:
    monkeypatch.setattr(phone_transfer, "JOIN_WAIT_S", 0.05)
    cid, call = _on_the_line(h)
    h.twilio.moves = False
    _transfer(h, cid, call)
    told = _wait(h, lambda: _told(h, cid))[0]
    assert "<status>failed</status>" in told and "the transfer failed" in told and "<transferred>" not in told
    assert ("/Calls/CAuser.json", {"Status": "completed"}) in h.twilio.posts, "the user's phone is let go"


def test_a_line_without_twilio_keys_transfers_nothing(h) -> None:
    cid, call = _on_the_line(h)
    h.calls._current._twilio = None
    with pytest.raises(PhoneError, match="cannot hand"):
        _transfer(h, cid, call)


@pytest.mark.parametrize("said", ["482059", "4 8 2, 0 5 9", "4-8-2-0-5-9", "four eight two, oh five nine."])
def test_a_secret_is_hidden_however_it_is_said(said) -> None:
    assert hide(f"It's {said}", ["482059"]).rstrip(".") == "It's [hidden]"
    assert hide("Call 14820594 and Blue Fern, B-L-U-E-F-E-R-N", ["482059", "bluefern"]) == "Call 14820594 and [hidden], [hidden]"


def test_a_secret_goes_to_the_call_and_nowhere_else(h) -> None:
    h.core.secrets = SecretRequests(h.store, h.app.show_secret, SecretIdentity.load(h.store.path.parent))
    cid, call = _on_the_line(h)

    async def ask():
        h.calls.ask_secret(cid, call, "account PIN")
    h.run(ask)
    request = _wait(h, lambda: h.core.secrets._waiting and next(iter(h.core.secrets._waiting)))

    async def answer():
        shown = json.loads(h.store.messages.pending_secrets()[-1].secret)
        h.core.secrets.answer(request, sealed(shown, "482059")["sealed"])
    h.run(answer)
    _wait(h, lambda: any("482059" in e.get("content", "") for e in h.api.sent))
    _event(h, _heard("4 8 2 0 5 9", 9000, "output"), *_tool("ask", question="They reject 482059, now what?"))
    asked = _wait(h, lambda: _told(h, cid))[0]
    assert "482059" not in asked and "They reject [hidden]" in asked and "Assistant: [hidden]" in asked
    assert "482059" not in json.dumps([h.calls.list(cid), h.calls.view(cid, call)])


def test_the_other_side_hears_that_a_question_is_still_being_checked(h, monkeypatch) -> None:
    monkeypatch.setattr(phone_calls, "HOLD_NOTE_S", 0.05)
    _place(h, _conversation(h))
    _event(h, *_tool("ask", question="Which size?"))
    _wait(h, lambda: any("still checking" in e.get("content", "") for e in h.api.sent))


def test_one_call_at_a_time_and_it_can_be_ended(h) -> None:
    cid = _conversation(h)
    call = _place(h, cid)
    with pytest.raises(PhoneError, match="in use"):
        _place(h, cid)

    async def end():
        return h.calls.end(cid, call)
    assert h.run(end) is True
    assert "<status>stopped</status>" in _wait(h, lambda: _told(h, cid))[0]
    assert h.run(end) is False


@pytest.mark.parametrize("event,status", [
    ({"type": "transport.failed", "error": {"message": "busy"}}, "failed"),
    ({"type": "session.closed", "reason": "remote_hangup"}, "no answer"), (None, "no answer")])
def test_a_call_nobody_took_says_so_and_frees_the_line(h, event, status) -> None:
    """None: the sideband dropped, so the call is hung up rather than left open."""
    cid = _conversation(h)
    _place(h, cid)
    _event(h, {"type": "transport.ringing", "event_id": "r"}, event)
    told = _wait(h, lambda: _told(h, cid))[0]
    assert f"<status>{status}</status>" in told and "(nobody spoke)" in told
    assert bool(h.api.controls) is (event is None)
    _place(h, cid)


def test_a_refused_dial_frees_the_line(h) -> None:
    cid = _conversation(h)
    h.api.fail = PhoneError("the call could not be placed (403): no")
    with pytest.raises(PhoneError, match="403"):
        _place(h, cid)
    h.api.fail = None
    _place(h, cid)


def test_a_private_topic_makes_no_calls(h, monkeypatch) -> None:
    cid = _conversation(h)
    monkeypatch.setattr(phone_calls, "is_private", lambda machines, machine: True)
    with pytest.raises(PhoneError, match="private"):
        _place(h, cid)
    assert not h.api.created


def test_stopping_hangs_up_and_so_does_the_start_after_a_crash(h) -> None:
    _place(h, _conversation(h))
    h.run(h.calls.close)
    assert [c[1] for c in h.api.controls] == ["hangup"] and not h.calls._open_file.exists()
    h.calls._open_file.write_text("live_old")
    h.run(h.calls.hang_up_leftover)
    assert h.api.controls[-1][:2] == ("live_old", "hangup") and not h.calls._open_file.exists()


def test_the_instance_has_a_line_only_with_its_credentials(h, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CLAUB_PHONE_CREDENTIALS", raising=False)
    assert not [f for f in default_features(h.config) if isinstance(f, Phone)]
    path = tmp_path / "phone.json"
    path.write_text(json.dumps(LINE))
    monkeypatch.setenv("CLAUB_PHONE_CREDENTIALS", str(path))
    assert [f for f in default_features(h.config) if isinstance(f, Phone)]
    assert Line.load(path).voice == phone_calls.DEFAULT_VOICE and LiveApi(Line.load(path))
    path.write_text('{"openai_api_key": "sk-secret", "nope": 1}')
    with pytest.raises(ValueError, match="CLAUB_PHONE_CREDENTIALS") as raised:
        Line.load(path)
    assert "sk-secret" not in str(raised.value)


def _until(check, timeout: float = 10.0):
    """*check*'s first true value, asked from outside the loop (it makes requests)."""
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return value


def test_a_running_call_is_watched_live(h) -> None:
    cid = _conversation(h)
    call = _place(h, cid)
    url = f"/conversations/{cid}/background/{call}"
    _event(h, {"type": "transport.answered"}, _heard("Tony's, hello?", 1000), *_tool("press_keys", keys="1"),
           *_tool("ask", question="Is $30 fine?"))
    _until(lambda: len(h.get(url).json()["lines"]) == 3)
    view = h.get(url).json()
    v2_valid("BackgroundView", view)
    assert view["status"] == "On the line \u00b7 waiting for your answer"
    assert [(line["speaker"], line["text"]) for line in view["lines"]] == [
        ("them", "Tony's, hello?"), ("event", "Pressed 1"), ("event", "Asked Alan: Is $30 fine?")]
    assert h.get(f"/conversations/{_conversation(h)}/background/{call}").status_code == 404
    _event(h, {"type": "session.closed", "usage": {"seconds": 9}, "reason": "close_requested"})
    _until(lambda: h.get(url).status_code == 404)
