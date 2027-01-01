"""An embedding app's own login (``app.access`` ``{device, embed}``; ``app_v2/embed_access.py``): that embed's
conversations, and nothing else of the server."""
from __future__ import annotations

import asyncio
import json
import re
import uuid

import pytest
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from claude_assistant.access import AccessConfig, Actor, AuthentikVerifier, build_app_auth
from claude_assistant.config import load_config
from claude_assistant.secret_requests import SecretRequests
from claude_assistant.secret_sealing import SecretIdentity
from claude_assistant.store import Store
from tests.fakes import ACCESS_AUD, ACCESS_PHONE, ACCESS_TEAM, V2Harness, make_topics
from tests.test_app_v2_events import _idle, _start, _until
from tests.test_claub_config import compile_source

SHOP = "0123456789abcdef.access"

# Every route open to the login, and no other: what an embedded conversation needs.
OPEN = {
    ("GET", "/embeds"), ("PUT", "/embeds/{name}/conversations/{key}"),
    ("POST", "/embeds/{name}/conversations/{key}/messages"),
    ("GET", "/conversations/{id}"), ("GET", "/conversations/{id}/messages"), ("POST", "/conversations/{id}/messages"),
    ("POST", "/conversations/{id}/interrupt"), ("POST", "/conversations/{id}/send-now"),
    ("POST", "/conversations/{id}/read"), ("GET", "/attachments/{id}"), ("POST", "/secrets/{id}"),
}


@pytest.fixture
def h(tmp_path, monkeypatch):
    first = Store.open(tmp_path / "data" / "claub.sqlite3")
    make_topics(first, tmp_path, ("main", "research"), titles={"main": "Main"}, channels={"main": "100"})
    topic = first.topics.id_of("main")
    first.close()
    (web := tmp_path / "web").mkdir()
    (web / "index.html").write_text("the app")
    spec = {"topic": topic, "context": None, "replies": None}
    harness = V2Harness(tmp_path, monkeypatch, web_root=web, config={"embeds": {"shop": spec, "desk": spec}})
    harness.core.secrets = SecretRequests(harness.store, harness.app.show_secret, SecretIdentity.load(tmp_path))
    config = AccessConfig(ACCESS_TEAM, ACCESS_AUD, ("alan@example.com",),
                          {ACCESS_PHONE: "pixel-9", SHOP: {"device": "shop-app", "embed": "shop"}})
    harness.app.v2.auth = build_app_auth(type(harness.config)(app_enabled=True, app_access=config),
                                         fetch=harness.keys.certs)
    harness.shop = {"Cf-Access-Jwt-Assertion": harness.keys.token(common_name=SHOP, sub="")}
    yield harness
    harness.close()


def shop(h, method: str, path: str, body=None):
    return h.client.request(method, "/app/v2" + path, json=body, headers=h.shop)


def mine(h, key: str = "cust-7") -> str:
    r = shop(h, "PUT", f"/embeds/shop/conversations/{key}", {"title": "Ada"})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def say(text: str = "hi") -> dict:
    return {"client_id": str(uuid.uuid4()), "text": text}


def test_every_other_route_and_socket_is_refused(h) -> None:
    """Over the app's own route table, so a route added later is closed until it is listed here."""
    conversation = mine(h)
    opened, sockets = set(), set()
    for route in h.app.v2.routes():
        template = route.path.removeprefix("/app/v2")
        path = re.sub(r"\{[^}]+\}", conversation, route.path)
        if isinstance(route, WebSocketRoute):
            try:
                with h.client.websocket_connect(path, headers=h.shop):
                    sockets.add(template)
            except WebSocketDisconnect as refused:  # the denial response's own class is one
                assert refused.status_code == 403, template
            continue
        for method in route.methods - {"HEAD"}:
            r = h.client.request(method, path, json={}, headers=h.shop)
            if r.status_code == 403:
                assert r.json()["error"] == "forbidden"
            else:
                opened.add((method, template))
    assert opened == OPEN and sockets == {"/events"}


