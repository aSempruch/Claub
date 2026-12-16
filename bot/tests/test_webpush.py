"""Web Push: the instance's VAPID key and the sender (v2 slice 5)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import stat

import http_ece
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from claude_assistant.health import Health
from claude_assistant.webpush import (
    KEY_DIR, KEY_FILE, MAX_ORIGIN, WebPushSender, build_sender, checked_subscription, load_or_create_key,
    public_key, subscription_origin,
)


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Browser:
    """A browser's half of a subscription: its key pair and auth secret."""

    def __init__(self, endpoint: str = "https://fcm.googleapis.com/fcm/send/abc123") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = endpoint

    def subscription(self) -> dict:
        point = self.key.public_key().public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint)
        return {"endpoint": self.endpoint, "keys": {"p256dh": b64(point), "auth": b64(self.auth)}}

    def decrypt(self, body: bytes) -> dict:
        return json.loads(http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth, version="aes128gcm"))


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeHttp:
    """An aiohttp session that answers every POST with *status* (or raises) and keeps the requests."""

    def __init__(self, status: int = 201, error: Exception | None = None) -> None:
        self.status, self.error, self.posts = status, error, []

    def post(self, url, *, data, headers, timeout, allow_redirects=True):
        self.posts.append({"url": url, "data": data, "headers": headers, "allow_redirects": allow_redirects})
        if self.error is not None:
            raise self.error
        return _Response(self.status)


# --- The key ---

def test_the_key_is_made_once_with_mode_600_and_reused(tmp_path):
    first = load_or_create_key(tmp_path)
    path = tmp_path / KEY_DIR / KEY_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    written = path.read_bytes()
    again = load_or_create_key(tmp_path)
    assert path.read_bytes() == written and public_key(again) == public_key(first)


def test_the_public_key_is_the_uncompressed_point(tmp_path):
    raw = unb64(public_key(load_or_create_key(tmp_path)))
    assert len(raw) == 65 and raw[0] == 4


@pytest.mark.parametrize("endpoint", [
    "https://fcm.googleapis.com/fcm/send/abc", "https://updates.push.services.mozilla.com/wpush/v2/abc",
    "https://web.push.apple.com/abc", "https://wns2-by3p.notify.windows.com/w/?token=abc",
])
def test_the_browsers_push_services_are_accepted(endpoint):
    assert json.loads(checked_subscription(Browser(endpoint).subscription(), "https://c.example"))["endpoint"] == endpoint


def test_the_key_file_is_written_whole_or_not_at_all(tmp_path, monkeypatch):
    def no_link(src, dst):
        raise OSError("this filesystem has no hard links")

    monkeypatch.setattr(os, "link", no_link)
    key = load_or_create_key(tmp_path)
    directory = tmp_path / KEY_DIR
    assert sorted(p.name for p in directory.iterdir()) == [KEY_FILE], "no partial file is left"
    assert public_key(load_or_create_key(tmp_path)) == public_key(key)


def test_a_file_that_is_not_a_p256_key_is_refused_without_showing_it(tmp_path):
    (tmp_path / KEY_DIR).mkdir()
    (tmp_path / KEY_DIR / KEY_FILE).write_text("not a key: SECRET")
    with pytest.raises(ValueError) as e:
        load_or_create_key(tmp_path)
    assert "SECRET" not in str(e.value) and KEY_FILE in str(e.value)


def test_the_key_is_never_logged(tmp_path, caplog):
    with caplog.at_level("DEBUG"):
        key = load_or_create_key(tmp_path)
    pem = (tmp_path / KEY_DIR / KEY_FILE).read_text()
    secret_lines = [line for line in pem.splitlines() if line and not line.startswith("-----")]
    assert not any(line in caplog.text for line in secret_lines) and public_key(key) not in caplog.text


# --- Subscriptions ---

def test_a_subscription_is_stored_with_the_origin_it_registered_from():
    browser = Browser()
    stored = json.loads(checked_subscription(browser.subscription(), "https://claub.example.com"))
    assert stored == {**browser.subscription(), "origin": "https://claub.example.com"}


@pytest.mark.parametrize("change", [
    {"endpoint": "http://fcm.googleapis.com/fcm/send/x"},
    {"endpoint": "https://127.0.0.1/x"},
    {"endpoint": "https://[::1]/x"},
    {"endpoint": "https://localhost/x"},
    {"endpoint": "https://printer.local/x"},
    {"endpoint": "https://push.example.com/x"},  # not a push service
    {"endpoint": "https://fcm.googleapis.com.evil.example/x"},
    {"endpoint": "https://evilfcm.googleapis.com/x"},
    {"endpoint": "https://fcm.googleapis.com:8443/x"},
    {"endpoint": "https://user@fcm.googleapis.com/x"},
    {"endpoint": "https://fcm.googleapis.com/" + "x" * 3000},
    {"endpoint": 5},
    {"keys": {"p256dh": "short", "auth": "short"}},
    {"keys": None},
])
def test_a_subscription_the_bot_must_not_post_to_is_refused(change):
    with pytest.raises(ValueError):
        checked_subscription({**Browser().subscription(), **change}, "https://claub.example.com")
    with pytest.raises(ValueError):
        checked_subscription("not an object", "https://claub.example.com")


# --- Sending ---

def _send(sender, browser, data, ttl_s=3600):
    target = checked_subscription(browser.subscription(), "https://claub.example.com")
    return asyncio.run(sender.send(target, data, ttl_s=ttl_s))


