"""Push: the FCM payload, unregistered-token cleanup, and the no-credentials fallback.

The HTTP session and the service-account credentials are stubs: no test reaches FCM.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from google.oauth2 import service_account

from claude_assistant import push
from claude_assistant.notifications import Notifications
from claude_assistant.push import MAX_TOKEN_LEN, FcmSender, NoPush, build_sender, checked_token
from claude_assistant.reach import ReachStore

pytestmark = pytest.mark.asyncio
_LOADED: dict = {}


UNREGISTERED_BODY = json.dumps({"error": {"code": 404, "status": "NOT_FOUND", "message": "gone", "details": [
    {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": "UNREGISTERED"}]}})
NOT_FOUND_BODY = json.dumps({"error": {"code": 404, "status": "NOT_FOUND", "message": "Requested entity was not found."}})


class _Response:
    def __init__(self, status: int, body: str = "{}") -> None:
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class FakeHttp:
    """Stands in for aiohttp.ClientSession: records posts, answers per token."""

    def __init__(self, replies: dict[str, _Response] | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[dict] = []

    def post(self, url, *, json, headers, timeout):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return self.replies.get(json["message"]["token"], _Response(200))


class FakeCredentials:
    project_id = "claub-test"
    token = "tok-123"
    valid = True

    def refresh(self, request) -> None:  # pragma: no cover - valid, never refreshed
        raise AssertionError("valid credentials are not refreshed")


@pytest.fixture
def creds_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "sa.json"
    path.write_text("{}")
    def fake_load(filename, scopes=None):
        _LOADED["scopes"] = scopes
        return FakeCredentials()

    monkeypatch.setattr(service_account.Credentials, "from_service_account_file", fake_load)
    return path


@pytest.fixture
def store(tmp_path: Path) -> ReachStore:
    from claude_assistant.store import Store
    return ReachStore(Store.open(tmp_path / "data" / "claub.sqlite3"))


async def test_fcm_payload_shape(creds_file: Path) -> None:
    http = FakeHttp()
    sender = FcmSender(creds_file, http)
    data = {"type": "reminder", "agent": "main", "step": "nag", "reminder_id": "r_1"}

    assert await sender.send("tok-a", data, ttl_s=3600) == "ok"

    call = http.calls[0]
    assert call["url"] == "https://fcm.googleapis.com/v1/projects/claub-test/messages:send"
    assert call["json"] == {
        "message": {
            "token": "tok-a",
            "data": data,
            "android": {"priority": "high", "ttl": "3600s"},
        }
    }
    assert "notification" not in call["json"]["message"]
    assert all(isinstance(v, str) for v in call["json"]["message"]["data"].values())
    assert call["headers"]["Authorization"] == "Bearer tok-123"
    assert call["timeout"].total is not None
    assert _LOADED["scopes"] == ["https://www.googleapis.com/auth/firebase.messaging"]


@pytest.mark.parametrize(
    "response, expected",
    [
        (_Response(404, UNREGISTERED_BODY), "unregistered"),
        (_Response(400, UNREGISTERED_BODY), "unregistered"),
        (_Response(404, "{}"), "error"),
        (_Response(410, "{}"), "error"),
        (_Response(404, NOT_FOUND_BODY), "error"),
        (_Response(404, "UNREGISTERED but not json"), "error"),
        (_Response(429, "{}"), "error"),
        (_Response(503, "{}"), "error"),
        (_Response(500, "boom"), "error"),
        (_Response(200), "ok"),
    ],
)
async def test_send_result_mapping(creds_file: Path, response: _Response, expected: str) -> None:
    sender = FcmSender(creds_file, FakeHttp({"t": response}))
    assert await sender.send("t", {"type": "message"}, ttl_s=60) == expected


async def test_send_transport_failure_is_error(creds_file: Path) -> None:
    class Boom(FakeHttp):
        def post(self, *a, **kw):
            raise OSError("network down")

    assert await FcmSender(creds_file, Boom()).send("t", {}, ttl_s=60) == "error"


async def push_to_devices(sender, store: ReachStore, data: dict, ttl_s: int) -> None:
    """One payload to every registered device, through the notification service."""
    from claude_assistant.notifications import Push

    notifications = Notifications(store.store, None, store, {"fcm": sender})
    await notifications.deliver([Push(d, data, ttl_s) for d in store.store.devices.all()])


async def test_unregistered_token_removes_device(creds_file: Path, store: ReachStore) -> None:
    store.store.devices.register("d1", kind="fcm", target="good", name="Phone")
    store.store.devices.register("d2", kind="fcm", target="stale", name="Old phone")
    store.store.devices.register("d3", kind="fcm", target="flaky", name="Tablet")
    http = FakeHttp({"stale": _Response(404, UNREGISTERED_BODY), "flaky": _Response(500)})

    await push_to_devices(FcmSender(creds_file, http), store, {"type": "message"}, 3600)

    assert {c["json"]["message"]["token"] for c in http.calls} == {"good", "stale", "flaky"}
    assert {d.device_id for d in store.store.devices.all()} == {"d1", "d3"}


async def test_no_credentials_uses_nopush(monkeypatch: pytest.MonkeyPatch, store: ReachStore, caplog) -> None:
    monkeypatch.delenv("CLAUB_FCM_CREDENTIALS", raising=False)
    sender = build_sender(http=None)  # type: ignore[arg-type]
    assert isinstance(sender, NoPush)

    store.store.devices.register("d1", kind="fcm", target="tok", name="Phone")
    with caplog.at_level("INFO", logger=push.log.name):
        assert await sender.send("tok", {}, ttl_s=60) == "error"
        assert await sender.send("tok", {}, ttl_s=60) == "error"
    assert len([r for r in caplog.records if "CLAUB_FCM_CREDENTIALS" in r.message]) == 1
    await push_to_devices(sender, store, {}, 60)
    assert [d.device_id for d in store.store.devices.all()] == ["d1"]


async def test_credentials_path_builds_fcm_sender(
    creds_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUB_FCM_CREDENTIALS", str(creds_file))
    assert isinstance(build_sender(http=FakeHttp()), FcmSender)  # type: ignore[arg-type]


async def test_bare_404_keeps_device(creds_file: Path, store: ReachStore) -> None:
    store.store.devices.register("d1", kind="fcm", target="tok", name="Phone")
    await push_to_devices(FcmSender(creds_file, FakeHttp({"tok": _Response(404, NOT_FOUND_BODY)})), store, {}, 60)
    assert [d.device_id for d in store.store.devices.all()] == ["d1"]


async def test_missing_project_id_fails_loudly(creds_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FakeCredentials, "project_id", None)
    with pytest.raises(ValueError, match="project_id"):
        FcmSender(creds_file, FakeHttp())


async def test_invalid_credentials_refresh_in_a_thread(
    creds_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stale(FakeCredentials):
        valid = False
        token = None

        def refresh(self, request) -> None:
            self.token = "fresh-token"
            self.valid = True

    monkeypatch.setattr(service_account.Credentials, "from_service_account_file", lambda f, scopes=None: Stale())
    threaded: list = []
    real = asyncio.to_thread

    async def spy(fn, *a, **kw):
        threaded.append(fn)
        return await real(fn, *a, **kw)

    monkeypatch.setattr(push.asyncio, "to_thread", spy)
    http = FakeHttp()
    assert await FcmSender(creds_file, http).send("t", {}, ttl_s=60) == "ok"
    assert len(threaded) == 1
    assert http.calls[0]["headers"]["Authorization"] == "Bearer fresh-token"


async def test_concurrent_sends_refresh_expired_credentials_once(creds_file: Path) -> None:
    """Sends that find the token expired at the same moment share one refresh (a lock, rechecked inside)."""
    import threading
    import time

    refreshes: list[int] = []

    class Expired(FakeCredentials):
        valid = False
        token = None

        def refresh(self, request) -> None:
            refreshes.append(threading.get_ident())
            time.sleep(0.05)
            self.token, self.valid = "fresh", True

    sender = FcmSender(creds_file, http := FakeHttp())
    sender._credentials = Expired()
    results = await asyncio.gather(*(sender.send(f"t{i}", {}, ttl_s=60) for i in range(5)))
    assert results == ["ok"] * 5 and len(refreshes) == 1
    assert {c["headers"]["Authorization"] for c in http.calls} == {"Bearer fresh"}


async def test_checked_token_strips_and_rejects_invalid() -> None:
    assert checked_token("  tok-1  ") == "tok-1"
    for wrong_type in (None, 123, True, []):
        with pytest.raises(ValueError, match=r"^token has the wrong type$"):
            checked_token(wrong_type)
    for bad in ("", "   ", "x" * (MAX_TOKEN_LEN + 1)):
        with pytest.raises(ValueError, match=r"^token must be the device's FCM token$"):
            checked_token(bad)