def test_nor_the_web_app_or_a_page(h) -> None:
    assert h.client.get("/", headers=h.headers).status_code == 200
    assert h.client.get("/", headers=h.shop).status_code == 403
    assert h.client.get("/app/pages/p_1", headers=h.shop).status_code == 403


def test_its_own_conversations_work_as_before(h) -> None:
    assert shop(h, "GET", "/embeds").json() == {"embeds": [{"name": "shop", "topic_id": h.topic()}]}
    cid = mine(h)
    sent = shop(h, "POST", f"/conversations/{cid}/messages", say())
    assert sent.status_code == 201, sent.text
    _idle(h, cid)
    assert shop(h, "POST", "/embeds/shop/conversations/cust-7/messages", say("news")).status_code == 201
    _idle(h, cid)
    messages = shop(h, "GET", f"/conversations/{cid}/messages").json()["messages"]
    assert {m["role"] for m in messages} == {"user", "agent"}
    assert shop(h, "POST", f"/conversations/{cid}/read", {"through": messages[-1]["id"]}).json()["unread"] == 0
    for action in ("interrupt", "send-now"):
        assert shop(h, "POST", f"/conversations/{cid}/{action}").status_code == 200


def test_other_conversations_look_like_none(h) -> None:
    other = _start(h, "private")
    _idle(h, other)
    desk = h.client.put("/app/v2/embeds/desk/conversations/t1", json={}, headers=h.headers).json()["id"]
    for cid in (other, desk):
        for method, path, body in (("GET", "", None), ("GET", "/messages", None), ("POST", "/messages", say()),
                                   ("POST", "/interrupt", None), ("POST", "/send-now", None),
                                   ("POST", "/read", {"through": "m_1"})):
            r = shop(h, method, f"/conversations/{cid}{path}", body)
            missing = shop(h, method, f"/conversations/c_missing{path}", body)
            assert (r.status_code, r.json()["error"]) == (missing.status_code, missing.json()["error"])
            assert r.status_code == 404
    assert len(h.get(f"/conversations/{other}/messages").json()["messages"]) == 2
    for method, path in (("PUT", "/embeds/desk/conversations/t1"), ("POST", "/embeds/desk/conversations/t1/messages")):
        assert shop(h, method, path, say()).json()["error"] == "unknown_embed"


def test_a_known_client_id_of_another_conversation_says_nothing(h) -> None:
    body = say("private")
    other = h.post("/conversations", {"topic_id": h.topic(), **body}).json()["conversation"]["id"]
    _idle(h, other)
    r = shop(h, "POST", f"/conversations/{mine(h)}/messages", body)
    assert r.status_code == 409 and other not in r.text


def test_attachments_only_of_its_own_conversations(h) -> None:
    def attached(cid: str) -> str:
        files = {"file": ("a.txt", b"bytes", "text/plain")}
        upload = h.client.post("/app/v2/uploads", files=files, headers=h.headers).json()["id"]
        assert shop(h, "GET", f"/attachments/{upload}").status_code == 404  # no message has it yet
        assert h.post(f"/conversations/{cid}/messages", {**say(), "attachments": [upload]}).status_code == 201
        _idle(h, cid)
        return upload

    other = _start(h, "private")
    _idle(h, other)
    assert shop(h, "GET", f"/attachments/{attached(mine(h))}").content == b"bytes"
    assert shop(h, "GET", f"/attachments/{attached(other)}").status_code == 404


def test_secret_requests_only_of_its_own_conversations(h) -> None:
    other = _start(h, "private")
    _idle(h, other)
    for cid, status in ((mine(h), 200), (other, 404)):
        async def scenario(cid=cid):
            asking = asyncio.ensure_future(h.core.secrets.ask(cid, "Password"))
            while not (pending := h.store.messages.pending_secrets()):
                await asyncio.sleep(0.01)
            request = json.loads(pending[0].secret)["id"]
            answer = await asyncio.to_thread(shop, h, "POST", f"/secrets/{request}", {"value": None})
            if answer.status_code != 200:
                assert not asking.done()
                await asyncio.to_thread(h.post, f"/secrets/{request}", {"value": None})
            await asking
            return answer.status_code
        assert h.run(scenario) == status


