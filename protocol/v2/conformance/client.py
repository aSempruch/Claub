"""The conformance suite's client: HTTP and WebSocket to /app/v2 and /_test, and nothing else.

Every response body and every frame it receives is validated against protocol/v2/schema.json
(by route and status; an error status against `Error`), and every body a case sends is too,
unless the case means to send a bad one (`raw=True`). A route with no schema entry fails, so a
new endpoint cannot go unchecked.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import jsonschema
from websockets.sync.client import ClientConnection, connect

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "schema.json").read_text())
CLIENT = "conformance/1"
# The names a server sends (`unknown` is only what a client decodes an unknown name to).
PALETTE = [c for c in SCHEMA["$defs"]["TopicColor"]["enum"] if c != SCHEMA["$defs"]["TopicColor"]["x-unknown"]]

_checker = jsonschema.Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _c, v: isinstance(v, int) and not isinstance(v, bool))
_Validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, type_checker=_checker)
_validators: dict[str, Any] = {}


def validate(name: str, value: Any, where: str = "") -> None:
    """Raises AssertionError when *value* is not a valid *name*."""
    v = _validators.get(name)
    if v is None:
        v = _validators[name] = _Validator({"$ref": f"#/$defs/{name}", "$defs": SCHEMA["$defs"]})
    errors = sorted(v.iter_errors(value), key=lambda e: len(list(e.absolute_path)))
    if errors:
        e = errors[0]
        raise AssertionError(f"{where or name}: not a valid {name}: {e.message} at {list(e.absolute_path)}\n"
                             f"{json.dumps(value)[:2000]}")


# (method, path pattern under /app/v2 or /_test, request body def or None, {status: response def}).
# A response def of None means a body that is not JSON (bytes, text) or no body.
ID = r"[^/]+"
ROUTES: list[tuple[str, str, str | None, dict[int, str | None]]] = [
    ("GET", "/sync", None, {200: "SyncResponse"}),
    ("GET", "/changes", None, {200: "ChangesResponse"}),
    ("GET", "/topics", None, {200: "TopicsResponse"}),
    ("POST", "/topics", "CreateTopicRequest", {201: "Topic"}),
    ("GET", f"/topics/{ID}", None, {200: "Topic"}),
    ("PATCH", f"/topics/{ID}", "PatchTopicRequest", {200: "Topic"}),
    ("DELETE", f"/topics/{ID}", "DeleteTopicRequest", {204: None}),
    ("POST", f"/topics/{ID}/move", "MoveTopicRequest", {200: "MoveTopicResponse"}),
    ("POST", f"/topics/{ID}/close", None, {200: "CloseTopicResponse"}),
    ("POST", f"/topics/{ID}/reopen", None, {200: "ReopenTopicResponse"}),
    ("POST", f"/topics/{ID}/prepare", None, {200: "PrepareResponse"}),
    ("GET", f"/topics/{ID}/avatar", None, {200: None}),
    ("GET", f"/topics/{ID}/log", None, {200: "TopicLogResponse"}),
    ("GET", f"/topics/{ID}/instructions", None, {200: None}),
    ("PUT", f"/topics/{ID}/instructions", None, {200: None}),
    ("GET", "/conversations", None, {200: "ConversationsResponse"}),
    ("POST", "/conversations", "CreateConversationRequest", {200: "CreateConversationResponse",
                                                             201: "CreateConversationResponse"}),
    ("POST", "/route", "RouteRequest", {200: "RouteResponse", 201: "RouteResponse"}),
    ("GET", f"/conversations/{ID}", None, {200: "Conversation"}),
    ("PATCH", f"/conversations/{ID}", "PatchConversationRequest", {200: "Conversation"}),
    ("POST", f"/conversations/{ID}/move", "MoveConversationRequest", {200: "MoveConversationResponse"}),
    ("POST", f"/conversations/{ID}/promote", "PromoteRequest", {201: "PromoteResponse"}),
    ("POST", f"/conversations/{ID}/(trash|restore|clear|unread)", None, {200: "Conversation"}),
    ("POST", f"/conversations/{ID}/compact", None, {202: "Conversation"}),
    ("POST", f"/conversations/{ID}/read", "ReadRequest", {200: "Conversation"}),
    ("POST", f"/conversations/{ID}/(interrupt|send-now)", None, {200: "InterruptResponse"}),
    ("GET", f"/conversations/{ID}/messages", None, {200: "MessagesResponse"}),
    ("POST", f"/conversations/{ID}/messages", "SendMessageRequest", {200: "SendMessageResponse",
                                                                    201: "SendMessageResponse"}),
    ("GET", "/embeds", None, {200: "EmbedsResponse"}),
    ("PUT", f"/embeds/{ID}/conversations/{ID}", "EmbedConversationRequest", {200: "Conversation", 201: "Conversation"}),
    ("POST", f"/embeds/{ID}/conversations/{ID}/messages", "EmbedMessageRequest", {200: "EmbedMessageResponse",
                                                                                  201: "EmbedMessageResponse"}),
    ("POST", "/uploads", None, {201: "Attachment"}),
    ("GET", f"/attachments/{ID}", None, {200: None}),
    ("GET", "/search", None, {200: "SearchResponse"}),
    ("GET", "/icons", None, {200: "IconsResponse"}),
    ("GET", f"/pages/{ID}", None, {200: "PageInfo"}),
    ("GET", "/reminders", None, {200: "RemindersResponse"}),
    ("POST", f"/reminders/{ID}/actions", "ReminderActionRequest", {200: "Reminder"}),
    ("GET", "/schedules", None, {200: "SchedulesResponse"}),
    ("POST", f"/schedules/{ID}/(pause|resume)", None, {200: "Schedule"}),
    ("DELETE", f"/schedules/{ID}", None, {204: None}),
    ("GET", "/pins", None, {200: "Pins"}),
    ("PUT", "/pins", "PutPinsRequest", {200: "PinsChange"}),
    ("POST", "/pins", "Pin", {200: "PinsChange"}),
    ("DELETE", f"/pins/{ID}/{ID}", None, {200: "PinsChange"}),
    ("GET", "/settings", None, {200: "Settings"}),
    ("PATCH", "/settings", "PatchSettingsRequest", {200: "Settings"}),
    ("GET", "/status", None, {200: "StatusResponse"}),
    ("GET", "/devices", None, {200: "DevicesResponse"}),
    ("PUT", f"/devices/{ID}", "PutDeviceRequest", {200: "Device"}),
    ("DELETE", f"/devices/{ID}", None, {204: None}),
    ("GET", "/push/webpush-key", None, {200: "WebPushKeyResponse"}),
    ("GET", "/android/releases", None, {200: "AndroidReleaseList"}),
    ("GET", "/android/release", None, {200: "AndroidRelease"}),
    ("PUT", "/android/release", None, {200: "AndroidRelease"}),
    ("GET", "/android/release/apk", None, {200: None}),
    ("GET", f"/messages/{ID}/speech", None, {200: None, 204: None}),
    ("POST", "/calls", "StartCallRequest", {201: "CallResponse"}),
    ("GET", "/calls/current", None, {200: "CurrentCallResponse"}),
    ("POST", f"/calls/{ID}/decline", None, {204: None}),
    ("POST", f"/secrets/{ID}", "AnswerSecretRequest", {200: "AnswerSecretResponse"}),
    ("GET", f"/conversations/{ID}/background/{ID}", None, {200: "BackgroundView"}),
    ("GET", f"/conversations/{ID}/subagents", None, {200: "SubagentList"}),
    ("GET", f"/conversations/{ID}/subagents/{ID}", None, {200: "SubagentTranscript"}),
]
TEST_ROUTES: list[tuple[str, str, str | None, dict[int, str | None]]] = [
    ("POST", "/reset", "TestResetRequest", {200: "TestOk"}),
    ("POST", "/script", "TestScriptRequest", {200: "TestOk"}),
    ("POST", "/route", "TestRouteRequest", {200: "TestOk"}),
    ("POST", "/capabilities", "TestCapabilitiesRequest", {200: "TestOk"}),
    ("POST", "/usage", "TestUsageRequest", {200: "TestOk"}),
    ("POST", "/agent_message", "TestAgentMessageRequest", {201: "TestAgentMessageResponse"}),
    ("POST", "/reminder", "TestReminderRequest", {201: "Reminder"}),
    ("POST", f"/reminder/{ID}/step", "TestReminderStepRequest", {200: "Reminder"}),
    ("POST", "/schedule", "TestScheduleRequest", {201: "Schedule"}),
    ("POST", "/call", "TestCallRequest", {201: "CallResponse"}),
    ("POST", f"/call/{ID}/end", None, {200: "CallResponse"}),
    ("GET", "/pushes", None, {200: "TestPushesResponse"}),
    ("POST", "/clock", "TestClockRequest", {200: "TestClockResponse"}),
    ("POST", "/restart", None, {200: "TestOk"}),
    ("POST", "/admin", "TestAdminRequest", {200: "TestAdminResponse"}),
    ("GET", "/features", None, {200: "TestFeaturesResponse"}),
    ("POST", "/voice", "TestVoiceRequest", {200: "TestVoiceState"}),
    ("POST", "/secret", "TestSecretRequest", {200: "TestSecretResponse"}),
    ("GET", f"/secret/{ID}", None, {200: "TestSecretResponse"}),
    ("POST", "/background", "TestBackgroundRequest", {200: "TestOk"}),
    ("POST", "/background_view", "TestBackgroundViewRequest", {200: "TestOk"}),
    ("POST", "/subagent", "TestSubagentRequest", {200: "TestSubagentResponse"}),
    ("POST", f"/subagent/{ID}", "TestSubagentUpdateRequest", {200: "TestSubagentResponse"}),
]


def _route(routes: list, method: str, path: str) -> tuple[str | None, dict[int, str | None]]:
    for m, pattern, request, responses in routes:
        if m == method and re.fullmatch(pattern, path):
            return request, responses
    raise AssertionError(f"no schema entry for {method} {path}: add it to client.py ROUTES")


class Response:
    def __init__(self, r: httpx.Response) -> None:
        self.status, self.headers, self.content = r.status_code, r.headers, r.content
        self.body: Any = r.json() if r.content and "json" in r.headers.get("content-type", "") else None

    def __getitem__(self, key: str) -> Any:
        return self.body[key]

    def __repr__(self) -> str:
        return f"<{self.status} {json.dumps(self.body)[:300] if self.body is not None else self.content[:100]!r}>"


class Events:
    """One /events socket. Every frame is validated as a ServerFrame."""

    def __init__(self, opening: Any) -> None:
        self._opening = opening
        self.ws: ClientConnection = opening.__enter__()
        self.frames: list[dict] = []

    def recv(self, timeout: float = 5.0) -> dict:
        frame = json.loads(self.ws.recv(timeout=timeout))
        validate("ServerFrame", frame, f"/events frame {frame.get('type')}")
        self.frames.append(frame)
        return frame

    def until(self, pred: Callable[[dict], bool], timeout: float = 10.0) -> dict:
        """Frames until one matches *pred* (it is returned); everything is kept in `frames`."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no matching frame within {timeout} s; got {[f['type'] for f in self.frames]}")
            frame = self.recv(timeout=left)
            if pred(frame):
                return frame

    def send(self, frame: dict) -> None:
        validate("ClientFrame", frame, "/events client frame")
        self.ws.send(json.dumps(frame))

    def close(self) -> None:
        self._opening.__exit__(None, None, None)

    def __enter__(self) -> Events:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class Client:
    def __init__(self, base_url: str, control_url: str, token: str | None = None,
                 headers: dict[str, str] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.control_url = control_url.rstrip("/")
        self.headers = {"X-Claub-Client": CLIENT, **(headers or {})}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.http = httpx.Client(base_url=self.base_url + "/app/v2", timeout=30)
        self.control = httpx.Client(base_url=self.control_url + "/_test", timeout=30)

    # ---- /app/v2

    def request(self, method: str, path: str, body: Any = None, *, expect: int | None = None,
                headers: dict[str, str] | None = None, raw: bool = False, params: dict | None = None,
                files: Any = None, content: bytes | str | None = None, auth: bool = True) -> Response:
        request_def, responses = _route(ROUTES, method, path)
        if body is not None and request_def and not raw:
            validate(request_def, body, f"{method} {path} request")
        sent = {k: v for k, v in self.headers.items() if auth or k != "Authorization"}
        r = Response(self.http.request(method, path, json=body, params=params, files=files, content=content,
                                       headers={**sent, **(headers or {})}))
        self._check(method, path, r, responses)
        if expect is not None:
            assert r.status == expect, f"{method} {path}: expected {expect}, got {r!r}"
        return r

    def _check(self, method: str, path: str, r: Response, responses: dict[int, str | None]) -> None:
        where = f"{method} {path} -> {r.status}"
        if r.status >= 400:
            assert r.body is not None, f"{where}: an error must have a JSON body"
            validate("Error", r.body, where)
        elif r.status in responses:
            if responses[r.status] is not None:
                assert r.body is not None, f"{where}: no JSON body"
                validate(responses[r.status], r.body, where)
        else:
            raise AssertionError(f"{where}: a status the schema does not list ({sorted(responses)})")

    def get(self, path: str, **kw: Any) -> Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> Response:
        return self.request("POST", path, body, **kw)

    def patch(self, path: str, body: Any = None, **kw: Any) -> Response:
        return self.request("PATCH", path, body, **kw)

    def put(self, path: str, body: Any = None, **kw: Any) -> Response:
        return self.request("PUT", path, body, **kw)

    def delete(self, path: str, body: Any = None, **kw: Any) -> Response:
        return self.request("DELETE", path, body, **kw)

    def events(self, after: int | None = None, *, auth: bool = True, query_token: str | None = None) -> Events:
        """The /events socket; *query_token* sends the token as ``?access_token=`` (token mode, for a browser)."""
        url = self.base_url.replace("http", "ws", 1) + "/app/v2/events"
        query = ([f"after={after}"] if after is not None else []) + (
            [f"access_token={query_token}"] if query_token else [])
        if query:
            url += "?" + "&".join(query)
        headers = {k: v for k, v in self.headers.items() if auth or k != "Authorization"}
        return Events(connect(url, additional_headers=headers, open_timeout=10, max_size=None))

    def socket(self, path: str) -> ClientConnection:
        """Another socket under /app/v2 (a call's audio, a quick question), opened; the caller closes it."""
        url = self.base_url.replace("http", "ws", 1) + "/app/v2" + path
        return connect(url, additional_headers=dict(self.headers), open_timeout=10, max_size=None)

    # ---- /_test

    def test(self, method: str, path: str, body: Any = None, *, expect: int | None = None) -> Response:
        request_def, responses = _route(TEST_ROUTES, method, path)
        if body is not None and request_def:
            validate(request_def, body, f"/_test{path} request")
        r = Response(self.control.request(method, path, json=body))
        self._check(method, "/_test" + path, r, responses)
        if expect is not None:
            assert r.status == expect, f"/_test{path}: expected {expect}, got {r!r}"
        return r

    def close(self) -> None:
        self.http.close()
        self.control.close()

    # ---- conveniences built from the above

    def sync(self) -> dict:
        return self.get("/sync", expect=200).body

    def changes(self, after: int, limit: int | None = None) -> dict:
        params = {"after": after} | ({"limit": limit} if limit else {})
        return self.get("/changes", params=params, expect=200).body

    def drain(self, after: int) -> tuple[list[dict], int]:
        """Every feed item after *after*, following `more`; returns (items, cursor)."""
        items: list[dict] = []
        while True:
            page = self.changes(after)
            items += page["items"]
            after = page["seq"]
            if not page["more"]:
                return items, after

    def start(self, text: str, topic_id: str | None, **extra: Any) -> dict:
        """POST /conversations; returns the 201 body."""
        return self.post("/conversations", {"topic_id": topic_id, "client_id": new_client_id(), "text": text, **extra},
                         expect=201).body

    def send(self, conversation_id: str, text: str, **extra: Any) -> dict:
        return self.post(f"/conversations/{conversation_id}/messages",
                         {"client_id": new_client_id(), "text": text, **extra}, expect=201).body

    def messages(self, conversation_id: str, **params: Any) -> dict:
        return self.get(f"/conversations/{conversation_id}/messages", params=params or None, expect=200).body

    def conversation(self, conversation_id: str) -> dict:
        return self.get(f"/conversations/{conversation_id}", expect=200).body

    def wait_conversation(self, conversation_id: str, pred: Callable[[dict], bool], timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            c = self.conversation(conversation_id)
            if pred(c):
                return c
            if time.monotonic() > deadline:
                raise AssertionError(f"conversation never reached the state wanted: {json.dumps(c)[:1500]}")
            time.sleep(0.05)

    def wait_idle(self, conversation_id: str, timeout: float = 10.0) -> dict:
        return self.wait_conversation(conversation_id, lambda c: c["run"] == "idle", timeout)


def new_client_id() -> str:
    return str(uuid.uuid4())


def top_level(sync: dict) -> list[dict]:
    """The topics right below the root, in order."""
    root = next(t for t in sync["topics"] if t["parent_id"] is None)
    return sorted((t for t in sync["topics"] if t["parent_id"] == root["id"]), key=lambda t: t["position"])


def open_topic(sync: dict) -> dict:
    """An open topic below the root to talk in."""
    return next(t for t in top_level(sync) if t["state"] == "open")