def test_what_is_sent_decrypts_in_the_browser_and_is_signed_for_its_push_service(tmp_path):
    key = load_or_create_key(tmp_path)
    http, browser = FakeHttp(201), Browser()
    sender = WebPushSender(key, http)
    data = {"type": "message", "conversation_id": "c_1", "body": "VT is simplest › é"}
    assert _send(sender, browser, data, ttl_s=120) == "ok"
    post = http.posts[0]
    assert post["url"] == browser.endpoint
    assert browser.decrypt(post["data"]) == data
    assert b"VT is simplest" not in post["data"]
    headers = post["headers"]
    assert (headers["Content-Encoding"], headers["TTL"], headers["Urgency"]) == ("aes128gcm", "120", "high")
    scheme, _, rest = headers["Authorization"].partition(" ")
    parts = dict(p.strip().split("=", 1) for p in rest.split(","))
    assert scheme == "vapid" and parts["k"] == sender.public_key
    claims = jwt.decode(parts["t"], key.public_key(), algorithms=["ES256"], audience="https://fcm.googleapis.com")
    assert claims["sub"] == "https://claub.example.com"
    assert 0 < claims["exp"] - __import__("time").time() <= 24 * 3600


def test_the_token_is_reused_for_the_same_push_service(tmp_path):
    http, browser = FakeHttp(201), Browser()
    sender = WebPushSender(load_or_create_key(tmp_path), http)
    _send(sender, browser, {"a": "1"})
    _send(sender, browser, {"a": "2"})
    assert http.posts[0]["headers"]["Authorization"] == http.posts[1]["headers"]["Authorization"]
    assert http.posts[0]["data"] != http.posts[1]["data"]  # a new salt and key every time


@pytest.mark.parametrize("status,result", [(201, "ok"), (200, "ok"), (404, "unregistered"), (410, "unregistered"),
                                           (429, "error"), (500, "error"), (403, "error"), (301, "error")])
def test_the_push_services_answer_becomes_a_result_word(tmp_path, status, result):
    sender = WebPushSender(load_or_create_key(tmp_path), FakeHttp(status))
    assert _send(sender, Browser(), {"type": "message"}) == result


def test_a_timeout_or_a_broken_subscription_is_an_error_not_a_crash(tmp_path, caplog):
    sender = WebPushSender(load_or_create_key(tmp_path), FakeHttp(error=asyncio.TimeoutError()))
    assert _send(sender, Browser("https://fcm.googleapis.com/fcm/send/SECRETPATH"), {"type": "message"}) == "error"
    assert "SECRETPATH" not in caplog.text  # the endpoint's path is the subscription's secret
    assert asyncio.run(sender.send("not json", {"type": "message"}, ttl_s=60)) == "error"


def test_redirects_are_not_followed_and_a_stored_endpoint_elsewhere_is_never_posted_to(tmp_path):
    http = FakeHttp(201)
    sender = WebPushSender(load_or_create_key(tmp_path), http)
    assert _send(sender, Browser(), {"type": "message"}) == "ok"
    assert http.posts[0]["allow_redirects"] is False
    stored = json.dumps({**Browser("https://10.0.0.5/x").subscription(), "origin": "https://c.example"})
    assert asyncio.run(sender.send(stored, {"type": "message"}, ttl_s=60)) == "error"
    assert len(http.posts) == 1


def test_a_subscription_the_push_service_keeps_refusing_is_given_up(tmp_path):
    """401 or 403 means it was made with another key; the browser subscribes again at its next load."""
    http, browser = FakeHttp(403), Browser()
    sender = WebPushSender(load_or_create_key(tmp_path), http)
    assert [_send(sender, browser, {"a": "1"}) for _ in range(3)] == ["error", "error", "unregistered"]
    http.status = 201
    assert _send(sender, browser, {"a": "1"}) == "ok"
    http.status = 401
    assert [_send(sender, browser, {"a": "1"}) for _ in range(2)] == ["error", "error"], "a success starts the count over"


def test_text_is_sent_as_utf8_not_as_escapes(tmp_path, monkeypatch):
    from claude_assistant import webpush

    seen = []
    real = webpush.encrypt
    monkeypatch.setattr(webpush, "encrypt", lambda payload, *a: seen.append(payload) or real(payload, *a))
    sender = WebPushSender(load_or_create_key(tmp_path), FakeHttp(201))
    _send(sender, Browser(), {"body": "Investing \u203a é"})
    assert "Investing \u203a é".encode() in seen[0]


def test_subscription_origin_uses_origin_header_or_falls_back_to_host():
    assert subscription_origin({"Origin": "https://claub.example.com"}) == "https://claub.example.com"
    assert subscription_origin({"origin": "http://localhost:8080"}) == "http://localhost:8080"
    assert subscription_origin({"origin": "ftp://bad.example", "host": "app.example"}) == "https://app.example"
    assert subscription_origin({"origin": "https://" + "a" * MAX_ORIGIN, "Host": "app.example"}) == "https://app.example"
    assert subscription_origin({}) == "https://localhost"


def test_build_sender_turns_webpush_off_and_reports_health_on_broken_key(tmp_path):
    (tmp_path / KEY_DIR).mkdir()
    (tmp_path / KEY_DIR / KEY_FILE).write_text("not a key")
    health = Health(None)
    assert build_sender(tmp_path, FakeHttp(201), health=health) is None
    assert health.snapshot()["webpush"]["ok"] is False
    assert "Web Push is off" in health.snapshot()["webpush"]["error"]