def test_the_live_feed_and_its_replay_hold_only_its_own(h) -> None:
    start = h.get("/sync").json()["seq"]
    other = _start(h, "private one")
    _idle(h, other)
    cid = mine(h)
    with h.client.websocket_connect(f"/app/v2/events?after={start}", headers=h.shop) as ws:
        _, replay = _until(ws, lambda f: f["type"] == "caught_up")
        h.post(f"/conversations/{other}/messages", say("private two"))
        _idle(h, other)
        h.client.patch("/app/v2/settings", json={}, headers=h.headers)
        h.run(h.app.v2.events.ephemeral, {"type": "usage", "secret": "private"})
        h.run(h.app.v2.events.ephemeral, {"type": "activity", "conversation_id": other, "secret": "private"})
        h.run(h.app.v2.events.ephemeral, {"type": "a_new_frame", "conversation_id": cid, "secret": "private"})
        shop(h, "POST", f"/conversations/{cid}/messages", say("mine"))
        _, live = _until(ws, lambda f: f["type"] == "message" and f["message"]["role"] == "agent")
    seen = replay + live
    assert {f["type"] for f in seen} <= {"hello", "caught_up", "conversation", "message", "activity", "reply_delta",
                                         "turn_status", "deleted"}
    about = {f.get("conversation_id") or (f.get("message") or {}).get("conversation_id") or f["conversation"]["id"]
             for f in seen if f["type"] not in ("hello", "caught_up", "deleted")}
    assert about == {cid} and "private" not in json.dumps(seen)


def test_a_presence_from_it_is_ignored(h) -> None:
    with h.client.websocket_connect("/app/v2/events", headers=h.shop) as ws:
        _until(ws, lambda f: f["type"] == "caught_up")
        ws.send_json({"type": "presence", "device_id": "phone", "visible": True, "active": True,
                      "conversation_id": None})
        cid = mine(h)
        _, seen = _until(ws, lambda f: f["type"] == "conversation" and f["conversation"]["id"] == cid)
        assert "presence_ack" not in {f["type"] for f in seen}


def test_authentik_s_service_accounts_take_an_embed_too() -> None:
    import time

    import jwt

    verifier = AuthentikVerifier("https://a.example.com/", "aud", "s" * 64, (),
                                 {"phone": "android", "claub-shop": {"device": "shop-app", "embed": "shop"}})
    for username, actor in (("phone", Actor("android", "device")), ("claub-shop", Actor("shop-app", "device", "shop"))):
        token = jwt.encode({"iss": "https://a.example.com/", "aud": "aud", "exp": int(time.time()) + 60, "email": "",
                            "preferred_username": username}, "s" * 64, algorithm="HS256")
        assert asyncio.run(verifier.verify(token)) == actor


def test_the_config_checks_the_embed(tmp_path) -> None:
    def load(device, name):
        (home := tmp_path / name).mkdir()
        return load_config(compile_source(home, {
            "embeds": {"shop": {"topic": "t_1"}},
            "app": {"access": {"team_domain": "t.cloudflareaccess.com", "aud": "a", "service_tokens": {SHOP: device}}},
        })).app_access.service_tokens

    good = {"device": "shop-app", "embed": "shop"}
    assert load(good, "good") == {SHOP: good}
    for name, bad, match in (("typo", {**good, "embed": "shpo"}, "no shpo"), ("no-embed", {"device": "x"}, "embed"),
                             ("no-device", {"embed": "shop"}, "device"), ("extra", {**good, "admin": "x"}, "admin")):
        with pytest.raises(ValueError, match=match):
            load(bad, name)
