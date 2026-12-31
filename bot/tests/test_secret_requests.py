"""Secret requests (``secret_requests``): an agent's tool asks the user for a password through the app, which shows a
``secret`` notice (protocol 2.18) and answers with ``POST /app/v2/secrets/{id}``; the value reaches only the tool."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from claude_assistant.embedded_mcp import combine_mcp_apps, secret_endpoint
from claude_assistant.secret_requests import SecretError, SecretRequests, secret_env
from claude_assistant.secret_sealing import SealError, SecretIdentity
from tests.fakes import V2Harness, harness_auth, sealed, v2_valid
from tests.test_app_v2_operations import _started


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    harness.core.secrets = SecretRequests(harness.store, harness.app.show_secret, SecretIdentity.load(tmp_path))
    yield harness
    harness.close()


def _notices(h, cid: str) -> list[dict]:
    return [m for m in h.get(f"/conversations/{cid}/messages").json()["messages"] if m["kind"] == "secret"]


async def _until_pending(h, cid: str) -> dict:
    """The waiting request as an app receives it, so answering it needs everything the wire has to carry."""
    for _ in range(200):
        if h.store.messages.pending_secrets():
            for notice in reversed(await asyncio.to_thread(_notices, h, cid)):
                if notice["secret"]["state"] == "pending":
                    v2_valid("Message", notice)
                    return notice["secret"]
        await asyncio.sleep(0.01)
    raise AssertionError("no request was shown")


def _ask_and_answer(h, cid: str, value, **ask) -> tuple[dict, dict]:
    """Ask in *cid* and answer through the app's route while the ask waits: (the asker's result, the answer)."""
    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "GitHub password", "to sign in", **ask))
        request = await _until_pending(h, cid)
        answered = await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, value))
        return await asking, answered
    result, answered = h.run(scenario)
    return result, answered


def test_the_user_s_value_reaches_only_the_asker(h) -> None:
    h.client.put("/app/v2/devices/phone", headers=h.headers, json={
        "kind": "fcm", "token": "tok-phone", "name": "Pixel 9", "capabilities": []})
    cid = _started(h, h.topic())
    pushed = len(h.push.sent)
    result, answered = _ask_and_answer(h, cid, "hunter2")
    assert result == {"status": "provided", "value": "hunter2"}
    assert answered.status_code == 200
    v2_valid("AnswerSecretResponse", answered.json())
    assert answered.json()["secret"]["state"] == "provided"
    [notice] = _notices(h, cid)
    v2_valid("Message", notice)
    assert notice["role"] == "notice" and notice["secret"]["label"] == "GitHub password"
    assert notice["secret"]["reason"] == "to sign in" and notice["secret"]["state"] == "provided"
    assert "hunter2" not in json.dumps(notice)
    rows = h.store.db.all("SELECT shown, said, secret FROM messages")
    assert all("hunter2" not in str(tuple(r)) for r in rows), "the value is never stored"
    sent = [data for _, data, _ in h.push.sent[pushed:] if data.get("type") == "message"]
    assert any(d["level"] == "needs_you" and "GitHub password" in d["body"] for d in sent), "it needs Alan"
    assert all("hunter2" not in json.dumps(d) for _, d, _ in h.push.sent)


def test_skipping_tells_the_asker(h) -> None:
    cid = _started(h, h.topic())
    result, answered = _ask_and_answer(h, cid, None)
    assert result["status"] == "skipped"
    assert answered.json()["secret"]["state"] == "skipped"


def test_a_request_nobody_answers_expires(h, monkeypatch) -> None:
    from claude_assistant import secret_requests
    monkeypatch.setattr(secret_requests, "MIN_TIMEOUT_S", 0.05)
    cid = _started(h, h.topic())
    result = h.run(h.core.secrets.ask, cid, "Token", "", timeout_s=0.05)
    assert result["status"] == "expired"
    [notice] = _notices(h, cid)
    assert notice["secret"]["state"] == "expired"
    late = h.post(f"/secrets/{notice['secret']['id']}", {"value": None})
    assert late.status_code == 409 and late.json()["error"] == "secret_closed"
    assert late.json()["details"]["state"] == "expired"


def test_an_asker_that_goes_away_cancels_its_request(h) -> None:
    cid = _started(h, h.topic())

    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "Token"))
        await _until_pending(h, cid)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
    h.run(scenario)
    assert _notices(h, cid)[0]["secret"]["state"] == "cancelled"


def test_requests_left_pending_by_a_stop_are_cancelled_at_start(h) -> None:
    cid = _started(h, h.topic())
    h.run(h.app.show_secret, cid, json.dumps({"id": "sec_old", "label": "Old", "reason": "", "state": "pending",
                                        "expires_at": 9e9}), "Old")
    assert SecretRequests(h.store, h.app.show_secret, h.core.secrets._identity).cancel_stale() == 1
    assert _notices(h, cid)[0]["secret"]["state"] == "cancelled"
    gone = h.post("/secrets/sec_old", {"value": None})
    assert gone.status_code == 409 and gone.json()["details"]["state"] == "cancelled"


def test_answers_are_checked(h) -> None:
    assert h.post("/secrets/sec_nope", {"value": None}).status_code == 404
    assert h.post("/secrets/sec_nope", {}).status_code == 400
    cid = _started(h, h.topic())

    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "Token"))
        request = await _until_pending(h, cid)
        empty = await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, ""))
        long = await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, "x" * 5000))
        ok = await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, "fine"))
        again = await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, "twice"))
        return [r.status_code for r in (empty, long, ok, again)], await asking
    codes, result = h.run(scenario)
    assert codes == [400, 400, 200, 409]
    assert result["value"] == "fine"


def test_only_an_app_conversation_can_ask(h) -> None:
    other = h.store.conversations.create(h.topic(), "chat").id  # no app link: a Discord thread, say
    result = h.run(h.core.secrets.ask, other, "Token")
    assert result["status"] == "unavailable"


def test_a_label_is_one_short_line(h) -> None:
    cid = _started(h, h.topic())
    with pytest.raises(SecretError):
        h.run(h.core.secrets.ask, cid, "   ")

    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "a\nlabel " + "x" * 200, "why " * 300))
        request = await _until_pending(h, cid)
        asking.cancel()
        return request
    request = h.run(scenario)
    assert "\n" not in request["label"] and len(request["label"]) == 80
    assert len(request["reason"]) == 500


# --- The tools' endpoint on the embedded server ---

def _embedded(h):
    auth = harness_auth()
    app = combine_mcp_apps([], auth=auth, secret=secret_endpoint(
        auth, lambda conv: "main" if h.store.conversations.get(conv) else None, lambda: h.core.secrets.ask))
    return auth, app


def test_a_process_asks_with_its_conversation_s_token(h) -> None:
    cid = _started(h, h.topic())
    auth, app = _embedded(h)
    env = secret_env(9400, cid, auth.token("main", cid))
    assert env["CLAUB_SECRET_URL"] == f"http://127.0.0.1:9400/secret/{cid}"

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9400") as client:
            wrong = await client.post(f"/secret/{cid}", json={"label": "x"},
                                      headers={"Authorization": "Bearer " + auth.token("research", cid)})
            asking = asyncio.ensure_future(client.post(
                f"/secret/{cid}", json={"label": "Sudo password", "reason": "apt", "timeout_s": 60},
                headers={"Authorization": f"Bearer {env['CLAUB_SECRET_TOKEN']}"}))
            request = await _until_pending(h, cid)
            await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, "s3cret"))
            return wrong, await asking
    wrong, answered = h.run(scenario)
    assert wrong.status_code == 401
    assert answered.status_code == 200 and answered.json() == {"status": "provided", "value": "s3cret"}


def test_every_process_of_an_app_instance_is_told_where_to_ask(h) -> None:
    cid = _started(h, h.topic())
    identity = h.core.runtime.builder._identity("main", cid, None, port=19401)
    env = identity["layout_env"]
    assert env["CLAUB_SECRET_URL"] == f"http://127.0.0.1:19401/secret/{cid}"
    assert env["CLAUB_SECRET_TOKEN"] == h.core.runtime.builder.harness_auth.token("main", cid)


def test_the_prompt_says_how_to_get_a_password(tmp_path) -> None:
    from claude_assistant.claude_process import SECRET_INSTRUCTIONS, base_instructions
    told = base_instructions(tmp_path, tmp_path, tools=None, secrets=True)
    assert SECRET_INSTRUCTIONS in told and "browser_type_secret" in told
    assert "browser_type_secret" not in base_instructions(tmp_path, tmp_path, tools=None)


def test_the_token_is_not_logged() -> None:
    from claude_assistant.remote import redact_secrets
    line = "exec env CLAUB_SECRET_TOKEN=abc123 CLAUB_SECRET_URL=http://127.0.0.1:19400/secret/c_1 claude"
    assert redact_secrets(line) == ("exec env CLAUB_SECRET_TOKEN=<redacted> "
                                    "CLAUB_SECRET_URL=http://127.0.0.1:19400/secret/c_1 claude")


# --- Hours-long waits: the turn watchdogs pause while a request waits ---

def test_a_waiting_request_marks_its_conversation(h) -> None:
    from claude_assistant.secret_requests import DEFAULT_TIMEOUT_S, waiting
    assert DEFAULT_TIMEOUT_S >= 3600
    cid = _started(h, h.topic())

    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "Token"))
        request = await _until_pending(h, cid)
        during = waiting(cid)
        await asyncio.to_thread(h.post, f"/secrets/{request['id']}", sealed(request, "v1234"))
        await asking
        return during
    assert h.run(scenario) is True
    assert waiting(cid) is False


def test_the_turn_cap_does_not_count_time_waiting_for_the_user() -> None:
    from claude_assistant.claude_process import _capped
    paused = {"on": True}

    async def slow():
        await asyncio.sleep(0.3)
        return "done"

    async def scenario():
        assert await _capped(slow(), 0.1, lambda: paused["on"], step=0.02) == "done"
        paused["on"] = False
        with pytest.raises(asyncio.TimeoutError):
            await _capped(slow(), 0.1, lambda: paused["on"], step=0.02)
    asyncio.run(scenario())


def test_the_cli_waits_longer_than_a_request_but_the_watchdog_does_not() -> None:
    from claude_assistant.claude_process import CLI_MCP_TOOL_TIMEOUT_MS, MCP_TOOL_TIMEOUT_MS, tool_silence
    from claude_assistant.secret_requests import MAX_TIMEOUT_S
    assert CLI_MCP_TOOL_TIMEOUT_MS / 1000 > MAX_TIMEOUT_S
    assert tool_silence({"MCP_TOOL_TIMEOUT": str(CLI_MCP_TOOL_TIMEOUT_MS)}) == tool_silence({})
    assert tool_silence({}) < 3600


# --- Sealing (2.54): only this process can read a value ---

def test_a_value_in_the_clear_or_sealed_for_another_request_is_refused(h) -> None:
    cid = _started(h, h.topic())

    async def scenario():
        asking = asyncio.ensure_future(h.core.secrets.ask(cid, "Token"))
        request = await _until_pending(h, cid)
        url = f"/secrets/{request['id']}"
        clear = await asyncio.to_thread(h.post, url, {"value": "hunter2"})
        key = h.core.secrets._identity.for_request("sec_other", "Token", "")
        stranger = {"id": "sec_other", "label": "Token", "reason": "", "seal": key.seal}
        other = await asyncio.to_thread(h.post, url, sealed(stranger, "hunter2"))
        junk = await asyncio.to_thread(h.post, url, {"value": None, "sealed": {"key": "AAAA", "box": "é"}})
        assert not asking.done(), "a refused answer leaves the request open"
        await asyncio.to_thread(h.post, url, sealed(request, "right"))
        return clear, other, junk, await asking
    clear, other, junk, result = h.run(scenario)
    assert (clear.status_code, clear.json()["error"]) == (400, "sealing_required")
    assert other.status_code == junk.status_code == 400
    assert result["value"] == "right"


def test_the_identity_is_kept_and_vouches_for_what_is_shown(tmp_path) -> None:
    from cryptography.exceptions import InvalidSignature

    from tests.fakes import sealing
    identity = SecretIdentity.load(tmp_path)
    assert SecretIdentity.load(tmp_path).public == identity.public
    assert (tmp_path / "secrets" / "identity.pem").stat().st_mode & 0o777 == 0o600
    request = {"id": "sec_1", "label": "Bank", "reason": "to pay", "seal": identity.for_request("sec_1", "Bank", "to pay").seal}
    sealing.verify(request)
    with pytest.raises(InvalidSignature):
        sealing.verify({**request, "label": "Another bank"})


def test_a_box_hides_the_value_s_length_and_opens_once_for_its_request(tmp_path) -> None:
    identity = SecretIdentity.load(tmp_path)
    key = identity.for_request("sec_1", "PIN", "")
    request = {"id": "sec_1", "label": "PIN", "reason": "", "seal": key.seal}
    short, long = (sealed(request, v)["sealed"] for v in ("1234", "zażółć " * 20))
    assert len(short["box"]) == len(long["box"])
    assert key.open(short) == "1234" and key.open(long) == "zażółć " * 20
    with pytest.raises(SealError):
        identity.for_request("sec_1", "PIN", "").open(short)
