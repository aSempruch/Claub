"""In-memory fake of Claub's app protocol v2 (protocol/v2/schema.json), with the /_test control interface.

Run: uv run --project protocol/v2/fake python protocol/v2/fake/fake_claub.py --port 9421 --token dev-token

Everything under /app/v2 needs `Authorization: Bearer <token>` (the conformance server's token
auth, actor `dev`). /_test/* needs nothing and is the same control interface the real server's
conformance runtime offers (see README.md).

Like the server, the fake keeps resources and one counter: every change stamps the resource
with the next number, and everything a client sees is serialised from the stored facts when it
is read (attention, bucket, live, resolved settings, topic paths).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import datetime
import hashlib
import json
import math
import re
import secrets
import struct
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from aiohttp import WSCloseCode, WSMsgType, web
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

API = "/app/v2"
PROTOCOL = {"major": 2, "minor": 54}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_PINNED_MODELS = ("opus", "sonnet", "gemini-4-neon")
# How long a call outlives its audio socket closing without a hangup.
LOST_GRACE_S = 20.0
FEATURES = [
    "sync", "topics.read", "conversations.list", "messages.page", "send", "send.dispositions", "changes",
    "events", "run", "interrupt", "send_now", "auth", "client_version", "uploads", "read_marks", "attention", "clock",
    "pins", "activity", "reply_delta", "topics.create", "topics.patch", "topics.log", "topics.move",
    "topics.close", "topics.reopen", "topics.delete", "conversations.patch", "conversations.move",
    "conversations.promote", "conversations.trash", "conversations.clear", "conversations.compact", "idempotency", "admin", "search",
    "schedules", "reminders", "devices", "presence", "pushes", "calls", "ask", "dictate", "dictate_resume", "restart", "route",
    "top_level", "instructions", "log", "schedules.summary", "capabilities_switch", "usage_switch", "background_switch", "background_view_switch", "pinned_links_switch",
    "context_switch",
    "dictate_drop",
    "secrets",
    "subagents",
    "continuation_switch",
    "speech",
    "prepare",
    "embeds",
]
TOPIC_CAP = 4096  # TOPIC.md bytes: a write may not take a file over it, or grow one already over it
CAPABILITIES = ["background_view", "calls", "ask", "speech", "dictate", "dictate_resume", "dictate_marks", "webpush", "instructions", "prepare", "route",
                "subagents", "top_level"]
PALETTE = ["red", "orange", "amber", "green", "teal", "cyan", "blue", "indigo", "pink", "slate"]
STEPS = ["quiet", "bubble", "nag", "call"]
SETTING_KEYS = ["model", "effort", "voice", "grants", "browser_profile", "skills", "avatar", "heartbeat",
                "ceiling", "notify", "color", "start_dir", "emoji", "icon", "ephemeral", "quiet"]
# A few Material Design icons (2.44), name to SVG path: the server ships the whole set, the fake these.
ICONS = {
    "thermometer": "M15 13V5A3 3 0 0 0 9 5V13A5 5 0 1 0 15 13M12 4A1 1 0 0 1 13 5V8H11V5A1 1 0 0 1 12 4Z",
    "thermometer-low": "M15 13V5A3 3 0 0 0 9 5V13A5 5 0 1 0 15 13M12 4A1 1 0 0 1 13 5V12H11V5A1 1 0 0 1 12 4Z",
    "flask": "M6,22A3,3 0 0,1 3,19C3,18.4 3.18,17.84 3.5,17.37L9,7.81V6A1,1 0 0,1 8,5V4A2,2 0 0,1 10,2H14A2,2 0 0,1 16,4V5A1,1 0 0,1 15,6V7.81L20.5,17.37C20.82,17.84 21,18.4 21,19A3,3 0 0,1 18,22H6M5,19A1,1 0 0,0 6,20H18A1,1 0 0,0 19,19C19,18.79 18.93,18.59 18.82,18.43L16.53,14.47L14,17L8.93,11.93L5.18,18.43C5.07,18.59 5,18.79 5,19M13,10A1,1 0 0,0 12,11A1,1 0 0,0 13,12A1,1 0 0,0 14,11A1,1 0 0,0 13,10Z",
    "sail-boat": "M3 13.5L11 2.03V13.5H3M12.5 13.5C13.85 9.75 13.67 4.71 12.5 1C17.26 2.54 20.9 8.4 20.96 13.5H12.5M21.1 17.08C20.69 17.72 20.21 18.27 19.65 18.74C19 18.45 18.42 18 17.96 17.5C16.47 19.43 13.46 19.43 11.97 17.5C10.5 19.43 7.47 19.43 6 17.5C5.5 18 4.95 18.45 4.3 18.74C3.16 17.8 2.3 16.46 2 15H21.94C21.78 15.75 21.5 16.44 21.1 17.08M20.96 23C19.9 23 18.9 22.75 17.96 22.25C16.12 23.25 13.81 23.25 11.97 22.25C10.13 23.25 7.82 23.25 6 22.25C4.77 22.94 3.36 23.05 2 23V21C3.41 21.05 4.77 20.9 6 20C7.74 21.25 10.21 21.25 11.97 20C13.74 21.25 16.2 21.25 17.96 20C19.17 20.9 20.54 21.05 21.94 21V23H20.96Z",
    "home": "M10,20V14H14V20H19V12H22L12,3L2,12H5V20H10Z",
    "home-lock": "M12,3L2,12H5V20H19V12H22L12,3M12,9A3,3 0 0,1 15,12V13H16V17H8V13H9V12A3,3 0 0,1 12,9M12,11A1,1 0 0,0 11,12V13H13V12C13,11.5 12.6,11 12,11Z",
    "school": "M12,3L1,9L12,15L21,10.09V17H23V9M5,13.18V17.18L12,21L19,17.18V13.18L12,17L5,13.18Z",
    "robot": "M12,2A2,2 0 0,1 14,4C14,4.74 13.6,5.39 13,5.73V7H14A7,7 0 0,1 21,14H22A1,1 0 0,1 23,15V18A1,1 0 0,1 22,19H21V20A2,2 0 0,1 19,22H5A2,2 0 0,1 3,20V19H2A1,1 0 0,1 1,18V15A1,1 0 0,1 2,14H3A7,7 0 0,1 10,7H11V5.73C10.4,5.39 10,4.74 10,4A2,2 0 0,1 12,2M7.5,13A2.5,2.5 0 0,0 5,15.5A2.5,2.5 0 0,0 7.5,18A2.5,2.5 0 0,0 10,15.5A2.5,2.5 0 0,0 7.5,13M16.5,13A2.5,2.5 0 0,0 14,15.5A2.5,2.5 0 0,0 16.5,18A2.5,2.5 0 0,0 19,15.5A2.5,2.5 0 0,0 16.5,13Z",
    "server": "M4,1H20A1,1 0 0,1 21,2V6A1,1 0 0,1 20,7H4A1,1 0 0,1 3,6V2A1,1 0 0,1 4,1M4,9H20A1,1 0 0,1 21,10V14A1,1 0 0,1 20,15H4A1,1 0 0,1 3,14V10A1,1 0 0,1 4,9M4,17H20A1,1 0 0,1 21,18V22A1,1 0 0,1 20,23H4A1,1 0 0,1 3,22V18A1,1 0 0,1 4,17M9,5H10V3H9V5M9,13H10V11H9V13M9,21H10V19H9V21M5,3V5H7V3H5M5,11V13H7V11H5M5,19V21H7V19H5Z",
    "flask-outline": "M5,19A1,1 0 0,0 6,20H18A1,1 0 0,0 19,19C19,18.79 18.93,18.59 18.82,18.43L13,8.35V4H11V8.35L5.18,18.43C5.07,18.59 5,18.79 5,19M6,22A3,3 0 0,1 3,19C3,18.4 3.18,17.84 3.5,17.37L9,7.81V6A1,1 0 0,1 8,5V4A2,2 0 0,1 10,2H14A2,2 0 0,1 16,4V5A1,1 0 0,1 15,6V7.81L20.5,17.37C20.82,17.84 21,18.4 21,19A3,3 0 0,1 18,22H6M13,16L14.34,14.66L16.27,18H7.73L10.39,13.39L13,16M12.5,12A0.5,0.5 0 0,1 13,12.5A0.5,0.5 0 0,1 12.5,13A0.5,0.5 0 0,1 12,12.5A0.5,0.5 0 0,1 12.5,12Z",
}
MERGED = ("voice", "heartbeat")
DEFAULTS = {"model": "opus", "effort": "high", "voice": {"model": "opus"}, "heartbeat": {}, "notify": "all"}
# The connections a topic below the root could be given, with their tools (brokerage's not yet listed).
GRANTABLE = {"notion": ["fetch", "search", "update_page"], "google": ["calendar_list", "gmail_search"], "brokerage": []}
ESCALATION = {"bubble_to_nag_s": 3600, "nag_to_call_s": 3600, "nag_repeat_s": 1800, "snooze_s": 1800, "ring_s": 45}
LIMITS = {"upload_bytes": 20 * 1024 * 1024, "message_files": 100, "message_bytes": 100 * 20 * 1024 * 1024}
LIVE_S = 86400
PRESENCE_S = 120
ACTIVE_S = 30  # how long a presence frame's `active` counts
# The push services a subscription's endpoint may be at (the server's list: webpush.py).
PUSH_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "push.apple.com", "notify.windows.com")
IDEMPOTENCY_S = 86400
DELETED_KEEP_S = 90 * 86400
EPHEMERAL_LIMIT = 1000
TURN_S = 0.3  # how long an unscripted turn runs
FRAME_BYTES = 640  # 20 ms of 16 kHz mono s16le
SAMPLE_RATE = 16000
LOOPBACK_DELAY_S = 0.2
ASK_SILENCE_S = 1.7
ASK_MAX_SPEECH_S = 90.0
ASK_TRANSCRIBE_S = 0.15
ASK_PARTIAL_AFTER = 10
ASK_VOICE_RMS = 300
SEED = [  # (title, parent title, own settings); the root holds them and takes no conversations
    ("Main", None, {}), ("Research", None, {}), ("Shopping", None, {}), ("Investing", None, {"model": "sonnet"}),
    ("Roth IRA", "Investing", {}), ("Taxes", "Investing", {"color": "pink", "emoji": "🧾"}),
]
# The seeded embeds (2.40): name -> the title of its topic. The fake asks no embedding app for context or replies.
SEED_EMBEDS = {"sample": "Main"}


# A schedule's `summary`: a copy of bot/src/claude_assistant/schedule_words.py (keep the two the same).
DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _days(dow: str) -> str | None:
    if dow == "*":
        return "Daily"
    if dow in ("1-5", "mon-fri", "MON-FRI"):
        return "Weekdays"
    parts = dow.split(",")
    if not all(p.isdigit() and 0 <= int(p) <= 7 for p in parts):
        return None
    days = sorted({int(p) % 7 for p in parts})
    if days == [0, 6]:
        return "Weekends"
    if len(days) == 1:
        return DAYS[days[0]] + "s"
    return ", ".join(DAYS[d][:3] for d in days)


def schedule_summary(kind: str, cron: str | None, fire_at: float | None) -> str:
    if kind == "once":
        if fire_at is None:
            return "Once"
        t = time.localtime(fire_at)
        return f"Once, {time.strftime('%a %d %b', t)} {t.tm_hour}:{t.tm_min:02d}"
    fields = (cron or "").split()
    if len(fields) != 5:
        return f"Cron {cron}"
    minute, hour, dom, month, dow = fields
    if minute.isdigit() and hour.isdigit() and month == "*":
        at = f"{int(hour)}:{int(minute):02d}"
        if dom == "*":
            days = _days(dow)
            if days is not None:
                return f"{days} {at}"
        elif dom.isdigit() and dow == "*":
            return f"Monthly on the {_ordinal(int(dom))}, {at}"
    if (hour, dom, month, dow) == ("*", "*", "*", "*"):
        if minute.isdigit():
            return f"Hourly at :{int(minute):02d}"
        if minute.startswith("*/") and minute[2:].isdigit():
            return f"Every {int(minute[2:])} minutes"
    if minute.isdigit() and hour.startswith("*/") and hour[2:].isdigit() and (dom, month, dow) == ("*", "*", "*"):
        return f"Every {int(hour[2:])} hours"
    return f"Cron {cron}"


class Refusal(Exception):
    """An error answer: status, code, message, details."""

    def __init__(self, status: int, code: str, message: str = "", details: dict | None = None) -> None:
        super().__init__(message or code)
        self.status, self.code, self.message, self.details = status, code, message or code, details


def error_response(status: int, code: str, message: str = "", details: dict | None = None) -> web.Response:
    body: dict[str, Any] = {"error": code, "message": message or code}
    if details is not None:
        body["details"] = details
    return web.json_response(body, status=status)


def tone_frames(count: int, freq: float = 440.0, amplitude: int = 8000) -> list[bytes]:
    frames, n, per = [], 0, FRAME_BYTES // 2
    for _ in range(count):
        samples = [int(amplitude * math.sin(2 * math.pi * freq * (n + i) / SAMPLE_RATE)) for i in range(per)]
        n += per
        frames.append(struct.pack(f"<{per}h", *samples))
    return frames


def voiced(frame: bytes) -> bool:
    n = len(frame) // 2
    if n == 0:
        return False
    samples = struct.unpack(f"<{n}h", frame[: n * 2])
    return math.sqrt(sum(x * x for x in samples) / n) >= ASK_VOICE_RMS


def new_id(prefix: str, n: int = 6) -> str:
    return f"{prefix}_{secrets.token_hex(n)}"


class Socket:
    """One /events socket: its own cursor over the feed, and its ephemeral frames."""

    def __init__(self, ws: web.WebSocketResponse, cursor: int) -> None:
        self.ws, self.cursor = ws, cursor
        self.ephemeral: collections.deque[dict] = collections.deque()
        self.wake = asyncio.Event()
        self.overflow = False

    def push(self, frame: dict) -> None:
        if len(self.ephemeral) >= EPHEMERAL_LIMIT:
            self.overflow = True
        else:
            self.ephemeral.append(frame)
        self.wake.set()


class Turn:
    def __init__(self, tid: str, conv_id: str, inputs: list[str], listener: Any = None) -> None:
        self.id, self.conv_id, self.inputs, self.listener = tid, conv_id, inputs, listener
        self.state = "queued"
        # Steered messages not taken in yet (2.37 ``waiting``): until the next step, or the reply is written.
        self.steered: list[dict] = []
        self.items: list[dict] = []
        self.running: list[str] = []  # the calls without a result yet, the one under way first (2.48)
        self.task: asyncio.Task | None = None


class State:
    def __init__(self, process_slots: int = 8, min_clients: dict[str, int] | None = None, seq: int = 0) -> None:
        self.min_clients = dict(min_clients or {})
        # Where the change numbers go on from: a reset keeps counting up, as a real server's never go
        # back. Numbered from 0 again, a client still holding the last state's rows (a change it
        # received just after the reset, from before it) kept them, since their seq was higher, and
        # ignored this state's changes to the same records (Android e2e, 2026-11-27).
        self.seq = seq
        self.offset = 0.0  # the test clock: added to the real time
        self.process_slots = process_slots
        self.topics: dict[str, dict] = {}
        self.conversations: dict[str, dict] = {}
        self.older_seen: dict[str, tuple[int, int]] = {}  # each topic's (``older``, ``trashed``) as last announced
        self.messages: dict[str, dict] = {}
        # Secret requests (2.18): id -> {"message_id", "value"}; the value is the fake's only, for tests.
        self.secrets: dict[str, dict] = {}
        # Subagents (2.35): id -> {parent, message_id, transcript (Message dicts, hidden from every list)}.
        self.subagents: dict[str, dict] = {}
        # What a task shows (2.51), by conversation and task.
        self.background_views: dict[tuple[str, str], dict] = {}
        self.order = 40000  # message order numbers
        self.reminders: dict[str, dict] = {}
        self.schedules: dict[str, dict] = {}
        self.deleted: list[dict] = []
        self.floor = 0
        # After a reset the state before it is gone: a cursor from then (1 to this seq) cannot be served;
        # 0, from the start, still can.
        self.reset_at = seq
        self.pins: dict[str, Any] = {"items": [], "seq": seq}
        self.settings: dict[str, Any] = {"quiet_hours": None, "escalation": dict(ESCALATION),
                                         "default_ceiling": "nag", "pinned_models": list(DEFAULT_PINNED_MODELS),
                                         "model_efforts": {}, "tab_order": [], "seq": seq}
        self.devices: dict[str, dict] = {}
        self.presence: dict[tuple, dict] = {}  # (socket, device id) -> its last presence frame
        # The newest message held in each conversation while Alan is active on it.
        self.held: dict[str, dict] = {}
        self.uploads: dict[str, dict] = {}
        self.calls: dict[str, dict] = {}
        self.idempotency: dict[str, dict] = {}
        self.topic_log: list[dict] = []
        self.instructions: dict[str, str] = {}
        self.capabilities: list[str] = list(CAPABILITIES)  # POST /_test/capabilities switches them
        self.scripts: dict[str | None, list[dict]] = {}
        self.routes: list[dict] = []  # the next routing decisions (POST /_test/route)
        self.turns: dict[str, Turn] = {}  # conversation id -> its active turn
        self.waiting: list[Turn] = []  # queued for a slot, in order
        self.turn_counter = 8800
        self.sockets: set[Socket] = set()
        self.ask_open: set[str] = set()
        self.pushes: list[dict] = []
        # The Android releases (2.9; one per app_id since 2.30): app_id -> its AndroidRelease and its bytes.
        self.android: dict[str, tuple[dict, bytes]] = {}
        # The order of the newest message pushed for each conversation, until it is read through it.
        self.pushed: dict[str, int] = {}
        self.log: list[dict] = []
        self.tasks: set[asyncio.Task] = set()
        # The subscription usage (2.10), a UsageFrame or None; POST /_test/usage sets it.
        self.usage: dict | None = None
        # Named dictations (`/dictate?dictation=`, 2.11) and the dictation sockets open now.
        self.dictations: dict[str, dict] = {}
        self.dictate_sockets: set[web.WebSocketResponse] = set()
        self.voice = {"connect_delay_s": 0.0, "fail_calls": False, "recognition": "ok",
                      "max_speech_s": ASK_MAX_SPEECH_S, "transcript": "hello there",
                      "lost_grace_s": LOST_GRACE_S}
        self.transcribe_s = ASK_TRANSCRIBE_S  # how long a dictation's words take after `end` (fake only, `/_test/voice`)
        self.seed()

    # ------------------------------------------------------------ infrastructure

    def now(self) -> float:
        return time.time() + self.offset

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def stamp(self, rec: dict) -> None:
        self.seq += 1
        rec["seq"] = self.seq
        for s in self.sockets:
            s.wake.set()

    def ephemeral(self, frame: dict) -> None:
        for s in self.sockets:
            s.push(frame)

    # ------------------------------------------------------------ topics

    def seed(self) -> None:
        t = self.now()
        self.usage = {"type": "usage", "five_hour": {"utilization": 0.16, "resets_at": t + 2 * 3600},
                      "seven_day": {"utilization": 0.58, "resets_at": t + 3 * 86400}, "observed_at": t}
        # Holds the tree; never a row, no conversations, and no title of its own: clients go by `root`.
        self.root = self._topic("", None, {}, t, tid="t_root")
        self.root["locked"] = True
        by_title = {}
        for title, parent, own in SEED:
            p = by_title[parent]["id"] if parent else self.root["id"]
            by_title[title] = self._topic(title, p, dict(own), t, tid="t_" + title.lower().replace(" ", "_"))
        for rec in self.topics.values():
            self.stamp(rec)
        self.embeds = {name: by_title[title]["id"] for name, title in SEED_EMBEDS.items()}
        self.stamp(self.pins)
        self.stamp(self.settings)

    def _topic(self, title: str, parent_id: str | None, settings: dict, at: float, tid: str | None = None) -> dict:
        siblings = self.children(parent_id) if parent_id else []
        rec = {"id": tid or new_id("t"), "parent_id": parent_id, "title": title, "position": len(siblings),
               "state": "open", "locked": False, "settings": settings, "created_at": at, "updated_at": at,
               "closed_at": None, "closed_by": None, "seq": 0}
        self.topics[rec["id"]] = rec
        self.assign_color(rec)
        return rec

    def assign_color(self, rec: dict) -> None:
        """A top-level topic without its own colour gets the next unused palette name, stored."""
        if rec["parent_id"] != self.root_id() or "color" in rec["settings"]:
            return
        used = [t["settings"].get("color") for t in self.children(self.root_id()) if t is not rec]
        free = [c for c in PALETTE if c not in used]
        rec["settings"]["color"] = free[0] if free else PALETTE[len(used) % len(PALETTE)]

    def root_id(self) -> str:
        return self.root["id"] if hasattr(self, "root") else ""

    def children(self, tid: str | None) -> list[dict]:
        return sorted((t for t in self.topics.values() if t["parent_id"] == tid), key=lambda t: t["position"])

    def chain(self, tid: str) -> list[dict]:
        """The topic and its ancestors, root last."""
        out = []
        while tid:
            t = self.topics[tid]
            out.append(t)
            tid = t["parent_id"]
        return out

    def subtree(self, tid: str) -> list[dict]:
        out, todo = [], [tid]
        while todo:
            t = self.topics[todo.pop(0)]
            out.append(t)
            todo += [c["id"] for c in self.children(t["id"])]
        return out

    def topic(self, tid: Any) -> dict:
        if not isinstance(tid, str) or tid not in self.topics:
            raise Refusal(404, "unknown_topic", f"no topic {tid}")
        return self.topics[tid]

    def resolve(self, tid: str) -> dict[str, dict]:
        chain = self.chain(tid)
        keys = list(SETTING_KEYS) + sorted({k for t in chain for k in t["settings"]} - set(SETTING_KEYS))
        out = {}
        for key in keys:
            if key in MERGED:
                value, source = dict(DEFAULTS.get(key, {})), None
                for t in reversed(chain):
                    own = t["settings"].get(key)
                    if isinstance(own, dict) and own:
                        value.update(own)
                        source = t["id"]
                out[key] = {"value": value, "from": source}
                continue
            if key in ("emoji", "icon"):  # the topic's own, never inherited
                own = chain[0]["settings"].get(key)
                out[key] = {"value": own, "from": chain[0]["id"] if own is not None else None}
                continue
            found = next((t for t in chain if key in t["settings"]), None)
            if found:
                out[key] = {"value": found["settings"][key], "from": found["id"]}
            else:
                default = self.settings["default_ceiling"] if key == "ceiling" else DEFAULTS.get(key)
                out[key] = {"value": default, "from": None}
        return out

    def pinned(self, kind: str, rid: str) -> bool:
        return {"kind": kind, "id": rid} in self.pins["items"]

    def machine_of(self, tid: str) -> str | None:
        """The machine (2.15) of the topic's top-level topic; None for the agents' topics and the root."""
        chain = self.chain(tid)
        return chain[-2].get("machine") if len(chain) > 1 else None

    def topic_json(self, t: dict) -> dict:
        resolved = self.resolve(t["id"])
        machine = self.machine_of(t["id"])
        avatar = next((x for x in self.chain(t["id"]) if x["settings"].get("avatar")), None)
        return {"id": t["id"], "parent_id": t["parent_id"], "root": t["parent_id"] is None, "title": t["title"],
                "position": t["position"],
                "state": t["state"], "locked": t["locked"], "pinned": self.pinned("topic", t["id"]),
                "avatar_url": f"{API}/topics/{t['id']}/avatar" if avatar else None,
                "settings": dict(t["settings"]), "icon_path": ICONS.get(t["settings"].get("icon")), "resolved": resolved,
                "grantable": [] if t["parent_id"] is None else list(GRANTABLE),
                "tools": {} if t["parent_id"] is None else {k: list(v) for k, v in GRANTABLE.items()},
                "created_at": t["created_at"], "updated_at": t["updated_at"], "closed_at": t["closed_at"],
                "older": self.counts().get(t["id"], (0, 0))[0], "trashed": self.counts().get(t["id"], (0, 0))[1],
                **({"machine": machine} if machine else {}),
                # 2.42: a private machine's topics say so.
                **({"private": True} if machine and self.chain(t["id"])[-2].get("private") else {}),
                "seq": t["seq"]}

    def path(self, tid: str) -> list[dict]:
        chain = [t for t in reversed(self.chain(tid)) if t["parent_id"] is not None] or [self.topics[tid]]
        if len(chain) > 1 and chain[0].get("machine"):
            chain = chain[1:]  # below a machine's top-level topic: its tab names the machine
        return [{"id": t["id"], "title": t["title"],
                 "color": self.resolve(t["id"])["color"]["value"] if t["parent_id"] else None,
                 "emoji": t["settings"].get("emoji"), "icon_path": ICONS.get(t["settings"].get("icon"))} for t in chain]

    def touch_topics(self, topics: list[dict], conversations: bool = True) -> None:
        """Restamps topics (resolved settings, titles and colours shown below them changed) and,
        with *conversations*, every conversation in them (their topic paths and liveness)."""
        for t in topics:
            self.stamp(t)
        if conversations:
            ids = {t["id"] for t in topics}
            for c in self.conversations.values():
                if c["topic_id"] in ids:
                    self.stamp_conv(c)

    def log_topic(self, tid: str, actor: str, action: str, key: str | None = None, before: Any = None,
                  after: Any = None) -> None:
        self.topic_log.append({"topic_id": tid, "at": self.now(), "actor": actor, "action": action, "key": key,
                               "before": before, "after": after})

    # ------------------------------------------------------------ conversations and messages

    def conversation(self, cid: Any) -> dict:
        if not isinstance(cid, str) or cid not in self.conversations:
            raise Refusal(404, "unknown_conversation", f"no conversation {cid}")
        return self.conversations[cid]

    def new_conversation(self, topic_id: str, title: str, origin: str, provisional: bool = True) -> dict:
        t = self.now()
        rec = {"id": new_id("c"), "topic_id": topic_id, "title": title[:60] or "New conversation",
               "title_provisional": provisional, "origin": origin, "run": "idle", "turn_id": None,
               "closed": False, "closed_by": None, "trashed_at": None, "read_through": None, "model_override": None,
               "voice_model_override": None, "voice_effort_override": None, "effort_override": None, "created_at": t, "last_activity_at": t, "live": True, "seq": 0,
               "ephemeral": self.resolve(topic_id).get("ephemeral", {}).get("value") is True}
        self.conversations[rec["id"]] = rec
        self.stamp(rec)
        return rec

    def conv_messages(self, cid: str) -> list[dict]:
        return sorted((m for m in self.messages.values() if m["conversation_id"] == cid), key=lambda m: m["order"])

    def add_message(self, conv: dict, role: str, text: str, kind: str = "text", attachments: list | None = None,
                    reminder_id: str | None = None, client_id: str | None = None, source: str | None = None,
                    turn_id: str | None = None, activity: dict | None = None, stamp_conv: bool = True,
                    summary: str | None = None) -> dict:
        self.order += 1
        msg = {"id": f"m_{self.order}", "order": self.order, "conversation_id": conv["id"], "turn_id": turn_id,
               "role": role, "kind": kind, "text": text, "activity": activity, "attachments": attachments or [],
               "reminder_id": reminder_id, "client_id": client_id, "steered": False, "source": source,
               "at": self.now(), "seq": 0, "summary": summary, "secret": None, "subagent": None, "taken_at": None}
        self.messages[msg["id"]] = msg
        self.stamp(msg)
        conv["last_activity_at"] = msg["at"]
        if stamp_conv:
            self.stamp(conv)
        return msg

    def facts(self, c: dict) -> dict:
        msgs = self.conv_messages(c["id"])
        mark = self.messages[c["read_through"]]["order"] if c["read_through"] in self.messages else 0
        unread = sum(1 for m in msgs if m["role"] == "agent" and m["order"] > mark)
        user_wrote = any(m["role"] == "user" for m in msgs)
        last_outcome = next((m for m in reversed(msgs) if m["role"] == "agent" or m["kind"] == "failure"), None)
        failed = bool(last_outcome and last_outcome["kind"] == "failure" and last_outcome["order"] > mark)
        rems = [r for r in self.reminders.values() if r["conversation_id"] == c["id"]]
        open_rem = any(r["state"] == "open" for r in rems)
        times = [(r["snoozed_until"], "snooze") for r in rems if r["state"] == "snoozed" and r["snoozed_until"]]
        times += [(s["next_fire_at"], "schedule") for s in self.schedules.values()
                  if s["conversation_id"] == c["id"] and s["state"] == "active" and s["next_fire_at"]]
        pending = min(times) if times else None
        return {"msgs": msgs, "unread": unread, "user_wrote": user_wrote, "failed": failed, "open_reminder": open_rem,
                "pending": {"kind": pending[1], "at": pending[0]} if pending else None}

    def quiet(self, c: dict) -> bool:
        return c["origin"] == "subagent" or (
            self.resolve(c["topic_id"]).get("quiet", {}).get("value") is True and not c.get("kept"))

    def derive(self, c: dict) -> dict:
        f = self.facts(c)
        reasons = []
        if f["open_reminder"]:
            reasons.append("reminder")
        # A quiet one's (2.43: its topic's `quiet` setting, read live; a subagent's) unread replies count for
        # nothing: no badge, no push.
        counted = f["unread"] and not self.quiet(c)
        if counted and (c["origin"] in ("chat", "quick", "voice") or f["user_wrote"]):
            reasons.append("reply")
        if f["failed"]:
            reasons.append("failed")
        attention = "needs_you" if reasons else "unread" if counted else "none"
        pinned = self.pinned("conversation", c["id"])
        topic_open = self.topics[c["topic_id"]]["state"] == "open"
        # Background tasks (2.12) count as running.
        running = c["run"] != "idle" or bool(c.get("background_tasks"))
        live = (not c["closed"] and c["trashed_at"] is None and topic_open and (
            pinned or running or attention != "none" or f["pending"] is not None
            or self.now() - c["last_activity_at"] < LIVE_S))
        bucket = None
        if live:
            # A reply while it still works keeps it Running; a reminder or a failure needs Alan even then.
            needs_you = attention == "needs_you" and (not running or reasons != ["reply"])
            bucket = ("needs_you" if needs_you else "running" if running
                      else "waiting" if f["pending"] else "idle")
        return {"attention": attention, "reasons": reasons, "pending": f["pending"], "unread": f["unread"],
                "live": live, "bucket": bucket, "pinned": pinned, "last": f["msgs"][-1] if f["msgs"] else None}

    def conversation_json(self, c: dict) -> dict:
        d = self.derive(c)
        return {"id": c["id"], "topic_id": c["topic_id"], "topic_path": self.path(c["topic_id"]),
                "title": c["title"], "title_provisional": c["title_provisional"], "origin": c["origin"],
                "run": c["run"], "turn_id": c["turn_id"],
                "run_started_at": c.get("run_started_at") if c["run"] != "idle" else None,
                "waiting": c.get("waiting", 0) if c["run"] == "running" else 0,
                "background_tasks": list(c.get("background_tasks") or []),
                "pinned_links": [dict(link) for link in c.get("pinned_links") or []],
                "continuation": dict(c["continuation"]) if c.get("continuation") else None,
                "attention": d["attention"],
                "attention_reasons": d["reasons"], "pending": d["pending"], "bucket": d["bucket"],
                "live": d["live"], "closed": c["closed"],
                "trashed_at": c["trashed_at"], "pinned": d["pinned"], "unread": d["unread"],
                "read_through": c["read_through"], "last_message": dict_message(d["last"]) if d["last"] else None,
                "last_activity_at": c["last_activity_at"], "model_override": c["model_override"],
                "voice_model_override": c["voice_model_override"], "voice_effort_override": c.get("voice_effort_override"),
                "effort_override": c.get("effort_override"),
                "ephemeral": bool(c.get("ephemeral")), "quiet": self.quiet(c),
                "context_pct": c.get("context_pct"),
                "model": c.get("model"), "links": dict(c.get("links") or {}),
                "created_at": c["created_at"], "seq": c["seq"]}

    def settle(self) -> None:
        """The server's 10-minute sweep, run before every request: a conversation whose liveness
        changed with the clock is announced, and old deletion records and keys are dropped."""
        for c in self.conversations.values():
            live = self.derive(c)["live"]
            if live != c["live"]:
                c["live"] = live
                self.stamp(c)
        self.settle_older()
        cutoff = self.now() - DELETED_KEEP_S
        old = [d for d in self.deleted if d["at"] < cutoff]
        if old:
            self.floor = max(self.floor, max(d["seq"] for d in old))
            self.deleted = [d for d in self.deleted if d["at"] >= cutoff]
        for key in [k for k, v in self.idempotency.items() if v["at"] < self.now() - IDEMPOTENCY_S]:
            del self.idempotency[key]

    def stamp_conv(self, c: dict) -> None:
        c["live"] = self.derive(c)["live"]
        self.stamp(c)
        self.settle_older()

    def counts(self) -> dict[str, tuple[int, int]]:
        """Each topic's (older, trashed): conversations outside the live list as last announced (closed ones
        included) but not in the trash, and those in the trash."""
        counts: dict[str, tuple[int, int]] = {}
        for c in self.conversations.values():
            older, trashed = counts.get(c["topic_id"], (0, 0))
            if c["trashed_at"] is not None:
                trashed += 1
            elif not c["live"] or c["closed"] or self.topics[c["topic_id"]]["state"] != "open":
                older += 1
            counts[c["topic_id"]] = (older, trashed)
        return counts

    def settle_older(self) -> None:
        """A topic whose ``older`` or ``trashed`` count changed is restamped (its conversations are not)."""
        counts = self.counts()
        for tid, t in self.topics.items():
            if counts.get(tid, (0, 0)) != self.older_seen.get(tid, (0, 0)):
                self.older_seen[tid] = counts.get(tid, (0, 0))
                self.stamp(t)

    def take_message(self, conv: dict) -> None:
        """A message or a call into *conv*: from the trash it is restored; one closed with its topic is refused."""
        if conv["closed"] or self.topics[conv["topic_id"]]["state"] == "closed":
            raise Refusal(409, "topic_closed", "the topic is closed; reopen it first")
        if conv["trashed_at"] is not None:
            conv["trashed_at"] = None
            self.stamp_conv(conv)

    # ------------------------------------------------------------ reminders and schedules

    def reminder_json(self, r: dict) -> dict:
        return {k: r[k] for k in ("id", "topic_id", "conversation_id", "text", "reminder", "step", "top_step",
                                  "state", "snoozed_until", "next_escalation_at", "created_at", "updated_at",
                                  "outcomes", "seq")}

    def next_escalation_at(self, r: dict) -> float | None:
        if not r["reminder"] or r["state"] not in ("open", "snoozed"):
            return None
        if STEPS.index(r["step"]) >= STEPS.index(r["top_step"]):
            return None
        esc = self.settings["escalation"]
        base = r["snoozed_until"] or r["updated_at"]
        return base + (esc["nag_to_call_s"] if r["step"] == "nag" else esc["bubble_to_nag_s"])

    def touch_reminder(self, r: dict, event: str | None) -> None:
        r["updated_at"] = self.now()
        if event:
            r["outcomes"].append({"at": r["updated_at"], "event": event, "step": r["step"]})
        r["next_escalation_at"] = self.next_escalation_at(r)
        self.stamp(r)
        if r["conversation_id"] in self.conversations:
            self.stamp_conv(self.conversations[r["conversation_id"]])

    def schedule_json(self, s: dict) -> dict:
        out = {k: s[k] for k in ("id", "topic_id", "conversation_id", "kind", "cron", "fire_at", "next_fire_at")}
        out["summary"] = schedule_summary(s["kind"], s["cron"], s["fire_at"])
        return out | {k: s[k] for k in ("prompt", "skip_chance", "state", "paused_by", "last_firing", "seq")}

    def touch_schedule(self, s: dict) -> None:
        self.stamp(s)
        if s["conversation_id"] in self.conversations:
            self.stamp_conv(self.conversations[s["conversation_id"]])

    def next_fire(self, s: dict) -> float | None:
        if s["state"] != "active":
            return None
        return s["fire_at"] if s["kind"] == "once" else self.now() + 3600.0

    # ------------------------------------------------------------ the feed

    def item(self, kind: str, rec: dict) -> dict:
        body = {"topic": self.topic_json, "conversation": self.conversation_json, "message": dict_message,
                "reminder": self.reminder_json, "schedule": self.schedule_json,
                "pins": lambda p: {"items": [dict(i) for i in p["items"]], "seq": p["seq"]},
                "settings": lambda s: json.loads(json.dumps(s))}[kind](rec)
        return {"seq": rec["seq"], "type": kind, kind: body}

    def feed(self, after: int) -> list[dict]:
        rows: list[tuple[int, str, dict]] = []
        for kind, recs in (("topic", self.topics.values()), ("conversation", self.conversations.values()),
                           ("message", self.messages.values()), ("reminder", self.reminders.values()),
                           ("schedule", self.schedules.values()), ("pins", [self.pins]),
                           ("settings", [self.settings])):
            rows += [(r["seq"], kind, r) for r in recs if r["seq"] > after]
        rows.sort(key=lambda r: r[0])
        items = [self.item(kind, rec) for _, kind, rec in rows]
        items += [{"seq": d["seq"], "type": "deleted", "kind": d["kind"], "id": d["id"]}
                  for d in self.deleted if d["seq"] > after]
        return sorted(items, key=lambda i: i["seq"])

    def needs_resync(self, after: int) -> bool:
        return after > self.seq or after < self.floor or 0 < after <= self.reset_at

    def delete(self, kind: str, rid: str) -> None:
        self.seq += 1
        self.deleted.append({"seq": self.seq, "kind": kind, "id": rid, "at": self.now()})
        for s in self.sockets:
            s.wake.set()

    def server_json(self) -> dict:
        return {"protocol": dict(PROTOCOL), "instance": "fake", "capabilities": list(self.capabilities),
                "push": self.push_health(), "limits": dict(LIMITS)}

    def push_health(self) -> dict:
        kinds = {d["kind"] for d in self.devices.values()}
        return {"fcm": "ok" if "fcm" in kinds else "none", "webpush": "ok" if "webpush" in kinds else "none"}

    # ------------------------------------------------------------ turns

    def route(self, text: str) -> tuple[dict, dict | None, str]:
        """Where a message without a topic goes: (topic, a live conversation to continue or None, why).

        The next scripted decision, else the first top-level topic and a new
        conversation. A topic that is not an open topic below the root, nothing
        fitting (topic null) or a failure go to a new conversation in the
        default topic (the first top-level one); a conversation that is not
        live in the chosen topic becomes a new one there.
        """
        default = self.children(self.root_id())[0]
        decision = self.routes.pop(0) if self.routes else {"topic_id": default["id"], "conversation_id": None,
                                                            "reason": "the first topic, a new conversation"}
        if decision.get("fail"):
            return default, None, "routing failed: the default topic"
        topic = self.topics.get(decision.get("topic_id") or "")
        if topic is None or topic["parent_id"] is None or topic["state"] != "open":
            return default, None, "nothing fitted: the default topic"
        conv = self.conversations.get(decision.get("conversation_id") or "")
        if conv is not None and (conv["topic_id"] != topic["id"] or conv["closed"] or not self.derive(conv)["live"]):
            conv = None
        return topic, conv, decision.get("reason") or "routed"

    def running_count(self) -> int:
        return sum(1 for t in self.turns.values() if t.state == "running")

    def submit(self, conv: dict, msg: dict, listener: Any = None) -> tuple[str, Turn]:
        """Gives a user message to the agent. Returns (disposition, turn)."""
        active = self.turns.get(conv["id"])
        if active is not None:
            active.inputs.append(msg["text"])
            msg["turn_id"] = active.id
            if active.state == "running":
                msg["steered"] = True
                active.steered.append(msg)
                conv["waiting"] = len(active.steered)
                self.stamp_conv(conv)
                return "steered", active
            return "queued", active
        self.turn_counter += 1
        turn = Turn(f"u_{self.turn_counter}", conv["id"], [msg["text"]], listener)
        msg["turn_id"] = turn.id
        self.turns[conv["id"]] = turn
        conv["turn_id"] = turn.id
        if self.running_count() < self.process_slots:
            self.start(turn)
            return "started", turn
        conv["run"], conv["run_started_at"] = "queued", self.now()
        self.waiting.append(turn)
        return "queued", turn

    def start(self, turn: Turn) -> None:
        conv = self.conversations[turn.conv_id]
        turn.state = "running"
        conv["run"], conv["last_activity_at"], conv["run_started_at"] = "running", self.now(), self.now()
        turn.task = self.spawn(self.run_turn(turn))

    def script_for(self, cid: str) -> dict:
        for key in (cid, None):
            if self.scripts.get(key):
                return self.scripts[key].pop(0)
        return {"outcome": "reply"}

    def take_in(self, turn: Turn) -> None:
        """The agent reads the messages steered into its turn: each says when (2.52 ``taken_at``)."""
        if not turn.steered:
            return
        conv = self.conversations[turn.conv_id]
        for msg in turn.steered:
            msg["taken_at"] = self.now()
            self.stamp(msg)
        turn.steered = []
        conv["waiting"] = 0
        self.stamp_conv(conv)

    async def run_turn(self, turn: Turn) -> None:
        conv = self.conversations[turn.conv_id]
        self.stamp_conv(conv)
        script = self.script_for(conv["id"])
        listener = turn.listener
        run_s = float(script.get("run_s", TURN_S))
        try:
            # As a live turn: activity through the first half, then the reply's deltas spread over the last
            # third, then the stored message (which replaces them).
            acts = script.get("activity") or [{"tool": "Read", "detail": "notes/index.md"}]
            for i, a in enumerate(acts):
                self.take_in(turn)
                tool = a.get("tool", "Read")
                if "say" in a:  # narration: what the agent wrote before its next tool call
                    item = {"id": f"a_{i + 1}", "kind": "narration", "tool": None, "server": None, "label": None,
                            "detail": None, "changing": False, "subagent": False, "text": a["say"], "at": self.now()}
                else:
                    item = {"id": f"a_{i + 1}", "kind": "tool", "tool": tool, "server": None, "label": tool,
                            "detail": a.get("detail"), "changing": tool in ("Edit", "Write", "Bash"),
                            "subagent": False, "text": None, "at": self.now()}
                    if a.get("remote"):  # a remote-workspace call (2.28)
                        item["remote"] = a["remote"]
                turn.items.append(item)
                if not a.get("queued"):  # a queued call was made with the one before it, and waits for it
                    turn.running = []
                if item["kind"] == "tool":
                    turn.running.append(item["id"])
                self.ephemeral({"type": "activity", "conversation_id": conv["id"], "turn_id": turn.id,
                                "items": [item], "reset": False, "running": list(turn.running)})
                await asyncio.sleep(run_s * 0.5 / len(acts))
            await asyncio.sleep(run_s * 0.2)
            if turn.running:
                turn.running = []
                self.ephemeral({"type": "activity", "conversation_id": conv["id"], "turn_id": turn.id,
                                "items": [], "reset": False, "running": []})
            outcome = script.get("outcome", "reply")
            reply = script.get("text") or "echo: " + "\n".join(turn.inputs)
            self.take_in(turn)
            if outcome == "reply":
                size = max(1, len(reply) // 4)
                chunks = [reply[k:k + size] for k in range(0, len(reply), size)]
                for delta in chunks:
                    self.ephemeral({"type": "reply_delta", "conversation_id": conv["id"], "turn_id": turn.id,
                                    "text": delta})
                    if listener:
                        await listener.delta(delta)
                    await asyncio.sleep(run_s * 0.3 / len(chunks))
            if listener and outcome == "reply":
                await listener.speak()
            if turn.items:
                self.add_message(conv, "notice", f"Used {len(turn.items)} tool{'s' if len(turn.items) > 1 else ''}",
                                 kind="activity", turn_id=turn.id,
                                 activity={"items": turn.items, "summary": f"{len(turn.items)} steps"})
            stored = None
            if outcome == "reply":
                summary, reply = split_summary(reply)
                stored = self.add_message(conv, "agent", reply, turn_id=turn.id, summary=summary)
            elif outcome == "fail":
                stored = self.add_message(conv, "notice", "Agent stalled: " + (script.get("text") or "the script said fail"),
                                          kind="failure", turn_id=turn.id)
            self.finish(turn)
            if stored:
                self.message_shown(stored)
            if listener:
                await listener.done({"reply": "replied", "fail": "failed"}.get(outcome, "silent"), stored)
        except asyncio.CancelledError:
            if listener:
                await listener.done("silent", None)
            raise

    def finish(self, turn: Turn) -> None:
        conv = self.conversations.get(turn.conv_id)
        if self.turns.get(turn.conv_id) is turn:
            del self.turns[turn.conv_id]
        if turn in self.waiting:
            self.waiting.remove(turn)
        if conv is not None:
            conv["run"], conv["turn_id"], conv["last_activity_at"], conv["run_started_at"] = "idle", None, self.now(), None
            conv["waiting"] = 0
            self.stamp_conv(conv)
        while self.waiting and self.running_count() < self.process_slots:
            self.start(self.waiting.pop(0))

    def send_now(self, conv: dict) -> bool:
        """2.37: the running turn is interrupted and, as the Claude CLI does, goes on with just its steered messages."""
        turn = self.turns.get(conv["id"])
        if turn is None or turn.state != "running" or not turn.steered:
            return False
        if turn.task:
            turn.task.cancel()
        turn.inputs, turn.items = [m["text"] for m in turn.steered], []
        self.take_in(turn)
        turn.task = self.spawn(self.run_turn(turn))
        return True

    def interrupt(self, conv: dict) -> bool:
        turn = self.turns.get(conv["id"])
        if turn is None:
            return False
        if turn.task:
            turn.task.cancel()
        self.finish(turn)
        return True

    # ------------------------------------------------------------ notifications

    def showing(self, cid: str, active: bool = False) -> set[str]:
        t = self.now()
        return {p["device_id"] for p in self.presence.values()
                if p["conversation_id"] == cid and p["visible"] and t - p["at"] <= PRESENCE_S
                and (not active or (p["active"] and t - p["at"] <= ACTIVE_S))}

    def release_held(self) -> None:
        """Presence or the clock changed: a message held while Alan was active on its conversation goes
        through the rules again once he no longer is (read meanwhile, it pushes nothing)."""
        for cid in [c for c in self.held if not self.showing(c, active=True)]:
            msg = self.held.pop(cid)
            if msg["id"] in self.messages:
                self.message_shown(msg)

    def quiet_now(self) -> bool:
        q = self.settings["quiet_hours"]
        if not q:
            return False
        try:
            clock = datetime.datetime.fromtimestamp(self.now(), ZoneInfo(q["timezone"])).strftime("%H:%M")
        except Exception:
            return False
        return q["start"] <= clock < q["end"] if q["start"] <= q["end"] else clock >= q["start"] or clock < q["end"]

    def record_push(self, device: dict, payload: dict, ttl_s: int) -> None:
        self.pushes.append({"device_id": device["id"], "kind": device["kind"],
                            "payload": {k: str(v) for k, v in payload.items()}, "ttl_s": ttl_s, "at": self.now()})

    def path_strings(self, tid: str) -> dict:
        path = self.path(tid)
        return {"topic_path": " › ".join(p["title"] for p in path),
                "topic_colors": ",".join(p["color"] or "" for p in path)}

    def push_ids(self, conv: dict) -> dict:
        t = self.topics[conv["topic_id"]]
        avatar = self.topic_json(t)["avatar_url"] or ""
        return {"conversation_id": conv["id"], "topic_id": t["id"], "title": conv["title"],
                **self.path_strings(t["id"]), "topic_title": t["title"], "avatar_url": avatar,
                "topic_emoji": t["settings"].get("emoji") or "", "topic_icon": ICONS.get(t["settings"].get("icon"), "")}

    def message_shown(self, msg: dict) -> None:
        if msg["role"] == "user" or msg["kind"] in ("activity", "note", "call") or msg["reminder_id"]:
            return
        conv = self.conversations[msg["conversation_id"]]
        if msg["role"] == "agent" and conv.get("background_tasks"):
            return  # still working in the background: unread, not pushed, until the work is over
        level = self.derive(conv)["attention"]
        if level == "none" or conv["id"] in self.ask_open:
            return
        notify = self.resolve(conv["topic_id"])["notify"]["value"]
        if notify == "none" or (notify == "needs_you" and level == "unread"):
            return
        if self.showing(conv["id"], active=True):
            # Nobody is pushed while he is using a device that shows it: held until he no longer is.
            self.held[conv["id"]] = msg

            async def lapse() -> None:
                await asyncio.sleep(ACTIVE_S + 0.1)
                self.release_held()

            self.spawn(lapse())
            return
        showing, quiet = self.showing(conv["id"]), self.quiet_now()
        ids = self.push_ids(conv)
        for d in self.devices.values():
            if d["id"] in showing:
                continue
            silent = quiet
            if silent and "silent_push" not in d["capabilities"]:
                continue
            self.pushed[conv["id"]] = max(self.pushed.get(conv["id"], 0), msg["order"])
            body = msg["text"].encode()[:1000].decode(errors="ignore")
            self.record_push(d, {"type": "message", **{k: ids[k] for k in ("conversation_id", "topic_id")},
                                 "message_id": msg["id"], "seq": msg["seq"], "title": ids["title"],
                                 "topic_path": ids["topic_path"], "topic_colors": ids["topic_colors"],
                                 "topic_emoji": ids["topic_emoji"], "topic_icon": ids["topic_icon"],
                                 "topic_title": ids["topic_title"], "avatar_url": ids["avatar_url"], "body": body,
                                 "level": level, "silent": "1" if silent else "0",
                                 "unread": max(1, self.derive(conv)["unread"])}, 3600)

    def reminder_pushed(self, r: dict, carrier: str) -> None:
        conv = self.conversations[r["conversation_id"]]
        step = r["step"]
        caps = [self.resolve(conv["topic_id"])["ceiling"]["value"]]
        if self.quiet_now():
            caps.append(self.settings["quiet_hours"]["ceiling"])
        for cap in caps:
            if cap in STEPS and STEPS.index(step) > STEPS.index(cap):
                step = cap
        if step == "call":
            return
        ids = self.push_ids(conv)
        for d in self.devices.values():
            if step == "quiet" and "silent_push" not in d["capabilities"]:
                continue
            self.record_push(d, {"type": "reminder", "conversation_id": conv["id"], "topic_id": conv["topic_id"],
                                 "message_id": carrier, "title": ids["title"], "topic_path": ids["topic_path"],
                                 "topic_colors": ids["topic_colors"], "topic_title": ids["topic_title"],
                                 "topic_emoji": ids["topic_emoji"], "topic_icon": ids["topic_icon"],
                                 "avatar_url": ids["avatar_url"], "reminder_id": r["id"], "step": step,
                                 "body": r["text"], "one_off": "0" if r["reminder"] else "1"}, 3600)

    def was_read(self, conv: dict) -> None:
        """The read mark moved: what was pushed for the conversation is withdrawn, once it is read through all
        of it. Nothing pushed since the last time: nothing to withdraw."""
        pushed = self.pushed.get(conv["id"])
        mark = self.messages.get(conv["read_through"] or "")
        if pushed is None or mark is None or mark["order"] < pushed:
            return
        del self.pushed[conv["id"]]
        self.cancel(conversation_id=conv["id"], through=mark["id"])

    def cancel(self, **key: str) -> None:
        for d in self.devices.values():
            if "silent_push" in d["capabilities"] or ("call_id" in key and "calls" in d["capabilities"]):
                self.record_push(d, {"type": "cancel", **key}, 3600)

    # ------------------------------------------------------------ calls

    def call_json(self, c: dict) -> dict:
        return {k: c[k] for k in ("id", "conversation_id", "topic_id", "title", "direction", "state", "reason",
                                  "reminder_id", "ring_s", "started_at")}

    def active_call(self) -> dict | None:
        return next((c for c in self.calls.values() if c["state"] != "ended"), None)

    def begin_call(self, conv: dict, direction: str, reminder_id: str | None = None,
                   device_id: str | None = None) -> dict:
        topic = self.topics[conv["topic_id"]]
        call = {"id": new_id("call"), "conversation_id": conv["id"], "topic_id": topic["id"], "title": topic["title"],
                "direction": direction, "state": "ringing", "reason": None, "reminder_id": reminder_id,
                "ring_s": self.settings["escalation"]["ring_s"], "started_at": self.now(), "socket": False,
                "connected_at": None, "device_id": device_id, "ws": None}

        async def ring_timeout() -> None:
            await asyncio.sleep(call["ring_s"])
            self.end_call(call, "unanswered")

        self.calls[call["id"]] = call
        call["ring_task"] = self.spawn(ring_timeout())
        if reminder_id and (r := self.reminders.get(reminder_id)):
            r["step"] = "call"
            self.touch_reminder(r, "escalated")
        self.ephemeral({"type": "call", "call": self.call_json(call)})
        if direction == "incoming":
            ids = self.push_ids(conv)
            for d in self.devices.values():
                if "calls" in d["capabilities"]:
                    self.record_push(d, {"type": "call", "call_id": call["id"], "conversation_id": conv["id"],
                                         "topic_id": topic["id"], "topic_title": topic["title"],
                                         "topic_path": ids["topic_path"], "topic_colors": ids["topic_colors"],
                                         "topic_emoji": ids["topic_emoji"], "topic_icon": ids["topic_icon"],
                                         "avatar_url": ids["avatar_url"], "ring_s": call["ring_s"]}, call["ring_s"])
        return call

    def end_call(self, call: dict, reason: str) -> None:
        if call["state"] == "ended":
            return
        ringing = call["state"] == "ringing"
        call["state"], call["reason"] = "ended", reason
        for key in ("ring_task", "connect_task", "grace_task"):
            if call.get(key):
                call[key].cancel()
        self.ephemeral({"type": "call", "call": self.call_json(call)})
        if call["direction"] == "incoming" and ringing:
            self.cancel(call_id=call["id"])
        if call["connected_at"] is not None and call["conversation_id"] in self.conversations:
            minutes = max(1, round((self.now() - call["connected_at"]) / 60))
            self.add_message(self.conversations[call["conversation_id"]], "notice", f"Call, {minutes} min",
                             kind="call")
        ws = call.get("ws")
        if ws is not None and not ws.closed:
            call["close_task"] = self.spawn(close_audio(ws, reason))


async def close_audio(ws: web.WebSocketResponse, reason: str) -> None:
    try:
        await ws.send_json({"type": "ended", "reason": reason})
        await ws.close()
    except (ConnectionError, RuntimeError):
        pass


STATE = web.AppKey("state", State)
TOKEN = web.AppKey("token", str)
MIN_CLIENTS = web.AppKey("min_clients", dict)


def S(request: web.Request) -> State:
    return request.app[STATE]


async def body_of(request: web.Request) -> dict:
    if not request.body_exists:
        return {}
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise Refusal(400, "bad_request", "body is not JSON")
    if not isinstance(body, dict):
        raise Refusal(400, "bad_request", "body must be an object")
    return body


def want(body: dict, key: str, kind: type | tuple, optional: bool = False, nullable: bool = False) -> Any:
    if key not in body:
        if optional:
            return None
        raise Refusal(400, "bad_request", f"{key} is required")
    value = body[key]
    if value is None and nullable:
        return None
    if isinstance(value, bool) and kind is not bool and bool not in (kind if isinstance(kind, tuple) else (kind,)):
        raise Refusal(400, "bad_request", f"{key} has the wrong type")
    if not isinstance(value, kind):
        raise Refusal(400, "bad_request", f"{key} has the wrong type")
    return value


def int_query(request: web.Request, name: str, default: int, lo: int = 0, hi: int | None = None) -> int:
    raw = request.query.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise Refusal(400, "bad_request", f"{name} must be an integer")
    if value < lo:
        raise Refusal(400, "bad_request", f"{name} must be at least {lo}")
    return min(value, hi) if hi is not None else value


def flag(request: web.Request, name: str) -> bool:
    return request.query.get(name, "").lower() in ("1", "true", "yes")


def actor(request: web.Request) -> str:
    return "dev"


def source_of(request: web.Request) -> str:
    name = request.headers.get("X-Claub-Client", "").split("/")[0]
    return "web" if name == "web" else "app"


# ------------------------------------------------------------ middleware

@web.middleware
async def middleware(request: web.Request, handler):
    state = S(request)
    path = request.path
    if path != "/_test/log":
        state.log.append({"at": time.time(), "method": request.method, "path": path, "query": dict(request.query),
                          "headers": {k: v for k, v in request.headers.items()
                                      if k.lower() in ("authorization", "user-agent", "x-claub-client",
                                                       "idempotency-key", "cf-access-client-id")}})
    try:
        if path == API or path.startswith(API + "/"):
            bearer = request.headers.get("Authorization")
            if bearer is None and path == API + "/events" and "access_token" in request.query:
                bearer = f"Bearer {request.query['access_token']}"  # a browser's socket cannot set the header
            if bearer != f"Bearer {request.app[TOKEN]}":
                raise Refusal(401, "unauthorized", "missing or wrong token")
            client = request.headers.get("X-Claub-Client")
            if client and "/" in client:
                name, _, build = client.partition("/")
                floor = request.app[MIN_CLIENTS].get(name)
                if floor is not None and build.isdigit() and int(build) < floor:
                    raise Refusal(426, "client_too_old", f"{name} {build} is too old; update to {floor} or later",
                                  {"min": f"{name}/{floor}"})
            state.settle()
        return await handler(request)
    except Refusal as r:
        return error_response(r.status, r.code, r.message, r.details)
    except web.HTTPNotFound:
        return error_response(404, "not_found", f"no route {request.method} {path}")
    except web.HTTPMethodNotAllowed:
        return error_response(405, "not_found", f"{request.method} {path}")


def ok(body: Any, status: int = 200) -> web.Response:
    return web.json_response(body, status=status)


def idempotent(handler: Callable):
    """Applies `Idempotency-Key`: the first response is kept 24 h and returned again for the same
    key and path; the same key on another path is a 409."""

    async def wrapped(request: web.Request) -> web.Response:
        key = request.headers.get("Idempotency-Key")
        state = S(request)
        if key:
            kept = state.idempotency.get(key)
            if kept is not None:
                if kept["path"] != request.path:
                    raise Refusal(409, "idempotency_key_reused", "that Idempotency-Key was used on another path")
                return web.json_response(kept["body"], status=kept["status"])
        response = await handler(request)
        if key and 200 <= response.status < 300:
            state.idempotency[key] = {"path": request.path, "status": response.status,
                                      "body": json.loads(response.body), "at": state.now()}
        return response

    return wrapped


# ------------------------------------------------------------ bootstrap and the feed

async def get_sync(request: web.Request) -> web.Response:
    s = S(request)
    convs = [s.conversation_json(c) for c in s.conversations.values()]
    call = s.active_call()
    sync = {"seq": s.seq, "now": s.now(), "topics": [s.topic_json(t) for t in s.topics.values()],
               "conversations": [c for c in convs if c["live"] or c["pinned"]],
               "reminders": [s.reminder_json(r) for r in s.reminders.values() if r["state"] in ("open", "snoozed")],
               "schedules": [s.schedule_json(x) for x in s.schedules.values() if x["state"] in ("active", "paused")],
               "pins": s.item("pins", s.pins)["pins"], "settings": s.item("settings", s.settings)["settings"],
               "call": s.call_json(call) if call else None, "server": s.server_json()}
    if request.query.get("brief") == "1":  # 2.50
        sync["topics"] = [{**{k: v for k, v in t.items() if k != "tools"}, "grantable": [],
                           "resolved": {k: v for k, v in t["resolved"].items() if k == "color"}} for t in sync["topics"]]
        sync["conversations"] = [{**c, "last_message": None} for c in sync["conversations"]]
        sync["reminders"] = sync["schedules"] = []
    return ok(sync)


async def get_changes(request: web.Request) -> web.Response:
    s = S(request)
    after = int_query(request, "after", 0)
    limit = int_query(request, "limit", 500, 1, 2000)
    if s.needs_resync(after):
        raise Refusal(410, "resync_required", "this cursor cannot be served; bootstrap with GET /sync")
    items = s.feed(after)
    more = len(items) > limit
    items = items[:limit]
    return ok({"items": items, "seq": items[-1]["seq"] if more else s.seq, "more": more})


async def events_ws(request: web.Request) -> web.StreamResponse:
    s = S(request)
    raw = request.query.get("after")
    try:
        after = int(raw) if raw is not None else None
    except ValueError:
        raise Refusal(400, "bad_request", "after must be an integer")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    resync = after is not None and s.needs_resync(after)
    await ws.send_json({"type": "hello", "seq": s.seq, "now": s.now(), "protocol": dict(PROTOCOL), "resync": resync,
                        "push": s.push_health()})
    if resync:
        await ws.close()
        return ws
    sock = Socket(ws, after if after is not None else s.seq)
    s.sockets.add(sock)
    replay = s.feed(sock.cursor) if after is not None else []
    sock.cursor = s.seq
    present: set[tuple] = set()
    try:
        for item in replay:
            await ws.send_json(item)
        await ws.send_json({"type": "caught_up", "seq": sock.cursor})
        if s.usage is not None:
            await ws.send_json(s.usage)
        for turn in list(s.turns.values()):
            if turn.state == "running":
                await ws.send_json({"type": "activity", "conversation_id": turn.conv_id, "turn_id": turn.id,
                                    "items": turn.items[-50:], "reset": True, "running": list(turn.running)})
        writer = s.spawn(events_writer(s, sock))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                frame = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict) and frame.get("type") == "presence" and isinstance(frame.get("device_id"), str):
                key = (id(sock), frame["device_id"])  # per socket: two tabs of one browser keep their own
                present.add(key)
                s.presence[key] = {"device_id": frame["device_id"], "conversation_id": frame.get("conversation_id"),
                                   "visible": frame.get("visible") is True,
                                   "active": frame.get("active") is True, "at": s.now()}
                s.release_held()
                if frame["device_id"] in s.devices:
                    s.devices[frame["device_id"]]["last_seen_at"] = s.now()
                sock.push({"type": "presence_ack"})
        writer.cancel()
    except (ConnectionError, RuntimeError):
        pass
    finally:
        s.sockets.discard(sock)
        for key in present:  # a closed socket's device shows nothing through it
            s.presence.pop(key, None)
        s.release_held()
    return ws


async def events_writer(s: State, sock: Socket) -> None:
    try:
        while not sock.ws.closed:
            await sock.wake.wait()
            sock.wake.clear()
            if sock.overflow:
                await sock.ws.close(code=WSCloseCode.TRY_AGAIN_LATER, message=b"too slow")
                return
            for item in s.feed(sock.cursor):
                await sock.ws.send_json(item)
                sock.cursor = max(sock.cursor, item["seq"])
            sock.cursor = max(sock.cursor, s.seq)
            while sock.ephemeral:
                await sock.ws.send_json(sock.ephemeral.popleft())
    except (ConnectionError, RuntimeError):
        pass


# ------------------------------------------------------------ topics

async def get_topics(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"topics": [s.topic_json(t) for t in s.topics.values()]})


async def get_topic(request: web.Request) -> web.Response:
    s = S(request)
    return ok(s.topic_json(s.topic(request.match_info["id"])))


def absolute_dir(value: Any) -> bool:
    """A ``start_dir``: an absolute path without ``..`` (the fake has no disk, so any such path exists)."""
    return isinstance(value, str) and value.startswith("/") and ".." not in value.split("/")


def check_settings(settings: Any, allow_null: bool) -> dict:
    if not isinstance(settings, dict):
        raise Refusal(400, "bad_request", "settings must be an object")
    for key, value in settings.items():
        if value is None:
            if allow_null:
                continue
            raise Refusal(400, "bad_setting", f"{key} cannot be null here", {"key": key})
        bad = ((key == "ceiling" and value not in STEPS) or (key == "notify" and value not in ("all", "needs_you", "none"))
               or (key == "color" and value not in PALETTE)
               or (key in ("ephemeral", "quiet") and not isinstance(value, bool))
               or (key == "emoji" and not (isinstance(value, str) and value and len(value) <= 16 and not value.isascii()
                                           and not any(ch.isspace() for ch in value)))
               or (key == "icon" and value not in ICONS)
               or (key in ("voice", "heartbeat", "grants") and not isinstance(value, dict))
               # A connection's tools: ["*"] (all), a list of tool names, or [] (none of it).
               or (key == "grants" and not all(
                   isinstance(tools, list) and all(isinstance(t, str) and t for t in tools)
                   and ("*" not in tools or tools == ["*"]) for tools in value.values()))
               or (key in ("model", "effort", "browser_profile", "avatar") and not isinstance(value, str))
               or (key == "start_dir" and not absolute_dir(value))
               or key not in SETTING_KEYS)
        if bad:
            raise Refusal(400, "bad_setting", f"bad value for {key}", {"key": key})
    return settings


@idempotent
async def create_topic(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    parent = s.topic(want(body, "parent_id", str))
    title = want(body, "title", str).strip()
    if not title:
        raise Refusal(400, "bad_request", "title is empty")
    settings = dict(check_settings(body.get("settings") or {}, allow_null=False))
    if parent["state"] == "closed":
        raise Refusal(409, "parent_closed", "the parent topic is closed")
    if parent["parent_id"] is None:
        settings.setdefault("grants", {})  # a topic created at the top starts with no connections
    t = s._topic(title, parent["id"], settings, s.now())
    s.stamp(t)
    s.log_topic(t["id"], actor(request), "create", None, None, title)
    return ok(s.topic_json(t), 201)


async def patch_topic(request: web.Request) -> web.Response:
    s = S(request)
    t = s.topic(request.match_info["id"])
    body = await body_of(request)
    title = want(body, "title", str, optional=True)
    locked = want(body, "locked", bool, optional=True)
    settings = check_settings(body["settings"], allow_null=True) if "settings" in body else {}
    who = actor(request)
    if title is not None and title != t["title"]:
        s.log_topic(t["id"], who, "rename", None, t["title"], title)
        t["title"] = title
    if locked is not None and locked != t["locked"]:
        s.log_topic(t["id"], who, "lock" if locked else "unlock")
        t["locked"] = locked
    for key, value in settings.items():
        before = t["settings"].get(key)
        if before == value:
            continue
        if value is None:
            t["settings"].pop(key, None)
        else:
            t["settings"][key] = value
        s.log_topic(t["id"], who, "set", key, before, value)
        other = {"emoji": "icon", "icon": "emoji"}.get(key)
        if value is not None and other in t["settings"]:  # a topic has an emoji or an icon, not both (2.44)
            s.log_topic(t["id"], who, "set", other, t["settings"].pop(other), None)
    s.assign_color(t)
    t["updated_at"] = s.now()
    s.touch_topics(s.subtree(t["id"]))
    return ok(s.topic_json(t))


def place(s: State, t: dict, parent_id: str, before_id: str | None) -> None:
    old = [x for x in s.children(t["parent_id"]) if x is not t]
    for i, x in enumerate(old):
        x["position"] = i
    new = [x for x in s.children(parent_id) if x is not t]
    index = len(new)
    if before_id is not None:
        before = s.topic(before_id)
        if before not in new:
            raise Refusal(400, "bad_request", "before_id is not a child of parent_id")
        index = new.index(before)
    new.insert(index, t)
    t["parent_id"] = parent_id
    for i, x in enumerate(new):
        x["position"] = i
    s.touch_topics(old + new, conversations=False)


async def move_topic(request: web.Request) -> web.Response:
    s = S(request)
    t = s.topic(request.match_info["id"])
    body = await body_of(request)
    parent = s.topic(want(body, "parent_id", str))
    before_id = want(body, "before_id", str, optional=True, nullable=True)
    if t["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root cannot move")
    if parent["id"] in {x["id"] for x in s.subtree(t["id"])}:
        raise Refusal(409, "cycle", "a topic cannot move into itself or below itself")
    if parent["state"] == "closed":
        raise Refusal(409, "parent_closed", "the new parent is closed")
    to_top = parent["parent_id"] is None
    if t.get("machine") and not to_top:
        raise Refusal(400, "bad_request", "a machine stays a top-level topic")
    if not t.get("machine") and s.machine_of(t["id"]) != (None if to_top else s.machine_of(parent["id"])):
        raise Refusal(400, "bad_request", "a topic cannot move into or out of a machine")
    old_parent = t["parent_id"]
    before = {c["id"]: s.resolve(c["topic_id"]) for c in s.conversations.values()
              if c["topic_id"] in {x["id"] for x in s.subtree(t["id"])}}
    place(s, t, parent["id"], before_id)
    s.assign_color(t)
    s.touch_topics(s.subtree(t["id"]))
    restarts = sum(1 for cid, r in before.items()
                   if s.derive(s.conversations[cid])["live"]
                   and any(r[k] != s.resolve(s.conversations[cid]["topic_id"])[k] for k in ("grants", "browser_profile")))
    fresh = sum(1 for cid, r in before.items() if r.get("agent") != s.resolve(s.conversations[cid]["topic_id"]).get("agent"))
    if old_parent != parent["id"]:
        s.log_topic(t["id"], actor(request), "move", "parent_id", old_parent, parent["id"])
    return ok({"topic": s.topic_json(t), "restarts": restarts, "fresh_sessions": fresh})


def close_topic(s: State, t: dict, who: str) -> list[str]:
    if t["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root cannot close")
    closed = []
    for x in s.subtree(t["id"]):
        if x["state"] == "closed":
            continue
        x["state"], x["closed_at"], x["closed_by"] = "closed", s.now(), t["id"]
        closed.append(x["id"])
        for c in s.conversations.values():
            if c["topic_id"] == x["id"] and not c["closed"] and c["trashed_at"] is None:
                s.interrupt(c)
                c["closed"], c["closed_by"] = True, t["id"]
        for sch in s.schedules.values():
            if sch["topic_id"] == x["id"] and sch["state"] == "active":
                sch["state"], sch["paused_by"], sch["paused_by_topic"] = "paused", "topic_closed", t["id"]
                sch["next_fire_at"] = None
                s.touch_schedule(sch)
    s.touch_topics([s.topics[i] for i in closed])
    s.log_topic(t["id"], who, "close")
    return closed


def reopen_topic(s: State, t: dict, who: str) -> list[str]:
    if t["state"] != "closed":
        return []
    if t["parent_id"] and s.topics[t["parent_id"]]["state"] == "closed":
        raise Refusal(409, "parent_closed", "the parent topic is closed")
    by = t["closed_by"]
    reopened = []
    for x in s.subtree(t["id"]):
        if x["state"] == "closed" and x["closed_by"] == by:
            x["state"], x["closed_at"], x["closed_by"] = "open", None, None
            reopened.append(x["id"])
    for c in s.conversations.values():
        if c["closed"] and c["closed_by"] == by:
            c["closed"], c["closed_by"] = False, None
    for sch in s.schedules.values():
        if sch["state"] == "paused" and sch.get("paused_by_topic") == by:
            sch["state"], sch["paused_by"], sch["paused_by_topic"] = "active", None, None
            sch["next_fire_at"] = s.next_fire(sch)
            s.touch_schedule(sch)
    s.touch_topics([s.topics[i] for i in reopened])
    s.log_topic(t["id"], who, "reopen")
    return reopened


async def post_close_topic(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"closed": close_topic(s, s.topic(request.match_info["id"]), actor(request))})


async def post_reopen_topic(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"reopened": reopen_topic(s, s.topic(request.match_info["id"]), actor(request))})


async def post_prepare_topic(request: web.Request) -> web.Response:
    """`POST /topics/{id}/prepare` (2.33): the fake runs no processes, so there is nothing to start; it answers as a
    server that prepared one, and stores and shows nothing."""
    s = S(request)
    t = s.topic(request.match_info["id"])
    if t["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root takes no conversations")
    if t["state"] != "open":
        raise Refusal(409, "topic_closed", f"{t['title']} is closed")
    return ok({"prepared": True, "expires_at": s.now() + 120})


async def delete_topic(request: web.Request) -> web.Response:
    s = S(request)
    t = s.topic(request.match_info["id"])
    body = await body_of(request)
    if t["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root cannot be deleted")
    if t["state"] != "closed":
        raise Refusal(409, "not_closed", "close the topic first")
    tree = s.subtree(t["id"])
    for x in tree:
        if x["locked"]:
            raise Refusal(409, "locked", f"{x['title']} is locked", {"topic_id": x["id"]})
    if body.get("confirm") != t["title"]:
        raise Refusal(400, "bad_request", "confirm must be the topic's title")
    ids = {x["id"] for x in tree}
    for x in tree:
        del s.topics[x["id"]]
        s.delete("topic", x["id"])
    for c in [c for c in s.conversations.values() if c["topic_id"] in ids]:
        del s.conversations[c["id"]]
        s.delete("conversation", c["id"])
        for m in [m for m in s.messages.values() if m["conversation_id"] == c["id"]]:
            del s.messages[m["id"]]
        for r in [r for r in s.reminders.values() if r["conversation_id"] == c["id"]]:
            del s.reminders[r["id"]]
            s.delete("reminder", r["id"])
    for sch in [x for x in s.schedules.values() if x["topic_id"] in ids]:
        del s.schedules[sch["id"]]
        s.delete("schedule", sch["id"])
    kept = [p for p in s.pins["items"] if p["id"] in s.topics or p["id"] in s.conversations]
    if kept != s.pins["items"]:
        s.pins["items"] = kept
        s.stamp(s.pins)
    siblings = s.children(t["parent_id"])
    for i, x in enumerate(siblings):
        if x["position"] != i:
            x["position"] = i
            s.stamp(x)
    return web.Response(status=204)


async def get_avatar(request: web.Request) -> web.Response:
    s = S(request)
    t = s.topic(request.match_info["id"])
    src = next((x for x in s.chain(t["id"]) if x["settings"].get("avatar")), None)
    if src is None:
        raise Refusal(404, "not_found", "no avatar")
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    return web.Response(body=png, content_type="image/png",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "max-age=3600"})


def _instructions_topic(request: web.Request) -> tuple[State, dict]:
    s = S(request)
    if "instructions" not in s.capabilities:
        raise Refusal(503, "unavailable", "topic instructions can be edited here once this instance is moved")
    t = s.topic(request.match_info["id"])
    if t["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root has no instructions of its own")
    return s, t


def _markdown(text: str) -> web.Response:
    """The text with its ETag (the SHA-1 of the text: no file is the SHA-1 of ""), and X-Claub-Over-Cap when over."""
    headers = {"ETag": '"' + hashlib.sha1(text.encode()).hexdigest() + '"'}
    if len(text.encode()) > TOPIC_CAP:
        headers["X-Claub-Over-Cap"] = str(TOPIC_CAP)
    return web.Response(text=text, content_type="text/markdown", headers=headers)


async def get_instructions(request: web.Request) -> web.Response:
    s, t = _instructions_topic(request)
    return _markdown(s.instructions.get(t["id"], ""))


async def put_instructions(request: web.Request) -> web.Response:
    s, t = _instructions_topic(request)
    text = await request.text()  # the body first: the comparison and the write follow with nothing awaited
    current = s.instructions.get(t["id"], "")
    if request.headers.get("If-Match") != '"' + hashlib.sha1(current.encode()).hexdigest() + '"':
        raise Refusal(412, "precondition_failed", "the instructions changed; fetch them again")
    size, had = len(text.encode()), len(current.encode())
    if size > TOPIC_CAP and size > had:
        raise Refusal(413, "too_large", f"TOPIC.md may be at most {TOPIC_CAP} bytes; this is {size}" if had <= TOPIC_CAP
                      else f"TOPIC.md is over its {TOPIC_CAP}-byte cap ({had} bytes) and may not grow; this is {size}")
    s.instructions[t["id"]] = text
    return _markdown(text)


async def get_topic_log(request: web.Request) -> web.Response:
    s = S(request)
    t = s.topic(request.match_info["id"])
    limit = int_query(request, "limit", 50, 1, 500)
    entries = [{k: e[k] for k in ("at", "actor", "action", "key", "before", "after")}
               for e in reversed(s.topic_log) if e["topic_id"] == t["id"]]
    return ok({"entries": entries[:limit]})


# ------------------------------------------------------------ conversations

def cursor_encode(c: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps([c["last_activity_at"], c["id"]]).encode()).decode()


async def list_conversations(request: web.Request) -> web.Response:
    s = S(request)
    scope = request.query.get("scope", "live")
    if scope not in ("live", "all", "trash"):
        raise Refusal(400, "bad_request", "scope is live, all or trash")
    limit = int_query(request, "limit", 50, 1, 200)
    convs = list(s.conversations.values())
    if "topic" in request.query:
        t = s.topic(request.query["topic"])
        ids = {x["id"] for x in s.subtree(t["id"])} if flag(request, "subtree") else {t["id"]}
        convs = [c for c in convs if c["topic_id"] in ids]
    if scope == "live":
        convs = [c for c in convs if s.derive(c)["live"]]
    elif scope == "trash":
        convs = [c for c in convs if c["trashed_at"] is not None]
    else:
        convs = [c for c in convs if c["trashed_at"] is None]
    if q := request.query.get("q"):
        convs = [c for c in convs if q.lower() in c["title"].lower()]
    convs.sort(key=lambda c: (c["last_activity_at"], c["id"]), reverse=True)
    if cur := request.query.get("cursor"):
        try:
            at, cid = json.loads(base64.urlsafe_b64decode(cur.encode()))
        except Exception:
            raise Refusal(400, "bad_request", "bad cursor")
        convs = [c for c in convs if (c["last_activity_at"], c["id"]) < (at, cid)]
    page = convs[:limit]
    nxt = cursor_encode(page[-1]) if len(convs) > limit else None
    return ok({"conversations": [s.conversation_json(c) for c in page], "next": nxt})


async def get_conversation(request: web.Request) -> web.Response:
    s = S(request)
    return ok(s.conversation_json(s.conversation(request.match_info["id"])))


async def get_speech(request: web.Request) -> web.Response:
    """`GET /messages/{id}/speech` (2.31): a loud 16 kHz tone, 0.2 s per word of the reply (its summary first)."""
    s = S(request)
    m = s.messages.get(request.match_info["id"])
    if m is None:
        raise Refusal(404, "not_found", "no such message")
    if m["role"] != "agent":
        raise Refusal(400, "bad_request", "only an agent's reply is spoken")
    text = (m["summary"] or m["text"] or "").strip()
    if not text or text.startswith("[SILENCE]"):
        return web.Response(status=204)
    samples = 3200 * len(text.split())
    tone = b"".join((8000 if (i // 8) % 2 else -8000).to_bytes(2, "little", signed=True) for i in range(16))
    return web.Response(body=tone * (samples // 16), headers={"Content-Type": "audio/L16; rate=16000; channels=1"})


def resolve_attachments(s: State, ids: Any) -> list[dict]:
    if ids is None:
        return []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise Refusal(400, "bad_request", "attachments must be a list of ids")
    if len(ids) > LIMITS["message_files"]:
        raise Refusal(413, "too_large", f"at most {LIMITS['message_files']} files per message")
    metas = []
    for i in ids:
        up = s.uploads.get(i)
        if up is None or up["sent"]:
            raise Refusal(400, "unknown_attachment", f"no unsent upload {i}")
        metas.append(up["meta"])
    if sum(m["size"] for m in metas) > LIMITS["message_bytes"]:
        raise Refusal(413, "too_large", f"at most {LIMITS['message_bytes'] // (1024 * 1024)} MiB per message")
    return metas


def same_send(msg: dict, conv_id: str | None, text: str, attachment_ids: list[str]) -> bool:
    return ((conv_id is None or msg["conversation_id"] == conv_id) and msg["text"] == text
            and [a["id"] for a in msg["attachments"]] == attachment_ids)


def by_client_id(s: State, client_id: str) -> dict | None:
    return next((m for m in s.messages.values() if m["client_id"] == client_id), None)


def user_send(s: State, conv: dict, text: str, metas: list[dict], client_id: str, source: str) -> dict:
    """Stores a user message and gives it to the agent; returns the send's answer, kept for retries."""
    for up in metas:
        s.uploads[up["id"]]["sent"] = True
    msg = s.add_message(conv, "user", text, attachments=metas, client_id=client_id, source=source, stamp_conv=False)
    conv["read_through"] = msg["id"]
    s.was_read(conv)
    for r in s.reminders.values():
        if r["conversation_id"] == conv["id"] and r["state"] in ("open", "snoozed"):
            r["state"], r["snoozed_until"] = "replied", None
            s.touch_reminder(r, "replied")
            s.cancel(reminder_id=r["id"])
    disposition, turn = s.submit(conv, msg)
    s.stamp(msg)
    s.stamp_conv(conv)
    msg["_answer"] = {"disposition": disposition, "turn_id": turn.id}
    return msg


async def create_conversation(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    topic_id = want(body, "topic_id", str)
    client_id = want(body, "client_id", str)
    text = want(body, "text", str)
    ids = want(body, "attachments", list, optional=True) or []
    mode = want(body, "mode", str, optional=True) or "chat"
    title = want(body, "title", str, optional=True)
    start_dir = want(body, "start_dir", str, optional=True)
    model = want(body, "model_override", str, optional=True)
    effort = want(body, "effort_override", str, optional=True)
    if mode not in ("chat", "quick"):
        raise Refusal(400, "bad_request", "mode is chat or quick")
    if start_dir is not None and not absolute_dir(start_dir):
        raise Refusal(400, "bad_request", "start_dir must be an absolute directory")
    if model is not None and not model.strip():
        raise Refusal(400, "bad_request", "model_override must be a model name")
    if effort is not None and effort not in ("low", "medium", "high", "xhigh", "max"):
        raise Refusal(400, "bad_request", "effort_override must be one of low, medium, high, xhigh, max")
    if (prior := by_client_id(s, client_id)) is not None:
        conv = s.conversations.get(prior["conversation_id"])
        first = conv and s.conv_messages(conv["id"])[0]["id"] == prior["id"]
        if not first or not same_send(prior, None, text, ids) or topic_id != conv["topic_id"] or "_routed" in prior:
            raise Refusal(409, "client_id_reused", "that client_id was used for another message")
        return ok({"conversation": s.conversation_json(conv), "message": dict_message(prior),
                   "disposition": prior["_answer"]["disposition"]})
    topic = s.topic(topic_id)
    if topic["parent_id"] is None:
        raise Refusal(400, "bad_request", "the root takes no conversations; send without a topic to POST /route")
    if topic["state"] == "closed":
        raise Refusal(409, "topic_closed", "the topic is closed")
    metas = resolve_attachments(s, ids)
    conv = s.new_conversation(topic["id"], title or text, "quick" if mode == "quick" else "chat",
                              provisional=title is None)
    conv["_start_dir"] = start_dir  # kept, never on the wire (as the server keeps it)
    conv["model_override"] = model
    conv["effort_override"] = effort
    msg = user_send(s, conv, text, metas, client_id, source_of(request))
    return ok({"conversation": s.conversation_json(conv), "message": dict_message(msg),
               "disposition": msg["_answer"]["disposition"]}, 201)


async def route_message(request: web.Request) -> web.Response:
    """`POST /route`: a message without a topic, sent where the router decides; a retry is the stored answer."""
    s = S(request)
    body = await body_of(request)
    client_id = want(body, "client_id", str)
    text = want(body, "text", str)
    ids = want(body, "attachments", list, optional=True) or []
    mode = want(body, "mode", str, optional=True) or "chat"
    if mode not in ("chat", "quick"):
        raise Refusal(400, "bad_request", "mode is chat or quick")
    if (prior := by_client_id(s, client_id)) is not None:
        if "_routed" not in prior or not same_send(prior, None, text, ids):
            raise Refusal(409, "client_id_reused", "that client_id was used for another message")
        conv = s.conversations[prior["conversation_id"]]
        return ok({"conversation": s.conversation_json(conv), "message": dict_message(prior),
                   "disposition": prior["_answer"]["disposition"], "routed": prior["_routed"]})
    metas = resolve_attachments(s, ids)
    topic, conv, reason = s.route(text)
    continued = conv is not None
    if conv is None:
        conv = s.new_conversation(topic["id"], text, "quick" if mode == "quick" else "chat")
    msg = user_send(s, conv, text, metas, client_id, source_of(request))
    msg["_routed"] = {"topic_id": topic["id"], "conversation_id": conv["id"], "continued": continued, "reason": reason}
    return ok({"conversation": s.conversation_json(conv), "message": dict_message(msg),
               "disposition": msg["_answer"]["disposition"], "routed": msg["_routed"]}, 201)


_SUMMARY = re.compile(r"\[SUMMARY\](.*?)\[/SUMMARY\]", re.DOTALL)


def split_summary(text: str) -> tuple[str | None, str]:
    """A scripted reply's ``[SUMMARY]…[/SUMMARY]`` block and the rest, as the server's ``reply_summary`` splits it."""
    match = _SUMMARY.search(text)
    if match is None:
        return None, text
    summary, rest = match.group(1).strip(), (text[:match.start()] + "\n\n" + text[match.end():]).strip()
    return (summary, rest) if summary and rest else (None, (summary or rest))


def dict_message(m: dict) -> dict:
    return {k: v for k, v in m.items() if not k.startswith("_")}


async def post_message(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    body = await body_of(request)
    client_id = want(body, "client_id", str)
    text = want(body, "text", str)
    ids = want(body, "attachments", list, optional=True) or []
    if (prior := by_client_id(s, client_id)) is not None:
        opened = s.conv_messages(prior["conversation_id"])[0]["id"] == prior["id"]  # by POST /conversations
        if not same_send(prior, conv["id"], text, ids) or opened or "_routed" in prior:
            raise Refusal(409, "client_id_reused", "that client_id was used for another message")
        return ok({"message": dict_message(prior), **prior["_answer"]})
    s.take_message(conv)
    metas = resolve_attachments(s, ids)
    msg = user_send(s, conv, text, metas, client_id, source_of(request))
    return ok({"message": dict_message(msg), **msg["_answer"]}, 201)


def embed_conversation(s: State, name: str, key: str, title: Any) -> tuple[dict, bool]:
    """(the conversation embed *name* links to *key*, whether it was made now; 2.40)."""
    if name not in s.embeds:
        raise Refusal(404, "unknown_embed", f"there is no embed {name}")
    if not key.strip() or len(key) > 200:
        raise Refusal(400, "bad_request", "a key is 1 to 200 characters")
    if title is not None and not isinstance(title, str):
        raise Refusal(400, "bad_request", "title has the wrong type")
    for conv in s.conversations.values():
        if (conv.get("links") or {}).get(name) == key:
            return conv, False
    topic = s.topics[s.embeds[name]]
    if topic["state"] == "closed":
        raise Refusal(409, "topic_closed", "the topic is closed")
    title = (title or "").strip() or key
    conv = s.new_conversation(topic["id"], title, "chat", provisional=False)
    conv["links"] = {name: key}
    s.stamp(conv)
    return conv, True


async def get_embeds(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"embeds": [{"name": name, "topic_id": tid} for name, tid in sorted(s.embeds.items())]})


async def put_embed_conversation(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    conv, made = embed_conversation(s, request.match_info["name"], request.match_info["key"], body.get("title"))
    return ok(s.conversation_json(conv), 201 if made else 200)


async def post_embed_message(request: web.Request) -> web.Response:
    """As `POST /conversations/{id}/messages` into the embed's conversation for the key, its source `embed`."""
    s = S(request)
    body = await body_of(request)
    conv, _ = embed_conversation(s, request.match_info["name"], request.match_info["key"], body.get("title"))
    client_id = want(body, "client_id", str)
    text = want(body, "text", str)
    if (prior := by_client_id(s, client_id)) is not None:
        if not same_send(prior, conv["id"], text, []) or "_routed" in prior:
            raise Refusal(409, "client_id_reused", "that client_id was used for another message")
        return ok({"conversation": s.conversation_json(conv), "message": dict_message(prior), **prior["_answer"]})
    s.take_message(conv)
    msg = user_send(s, conv, text, [], client_id, "embed")
    return ok({"conversation": s.conversation_json(conv), "message": dict_message(msg), **msg["_answer"]}, 201)


async def get_messages(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    limit = int_query(request, "limit", 50, 1, 200)
    msgs = s.conv_messages(conv["id"])
    orders = [m["order"] for m in msgs]
    given = [k for k in ("before", "after", "around") if k in request.query]
    if len(given) > 1:
        raise Refusal(400, "bad_request", "give at most one of before, after, around")

    def index_of(mid: str) -> int:
        m = s.messages.get(mid)
        if m is None or m["conversation_id"] != conv["id"]:
            raise Refusal(404, "not_found", f"no message {mid} here")
        return orders.index(m["order"])

    if not given:
        lo, hi = max(0, len(msgs) - limit), len(msgs)
    elif given[0] == "before":
        hi = index_of(request.query["before"])
        lo = max(0, hi - limit)
    elif given[0] == "after":
        lo = index_of(request.query["after"]) + 1
        hi = min(len(msgs), lo + limit)
    else:
        i = index_of(request.query["around"])
        lo = max(0, i - (limit - 1) // 2)
        hi = min(len(msgs), lo + limit)
        lo = max(0, hi - limit)
    return ok({"messages": [dict_message(m) for m in msgs[lo:hi]], "has_before": lo > 0, "has_after": hi < len(msgs)})


async def patch_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    body = await body_of(request)
    if "title" in body:
        conv["title"], conv["title_provisional"] = want(body, "title", str), False
    for key in ("model_override", "voice_model_override", "effort_override", "voice_effort_override"):
        if key in body:
            val = want(body, key, str, nullable=True)
            if key.endswith("effort_override") and val is not None and val not in EFFORTS:
                raise Refusal(400, "bad_request", f"{key} must be one of low, medium, high, xhigh, max")
            conv[key] = val
    if "ephemeral" in body:
        conv["ephemeral"] = want(body, "ephemeral", bool)
        conv["kept"] = not conv["ephemeral"]
    if "pinned_links" in body:
        conv["pinned_links"] = pinned_links(conv, want(body, "pinned_links", list), s.now())
    s.stamp_conv(conv)
    return ok(s.conversation_json(conv))


async def move_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    body = await body_of(request)
    topic = s.topic(want(body, "topic_id", str))
    if topic["state"] == "closed":
        raise Refusal(409, "topic_closed", "the topic is closed")
    before = s.resolve(conv["topic_id"])
    conv["topic_id"] = topic["id"]
    after = s.resolve(topic["id"])
    s.stamp_conv(conv)
    restart = any(before[k] != after[k] for k in ("grants", "browser_profile"))
    return ok({"conversation": s.conversation_json(conv), "restart": restart})


@idempotent
async def promote_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    body = await body_of(request)
    title = want(body, "title", str)
    parent = s.topic(want(body, "parent_id", str, optional=True) or conv["topic_id"])
    if parent["state"] == "closed":
        raise Refusal(409, "parent_closed", "the parent topic is closed")
    t = s._topic(title, parent["id"], {}, s.now())
    s.stamp(t)
    s.log_topic(t["id"], actor(request), "create", None, None, title)
    conv["topic_id"] = t["id"]
    s.stamp_conv(conv)
    return ok({"topic": s.topic_json(t), "conversation": s.conversation_json(conv)}, 201)


async def trash_conversation(request: web.Request) -> web.Response:
    """Into the trash (one closed with its topic too); nothing deletes it yet."""
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    s.interrupt(conv)
    if conv["trashed_at"] is None:
        conv["closed"], conv["closed_by"], conv["trashed_at"] = False, None, s.now()
        s.stamp_conv(conv)
    return ok(s.conversation_json(conv))


async def restore_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    if s.topics[conv["topic_id"]]["state"] == "closed":
        raise Refusal(409, "topic_closed", "the topic is closed")
    if conv["trashed_at"] is not None:
        conv["trashed_at"] = None
        s.stamp_conv(conv)
    return ok(s.conversation_json(conv))


async def interrupt_conversation(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"interrupted": s.interrupt(s.conversation(request.match_info["id"]))})


async def send_now_conversation(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"interrupted": s.send_now(s.conversation(request.match_info["id"]))})


async def clear_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    s.log.append({"at": time.time(), "action": "clear", "conversation_id": conv["id"]})
    return ok(s.conversation_json(conv))


async def compact_conversation(request: web.Request) -> web.Response:
    """2.26: compacts at once (the fake has no context to wait for) and marks it with a `compaction` notice."""
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    s.log.append({"at": time.time(), "action": "compact", "conversation_id": conv["id"]})
    pct = conv.get("context_pct")
    conv["context_pct"] = None if pct is None else min(pct, 2.0)
    readings = [f"{p:.0f}%" for p in (pct, conv["context_pct"]) if p is not None]
    s.add_message(conv, "notice", "Compacted" + (f" · context {' → '.join(readings)}" if readings else ""),
                  kind="compaction")
    return ok(s.conversation_json(conv), 202)


async def read_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    body = await body_of(request)
    through = s.messages.get(want(body, "through", str))
    if through is None or through["conversation_id"] != conv["id"]:
        raise Refusal(400, "bad_request", "through names no message of this conversation")
    current = s.messages.get(conv["read_through"] or "")
    if current is None or through["order"] > current["order"]:
        conv["read_through"] = through["id"]
        s.stamp_conv(conv)
        s.was_read(conv)
    return ok(s.conversation_json(conv))


async def unread_conversation(request: web.Request) -> web.Response:
    s = S(request)
    conv = s.conversation(request.match_info["id"])
    msgs = s.conv_messages(conv["id"])
    agent = [i for i, m in enumerate(msgs) if m["role"] == "agent"]
    if agent:
        i = agent[-1]
        conv["read_through"] = msgs[i - 1]["id"] if i > 0 else None
        s.stamp_conv(conv)
    return ok(s.conversation_json(conv))


# ------------------------------------------------------------ uploads

async def upload(request: web.Request) -> web.Response:
    s = S(request)
    if request.content_length is None:
        raise Refusal(411, "length_required", "Content-Length is required")
    if not request.content_type.startswith("multipart/"):
        raise Refusal(400, "bad_request", "expected multipart/form-data")
    reader = await request.multipart()
    async for part in reader:
        if part.name != "file":
            continue
        data = bytearray()
        while chunk := await part.read_chunk():
            data.extend(chunk)
            if len(data) > LIMITS["upload_bytes"]:
                raise Refusal(413, "too_large", "at most 20 MiB per file")
        meta = {"id": new_id("f"), "name": part.filename or "file",
                "mime": part.headers.get("Content-Type", "application/octet-stream"), "size": len(data)}
        s.uploads[meta["id"]] = {"meta": meta, "data": bytes(data), "sent": False}
        return ok(meta, 201)
    raise Refusal(400, "bad_request", "no file part")


async def get_attachment(request: web.Request) -> web.Response:
    s = S(request)
    up = s.uploads.get(request.match_info["id"])
    if up is None:
        raise Refusal(404, "not_found", "no such attachment")
    meta = up["meta"]
    return web.Response(body=up["data"], content_type=meta["mime"],
                        headers={"Content-Disposition": f'attachment; filename="{meta["name"]}"',
                                 "X-Content-Type-Options": "nosniff"})


# ------------------------------------------------------------ search, reminders, schedules

async def icons(request: web.Request) -> web.Response:
    q = "-".join(request.query.get("q", "").lower().split())
    if not q:
        raise Refusal(400, "bad_request", "q is required")
    limit = int_query(request, "limit", 60, 1, 200)
    found = sorted((not name.startswith(q), len(name), name) for name in ICONS if q in name)
    return web.json_response({"icons": [{"name": n, "path": ICONS[n]} for _, _, n in found[:limit]]})


async def get_page(request: web.Request) -> web.Response:
    """A hosted page's title (2.46). The fake hosts none: a page is one a conversation has pinned, as publishing does."""
    page_id = request.match_info["id"]
    for c in S(request).conversations.values():
        for link in c.get("pinned_links") or []:
            if link["url"].endswith(f"/app/pages/{page_id}"):
                return web.json_response({"id": page_id, "title": link["title"]})
    raise Refusal(404, "not_found", "no such page")


async def search(request: web.Request) -> web.Response:
    s = S(request)
    q = request.query.get("q", "").strip()
    if not q:
        raise Refusal(400, "bad_request", "q is required")
    kinds = set((request.query.get("kinds") or "message,note").split(","))
    limit = int_query(request, "limit", 20, 1, 100)
    offset = int_query(request, "cursor", 0)
    focus = s.topic(request.query["topic"]) if "topic" in request.query else None
    allowed = None
    if focus and flag(request, "subtree"):
        allowed = {x["id"] for x in s.subtree(focus["id"])}
    elif focus and request.query.get("subtree") in ("0", "false"):
        allowed = {focus["id"]}
    ancestors = [t["id"] for t in s.chain(focus["id"])] if focus else []
    hits = []
    if "message" in kinds:
        for m in s.messages.values():
            conv = s.conversations[m["conversation_id"]]
            if "conversation" in request.query and conv["id"] != request.query["conversation"]:
                continue
            if allowed is not None and conv["topic_id"] not in allowed:
                continue
            i = m["text"].lower().find(q.lower())
            if i < 0 or m["role"] == "notice":
                continue
            snippet = ("…" if i > 20 else "") + m["text"][max(0, i - 20):i] + "«" + m["text"][i:i + len(q)] + "»" + \
                m["text"][i + len(q):i + len(q) + 40]
            rank = ancestors.index(conv["topic_id"]) if conv["topic_id"] in ancestors else len(ancestors)
            closed = s.topics[conv["topic_id"]]["state"] == "closed"
            hits.append(((rank, closed, -m["at"]), {
                "kind": "message", "topic_id": conv["topic_id"], "conversation_id": conv["id"], "message_id": m["id"],
                "title": conv["title"], "role": m["role"], "at": m["at"], "path": None, "heading": None,
                "snippet": snippet}))
    hits.sort(key=lambda h: h[0])
    page = [h for _, h in hits[offset:offset + limit]]
    return ok({"hits": page, "next": str(offset + limit) if len(hits) > offset + limit else None})


async def list_reminders(request: web.Request) -> web.Response:
    s = S(request)
    which = request.query.get("state", "open")
    rems = list(s.reminders.values())
    if which == "open":
        rems = [r for r in rems if r["state"] in ("open", "snoozed")]
    elif which == "all":
        cutoff = s.now() - 7 * 86400
        rems = [r for r in rems if r["updated_at"] >= cutoff or r["state"] in ("open", "snoozed")]
    else:
        raise Refusal(400, "bad_request", "state is open or all")
    rems.sort(key=lambda r: r["created_at"], reverse=True)
    return ok({"reminders": [s.reminder_json(r) for r in rems]})


async def reminder_action(request: web.Request) -> web.Response:
    s = S(request)
    r = s.reminders.get(request.match_info["id"])
    if r is None:
        raise Refusal(404, "not_found", "no such reminder")
    body = await body_of(request)
    action = body.get("action")
    if action not in ("done", "skip", "seen", "snooze", "decline"):
        raise Refusal(400, "bad_request", f"unknown action {action!r}")
    snooze_s = s.settings["escalation"]["snooze_s"]
    given = body.get("seconds")
    if given is not None and (isinstance(given, bool) or not isinstance(given, (int, float)) or given <= 0):
        raise Refusal(400, "bad_request", "seconds must be a positive number")
    if r["state"] not in ("open", "snoozed"):
        return ok(s.reminder_json(r))
    if action == "done":
        r["state"], r["snoozed_until"] = "done", None
        s.touch_reminder(r, "done")
    elif action == "skip":
        r["state"], r["snoozed_until"] = "skipped", None
        s.touch_reminder(r, "skipped")
    elif action == "seen":
        if not r["reminder"]:
            r["state"] = "done"
        s.touch_reminder(r, "seen")
        return ok(s.reminder_json(r))
    else:
        seconds = body.get("seconds", snooze_s) if action == "snooze" else snooze_s
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
            raise Refusal(400, "bad_request", "seconds must be a positive number")
        if r["reminder"]:
            r["state"], r["snoozed_until"] = "snoozed", s.now() + seconds
        else:
            r["state"], r["snoozed_until"] = "done", None
        s.touch_reminder(r, "snoozed" if action == "snooze" else "declined")
    s.cancel(reminder_id=r["id"])
    return ok(s.reminder_json(r))


async def list_schedules(request: web.Request) -> web.Response:
    s = S(request)
    scheds = list(s.schedules.values())
    if "topic" in request.query:
        t = s.topic(request.query["topic"])
        ids = {x["id"] for x in s.subtree(t["id"])} if flag(request, "subtree") else {t["id"]}
        scheds = [x for x in scheds if x["topic_id"] in ids]
    return ok({"schedules": [s.schedule_json(x) for x in scheds]})


def schedule(s: State, sid: str) -> dict:
    if sid not in s.schedules:
        raise Refusal(404, "not_found", "no such schedule")
    return s.schedules[sid]


async def pause_schedule(request: web.Request) -> web.Response:
    s = S(request)
    x = schedule(s, request.match_info["id"])
    if x["state"] == "active":
        x["state"], x["paused_by"], x["next_fire_at"] = "paused", "user", None
        s.touch_schedule(x)
    return ok(s.schedule_json(x))


async def resume_schedule(request: web.Request) -> web.Response:
    s = S(request)
    x = schedule(s, request.match_info["id"])
    if x["state"] == "paused":
        if s.topics[x["topic_id"]]["state"] == "closed":
            raise Refusal(409, "topic_closed", "the schedule's topic is closed; reopen it")
        x["state"], x["paused_by"], x["paused_by_topic"] = "active", None, None
        x["next_fire_at"] = s.next_fire(x)
        s.touch_schedule(x)
    return ok(s.schedule_json(x))


async def delete_schedule(request: web.Request) -> web.Response:
    s = S(request)
    x = schedule(s, request.match_info["id"])
    del s.schedules[x["id"]]
    s.delete("schedule", x["id"])
    if x["conversation_id"] in s.conversations:
        s.stamp_conv(s.conversations[x["conversation_id"]])
    return web.Response(status=204)


# ------------------------------------------------------------ pins and settings

def check_pin(s: State, item: Any) -> dict:
    if not isinstance(item, dict) or item.get("kind") not in ("topic", "conversation"):
        raise Refusal(400, "bad_request", "a pin is {kind: topic|conversation, id}")
    pool = s.topics if item["kind"] == "topic" else s.conversations
    if item.get("id") not in pool:
        raise Refusal(400, "bad_request", f"no {item['kind']} {item.get('id')}")
    return {"kind": item["kind"], "id": item["id"]}


def set_pins(s: State, items: list[dict]) -> list[dict]:
    """Replaces the pins; returns the pins whose `pinned` flipped (their resources are restamped)."""
    old = s.pins["items"]
    if items == old:
        return []
    s.pins["items"] = items
    s.stamp(s.pins)
    flipped = [p for p in old if p not in items] + [p for p in items if p not in old]
    for p in flipped:
        rec = (s.topics if p["kind"] == "topic" else s.conversations).get(p["id"])
        if rec is not None:
            s.stamp_conv(rec) if p["kind"] == "conversation" else s.stamp(rec)
    return flipped


def pins_change(s: State, flipped: list[dict]) -> dict:
    """The answer of a pins change: the pins, and the topics and conversations whose `pinned` flipped."""
    topics = [s.topic_json(s.topics[p["id"]]) for p in flipped if p["kind"] == "topic" and p["id"] in s.topics]
    convs = [s.conversation_json(s.conversations[p["id"]]) for p in flipped
             if p["kind"] == "conversation" and p["id"] in s.conversations]
    return {"pins": s.item("pins", s.pins)["pins"], "topics": topics, "conversations": convs}


async def get_pins(request: web.Request) -> web.Response:
    s = S(request)
    return ok(s.item("pins", s.pins)["pins"])


async def put_pins(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    items = [check_pin(s, i) for i in want(body, "items", list)]
    unique = []
    for i in items:
        if i not in unique:
            unique.append(i)
    return ok(pins_change(s, set_pins(s, unique)))


@idempotent
async def post_pin(request: web.Request) -> web.Response:
    s = S(request)
    pin = check_pin(s, await body_of(request))
    flipped = set_pins(s, s.pins["items"] + [pin]) if pin not in s.pins["items"] else []
    return ok(pins_change(s, flipped))


async def delete_pin(request: web.Request) -> web.Response:
    s = S(request)
    pin = {"kind": request.match_info["kind"], "id": request.match_info["id"]}
    return ok(pins_change(s, set_pins(s, [p for p in s.pins["items"] if p != pin])))


async def get_settings(request: web.Request) -> web.Response:
    s = S(request)
    return ok(s.item("settings", s.settings)["settings"])


async def patch_settings(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    if "escalation" in body:
        esc = body["escalation"]
        if not isinstance(esc, dict):
            raise Refusal(400, "bad_request", "escalation must be an object")
        for k, v in esc.items():
            if k in ESCALATION and v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                                                       or v != int(v) or v <= 0):
                raise Refusal(400, "bad_request", f"{k} must be positive whole seconds")
    if "default_ceiling" in body and body["default_ceiling"] not in STEPS:
        raise Refusal(400, "bad_request", "default_ceiling must be a step")
    if "quiet_hours" in body and body["quiet_hours"] is not None and not isinstance(body["quiet_hours"], dict):
        raise Refusal(400, "bad_request", "quiet_hours must be an object or null")
    pins = body.get("pinned_models")
    if pins is not None and (not isinstance(pins, list) or not all(isinstance(v, str) and v.strip() for v in pins)
                             or len(set(pins)) > 20):
        raise Refusal(400, "bad_request", "pinned_models must be a list of model names or null")
    tabs = body.get("tab_order")
    if tabs is not None and (not isinstance(tabs, list) or not all(isinstance(v, str) and v.strip() for v in tabs)
                             or len(set(tabs)) > 50):
        raise Refusal(400, "bad_request", "tab_order must be a list of tab ids or null")
    if "tab_order" in body:
        s.settings["tab_order"] = [] if tabs is None else list(dict.fromkeys(v.strip() for v in tabs))
    if "pinned_models" in body:
        s.settings["pinned_models"] = list(DEFAULT_PINNED_MODELS) if pins is None else list(dict.fromkeys(v.strip() for v in pins))
    if "model_efforts" in body:
        efforts = body["model_efforts"]
        if not isinstance(efforts, dict):
            raise Refusal(400, "bad_request", "model_efforts must be an object")
        merged = dict(s.settings.get("model_efforts") or {})
        for k, v in efforts.items():
            if not isinstance(k, str) or not k.strip() or len(k) > 200:
                raise Refusal(400, "bad_request", "model_efforts keys must be model names")
            name = k.strip()
            if v is None:
                merged.pop(name, None)
            elif v in ("low", "medium", "high", "xhigh", "max"):
                merged[name] = v
            else:
                raise Refusal(400, "bad_request", "model_efforts values must be low, medium, high, xhigh, max, or null")
        if len(merged) > 50:
            raise Refusal(400, "bad_request", "model_efforts takes at most 50 models")
        s.settings["model_efforts"] = merged
    for k, v in (body.get("escalation") or {}).items():
        if k in ESCALATION:
            s.settings["escalation"][k] = ESCALATION[k] if v is None else int(v)
    if "quiet_hours" in body:
        s.settings["quiet_hours"] = body["quiet_hours"]
    if "default_ceiling" in body:
        s.settings["default_ceiling"] = body["default_ceiling"]
        s.touch_topics(list(s.topics.values()), conversations=False)
    s.stamp(s.settings)
    return ok(s.item("settings", s.settings)["settings"])


async def get_status(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"ok": True, "fake": True, "seq": s.seq})


# ------------------------------------------------------------ devices

def device_json(d: dict) -> dict:
    return {k: d[k] for k in ("id", "kind", "name", "client", "capabilities", "actor", "last_seen_at", "push")}


async def put_device(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    kind = want(body, "kind", str)
    if kind == "fcm":
        target = want(body, "token", str).strip()
        if not target:
            raise Refusal(400, "bad_request", "token must be the device's FCM token")
        same = target
    elif kind == "webpush":
        if "webpush" not in s.capabilities:
            raise Refusal(503, "unavailable", "this server has no Web Push")
        target = want(body, "subscription", dict)
        same = endpoint = target.get("endpoint")
        keys = target.get("keys")
        host = urlsplit(endpoint).hostname or "" if isinstance(endpoint, str) else ""
        # The server posts to the endpoint: https, and only to the push services browsers use.
        if not isinstance(keys, dict) or not isinstance(keys.get("p256dh"), str) or not isinstance(keys.get("auth"), str) \
                or not endpoint.startswith("https://") or not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
            raise Refusal(400, "bad_request", "subscription must be a browser's: keys, and an https endpoint at a "
                                              "browser vendor's push service")
    else:
        raise Refusal(400, "bad_request", "kind is fcm or webpush")
    caps = want(body, "capabilities", list)
    d = {"id": request.match_info["id"], "kind": kind, "target": target, "same": same, "name": want(body, "name", str),
         "client": request.headers.get("X-Claub-Client"), "capabilities": [c for c in caps if isinstance(c, str)],
         "actor": actor(request), "last_seen_at": s.now(), "push": "ok"}
    # One phone or browser is one device: the same token or endpoint under another id replaces that one.
    for other in [o for o in s.devices.values() if o["id"] != d["id"] and o["kind"] == kind and o["same"] == same]:
        del s.devices[other["id"]]
    s.devices[d["id"]] = d
    return ok(device_json(d))


async def delete_device(request: web.Request) -> web.Response:
    S(request).devices.pop(request.match_info["id"], None)
    return web.Response(status=204)


async def list_devices(request: web.Request) -> web.Response:
    return ok({"devices": [device_json(d) for d in S(request).devices.values()]})


async def webpush_key(request: web.Request) -> web.Response:
    if "webpush" not in S(request).capabilities:
        raise Refusal(503, "unavailable", "this server has no Web Push")
    # The shape of a real one (an uncompressed P-256 point, 65 bytes, base64url), so a browser accepts it.
    return ok({"key": "B" + "Fake" * 21 + "FA"})


# ------------------------------------------------------------ the Android releases (2.9; per app 2.30)

CLAUB_APP_ID = "com.asempruch.claub"
APP_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+")


def app_id_of(request: web.Request) -> str:
    raw = request.query.get("app_id", "")
    if not raw:
        return CLAUB_APP_ID
    if not APP_ID.fullmatch(raw):
        raise Refusal(400, "bad_request", "app_id must be an Android package name")
    return raw


async def android_releases(request: web.Request) -> web.Response:
    s = S(request)
    return ok({"releases": [s.android[k][0] for k in sorted(s.android)]})


async def android_release(request: web.Request) -> web.Response:
    held = S(request).android.get(app_id_of(request))
    if held is None:
        raise Refusal(404, "not_found", "no Android release of that app was published here")
    return ok(held[0])


async def android_apk(request: web.Request) -> web.Response:
    held = S(request).android.get(app_id_of(request))
    if held is None:
        raise Refusal(404, "not_found", "no Android release of that app was published here")
    return web.Response(body=held[1], content_type="application/vnd.android.package-archive")


async def publish_android_release(request: web.Request) -> web.Response:
    s = S(request)
    app_id = app_id_of(request)
    code, name = request.query.get("version_code", ""), request.query.get("version_name", "")
    if not code.isdigit() or int(code) <= 0 or not name:
        raise Refusal(400, "bad_request", "a positive version_code and a version_name")
    body = await request.read()
    if not body:
        raise Refusal(400, "bad_request", "the release is empty")
    held = s.android.get(app_id)
    if held is not None and int(code) <= held[0]["version_code"]:
        raise Refusal(409, "stale_release", "publish a higher version_code")
    release = {"version_code": int(code), "version_name": name, "sha256": hashlib.sha256(body).hexdigest(),
               "size": len(body), "published_at": s.now(), "published_by": actor(request), "app_id": app_id}
    if request.query.get("label"):
        release["label"] = request.query["label"]
    s.android[app_id] = (release, body)
    for d in s.devices.values():
        if d["kind"] == "fcm" and "app_update" in d["capabilities"]:
            s.record_push(d, {"type": "update", "version_code": code, "app_id": app_id}, 24 * 3600)
    return ok(release)


# ------------------------------------------------------------ calls

@idempotent
async def start_call(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    device_id = want(body, "device_id", str, optional=True)
    voice_model = want(body, "voice_model", str, optional=True)
    if voice_model is not None and not voice_model.strip():
        raise Refusal(400, "bad_request", "voice_model must be a nonempty string")
    voice_effort = want(body, "voice_effort", str, optional=True)
    if voice_effort is not None and voice_effort not in EFFORTS:
        raise Refusal(400, "bad_request", "voice_effort must be one of low, medium, high, xhigh, max")
    if device_id is not None and device_id in s.devices and "calls" not in s.devices[device_id]["capabilities"]:
        raise Refusal(403, "no_calls", "this device cannot carry calls")
    running = s.active_call()
    if running is not None and device_id is not None and running["device_id"] == device_id and running["ws"] is None:
        s.end_call(running, "lost")  # this device's own call, whose socket is gone or never opened
        running = None
    if running is not None:
        raise Refusal(409, "call_in_progress", "a call is already running", {"call": s.call_json(running)})
    if s.voice["fail_calls"]:
        raise Refusal(503, "unavailable", "voice is not available")
    if "conversation_id" in body:
        conv = s.conversation(body["conversation_id"])
        s.take_message(conv)
    else:
        if "topic_id" not in body:
            raise Refusal(400, "bad_request", "a call needs a conversation_id or a topic_id")
        topic = s.topic(body["topic_id"])
        if topic["parent_id"] is None:
            raise Refusal(400, "bad_request", "the root takes no calls")
        if topic["state"] == "closed":
            raise Refusal(409, "topic_closed", "the topic is closed")
        conv = s.new_conversation(topic["id"], "Call", "voice")
    if voice_model is not None or voice_effort is not None:
        if voice_model is not None:
            conv["voice_model_override"] = voice_model
        if voice_effort is not None:
            conv["voice_effort_override"] = voice_effort
        s.stamp_conv(conv)
    call = s.begin_call(conv, "outgoing", device_id=device_id)
    return ok({"call": s.call_json(call)}, 201)


async def decline_call(request: web.Request) -> web.Response:
    s = S(request)
    call = s.calls.get(request.match_info["id"])
    if call is None or call["state"] == "ended":
        raise Refusal(404, "not_found", "no such call, or it is over")
    if call["state"] != "ringing" or call["socket"]:
        return web.Response(status=204)
    s.end_call(call, "declined")
    if call["reminder_id"] and (r := s.reminders.get(call["reminder_id"])) and r["state"] in ("open", "snoozed"):
        r["state"], r["snoozed_until"] = "snoozed", s.now() + s.settings["escalation"]["snooze_s"]
        s.touch_reminder(r, "declined")
    return web.Response(status=204)


async def current_call(request: web.Request) -> web.Response:
    s = S(request)
    call = s.active_call()
    return ok({"call": s.call_json(call) if call else None})


async def call_audio_ws(request: web.Request) -> web.StreamResponse:
    s = S(request)
    call = s.calls.get(request.match_info["id"])
    if call is None or call["state"] == "ended":
        raise Refusal(404, "not_found", "no such call, or it is over")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    old, call["ws"] = call["ws"], ws
    if call.get("grace_task"):
        call["grace_task"].cancel()
    if call["socket"]:  # reopened: the new socket replaces the old one
        if old is not None:
            s.spawn(old.close())
        if call["state"] == "connected":
            await ws.send_json({"type": "connected"})
        return await serve_call_audio(s, call, ws)
    call["socket"] = True
    call["ring_task"].cancel()
    if call["direction"] == "incoming":
        s.cancel(call_id=call["id"])

    async def connect() -> None:
        await asyncio.sleep(s.voice["connect_delay_s"])
        if call["state"] != "ringing":
            return
        call["state"], call["connected_at"] = "connected", s.now()
        s.ephemeral({"type": "call", "call": s.call_json(call)})
        if call["ws"] is None:
            return  # reopening: the new socket is told
        try:
            await call["ws"].send_json({"type": "connected"})
        except (ConnectionError, RuntimeError):
            pass

    call["connect_task"] = s.spawn(connect())
    return await serve_call_audio(s, call, ws)


async def serve_call_audio(s: State, call: dict, ws: web.WebSocketResponse) -> web.WebSocketResponse:
    """Echo the audio until a hangup ends the call, or the socket closes: then the call waits lost_grace_s for a
    new socket and ends lost."""
    async def echo(data: bytes) -> None:
        await asyncio.sleep(LOOPBACK_DELAY_S)
        if not ws.closed:
            try:
                await ws.send_bytes(data)
            except ConnectionError:
                pass

    try:
        async for msg in ws:
            if call["state"] == "ended":
                break
            if msg.type == WSMsgType.BINARY:
                if call["state"] == "connected":
                    s.spawn(echo(msg.data))
            elif msg.type == WSMsgType.TEXT:
                try:
                    frame = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict) and frame.get("type") == "hangup":
                    s.end_call(call, "hangup")
                    break
    finally:
        if call["ws"] is ws and call["state"] != "ended":
            call["ws"] = None

            async def grace() -> None:
                await asyncio.sleep(s.voice["lost_grace_s"])
                if call["ws"] is None:
                    s.end_call(call, "lost")

            call["grace_task"] = s.spawn(grace())
    if task := call.get("close_task"):
        await asyncio.gather(task, return_exceptions=True)
    return ws


# ------------------------------------------------------------ quick question

class AskListener:
    def __init__(self, s: State, ws: web.WebSocketResponse, cid: str) -> None:
        self.s, self.ws, self.cid, self.open = s, ws, cid, True
        self.finished = asyncio.Event()

    async def send(self, data: dict | bytes) -> None:
        if not self.open:
            return
        try:
            if isinstance(data, bytes):
                await self.ws.send_bytes(data)
            else:
                await self.ws.send_json(data)
        except (ConnectionError, RuntimeError):
            self.close()

    def close(self) -> None:
        self.open = False
        self.s.ask_open.discard(self.cid)

    async def delta(self, text: str) -> None:
        await self.send({"type": "reply_text", "text": text})

    async def speak(self) -> None:
        for frame in tone_frames(25):
            await self.send(frame)
            await asyncio.sleep(FRAME_BYTES / 2 / SAMPLE_RATE)

    async def done(self, status: str, message: dict | None) -> None:
        await self.send({"type": "done", "status": status, "message": dict_message(message) if message else None})
        self.close()
        self.finished.set()


async def ask_ws(request: web.Request) -> web.StreamResponse:
    s = S(request)
    if "conversation" in request.query:
        conv = s.conversation(request.query["conversation"])
        s.take_message(conv)
        topic = s.topics[conv["topic_id"]]
    else:
        conv = None
        topic = s.topic(request.query["topic"]) if "topic" in request.query else None  # none: routed
        if topic is not None and topic["parent_id"] is None:
            raise Refusal(400, "bad_request", "the root takes no questions; leave topic out to route it")
    if topic is not None and topic["state"] == "closed":
        raise Refusal(409, "topic_closed", "the topic is closed")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    loop = asyncio.get_running_loop()
    voiced_in, last_voice, first_voice, partial_sent = 0, loop.time(), None, False
    while True:
        t = loop.time()
        if first_voice is not None and t - first_voice >= s.voice["max_speech_s"]:
            break
        if t - last_voice >= ASK_SILENCE_S:
            break
        wait = ASK_SILENCE_S - (t - last_voice)
        if first_voice is not None:
            wait = min(wait, first_voice + s.voice["max_speech_s"] - t)
        try:
            msg = await ws.receive(timeout=max(wait, 0.001))
        except asyncio.TimeoutError:
            continue
        if msg.type == WSMsgType.BINARY:
            if voiced(msg.data):
                voiced_in += 1
                last_voice = loop.time()
                first_voice = first_voice if first_voice is not None else last_voice
                if voiced_in >= ASK_PARTIAL_AFTER and not partial_sent:
                    partial_sent = True
                    await ws.send_json({"type": "partial", "text": s.voice["transcript"].split(" ")[0]})
        elif msg.type == WSMsgType.TEXT:
            try:
                frame = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict) and frame.get("type") == "end":
                break
        else:
            return ws
    if voiced_in == 0 or s.voice["recognition"] == "error":
        await ws.send_json({"type": "ended", "reason": "no_speech" if voiced_in == 0 else "error"})
        await ws.close()
        return ws
    if not partial_sent:
        await ws.send_json({"type": "partial", "text": s.voice["transcript"].split(" ")[0]})
    deadline = loop.time() + ASK_TRANSCRIBE_S
    while (left := deadline - loop.time()) > 0:
        try:
            msg = await ws.receive(timeout=left)
        except asyncio.TimeoutError:
            break
        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
            return ws
    text = s.voice["transcript"]
    routed = None
    if conv is None and topic is None:
        topic, conv, reason = s.route(text)
        routed = {"topic_id": topic["id"], "continued": conv is not None, "reason": reason}
    conv = conv or s.new_conversation(topic["id"], text, "quick")
    if routed is not None:
        routed["conversation_id"] = conv["id"]
        routed = {k: routed[k] for k in ("topic_id", "conversation_id", "continued", "reason")}
    listener = AskListener(s, ws, conv["id"])
    s.ask_open.add(conv["id"])
    msg = user_send(s, conv, text, [], new_id("ask", 8), "ask")
    turn = s.turns.get(conv["id"])
    if turn is not None and turn.listener is None and turn.inputs == [text]:
        turn.listener = listener
    await listener.send({"type": "final", "text": text, "conversation_id": conv["id"], "message_id": msg["id"],
                         "routed": routed})
    if msg["_answer"]["disposition"] == "queued":
        await listener.send({"type": "queued"})
    if turn is None or turn.listener is not listener:  # it joined a turn already running: say nothing more
        await listener.done("silent", None)

    async def reader() -> None:
        try:
            async for _ in ws:
                pass
        finally:
            listener.close()

    reader_task = s.spawn(reader())
    await listener.finished.wait()
    if not ws.closed:
        await ws.close()
    await asyncio.gather(reader_task, return_exceptions=True)
    return ws


# ------------------------------------------------------------ dictation

async def dictate_ws(request: web.Request) -> web.StreamResponse:
    """Speech in, the scripted transcript out (`/_test/voice`), nothing stored. A pause never ends it: only `end`.

    `?dictation=<id>` (2.11) keeps the dictation across sockets: a new socket with the id is sent the words
    shown so far and carries on counting, and its `end` gets the same `final` as an earlier socket's would.
    `received` (2.49) counts the frames taken: first on each socket, every ten, and at the end.
    A `mark` (2.25) puts `[attached: <name>]` after the words heard by then (each name once); `unmark` takes it out.
    """
    s = S(request)
    dictation_id = request.query.get("dictation")
    if dictation_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", dictation_id):
        raise Refusal(400, "invalid", "dictation: 1 to 64 letters, digits, '-' or '_'.")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    if "dictate" not in s.capabilities:
        await ws.send_json({"type": "ended", "reason": "error"})
        await ws.close()
        return ws
    if dictation_id is not None and dictation_id in s.dictations:
        d = s.dictations[dictation_id]
    else:
        d = {"voiced": 0, "shown": 0, "result": None, "marks": [], "taken": 0}
        if dictation_id is not None:
            s.dictations[dictation_id] = d
    words = s.voice["transcript"].split(" ")
    s.dictate_sockets.add(ws)

    async def take() -> None:
        if d["result"] is None:
            d["taken"] += 1
            if d["taken"] % 10 == 0:
                await ws.send_json({"type": "received", "count": d["taken"]})

    try:
        await ws.send_json({"type": "received", "count": d["taken"]})
        if d["shown"] and d["result"] is None:
            await ws.send_json({"type": "partial", "text": " ".join(words[:d["shown"]])})
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                await take()
                if voiced(msg.data) and d["result"] is None:
                    d["voiced"] += 1
                    # One more word every ASK_PARTIAL_AFTER voiced frames, as the whole text so far.
                    if d["voiced"] % ASK_PARTIAL_AFTER == 0 and d["shown"] < len(words) - 1:
                        d["shown"] += 1
                        await ws.send_json({"type": "partial", "text": " ".join(words[:d["shown"]])})
            elif msg.type == WSMsgType.TEXT:
                try:
                    frame = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict) and frame.get("type") == "end":
                    break
                if isinstance(frame, dict) and frame.get("type") in ("mark", "unmark"):
                    await take()
                name = frame.get("name") if isinstance(frame, dict) else None
                if isinstance(name, str) and name.strip() and d["result"] is None:
                    if frame.get("type") == "mark" and name not in [n for _, n in d["marks"]]:
                        d["marks"].append((d["shown"], name))
                    elif frame.get("type") == "unmark":
                        d["marks"] = [m for m in d["marks"] if m[1] != name]
        else:
            return ws  # the client closed the socket (or the test dropped it): nothing to say
        await ws.send_json({"type": "received", "count": d["taken"]})
        if d["result"] is None:
            await asyncio.sleep(s.transcribe_s)  # a test holds the words back with a longer one
            if d["voiced"] == 0:
                d["result"] = {"type": "ended", "reason": "no_speech"}
            elif s.voice["recognition"] == "error":
                d["result"] = {"type": "ended", "reason": "error"}
            else:
                d["result"] = {"type": "final", "text": _with_marks(s.voice["transcript"], d["marks"])}
        await ws.send_json(d["result"])
        await ws.close()
        return ws
    finally:
        s.dictate_sockets.discard(ws)


def _with_marks(transcript: str, marks: list[tuple[int, str]]) -> str:
    """*transcript* with `[attached: <name>]` after the first *n* words for each mark (n, name)."""
    words = transcript.split(" ")
    out: list[str] = []
    for i in range(len(words) + 1):
        out += [f"[attached: {name}]" for n, name in marks if min(n, len(words)) == i]
        if i < len(words):
            out.append(words[i])
    return " ".join(out)


async def t_dictate_drop(request: web.Request) -> web.Response:
    """Close every open `/dictate` socket abruptly (fake only, feature `dictate_drop`), as a lost connection."""
    s = S(request)
    sockets = list(s.dictate_sockets)
    for ws in sockets:
        await ws.close(code=WSCloseCode.GOING_AWAY, message=b"dropped")
    return ok({"dropped": len(sockets)})


# ------------------------------------------------------------ /_test

async def t_reset(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    slots = body.get("process_slots", 8)
    for task in list(s.tasks):
        task.cancel()
    for sock in list(s.sockets):
        await sock.ws.close(code=WSCloseCode.SERVICE_RESTART, message=b"reset")
    s.__init__(process_slots=slots if isinstance(slots, int) and slots > 0 else 8, min_clients=s.min_clients, seq=s.seq)
    return ok({"ok": True})


async def t_script(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    cid = want(body, "conversation_id", str, nullable=True)
    turns = want(body, "turns", list)
    for t in turns:
        if not isinstance(t, dict) or t.get("outcome") not in ("reply", "fail", "silent"):
            raise Refusal(400, "bad_request", "each turn has outcome reply, fail or silent")
    s.scripts[cid] = list(turns)
    return ok({"ok": True})


def some_topic(s: State, body: dict) -> dict:
    if "topic_id" in body:
        return s.topic(body["topic_id"])
    return s.children(s.root_id())[0]


async def t_machine(request: web.Request) -> web.Response:
    """A machine (2.15; on a real server only ``claub.yaml`` makes one): a new top-level topic carrying *name*."""
    s = S(request)
    body = await body_of(request)
    name = want(body, "name", str)
    t = s._topic(want(body, "title", str), s.root_id(), {}, s.now())
    t["machine"] = name
    if body.get("private"):  # 2.42: its topics run only on local models
        t["private"] = True
    s.touch_topics([t])
    return ok(s.topic_json(t))


async def t_turn_status(request: web.Request) -> web.Response:
    """What a local model's running turn waits on (2.42; fake only): a ``turn_status`` frame to every socket."""
    s = S(request)
    body = await body_of(request)
    cid = want(body, "conversation_id", str)
    turn = s.turns.get(cid)
    if turn is not None and turn.state != "running":
        turn = None
    if turn is None:
        raise Refusal(409, "conflict", "no turn runs in that conversation")
    s.ephemeral({"type": "turn_status", "conversation_id": cid, "turn_id": turn.id,
                 "status": body.get("status"), "phase": body.get("phase"), "progress": body.get("progress")})
    return ok({"ok": True})


async def t_route(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    want(body, "topic_id", str, nullable=True)
    want(body, "conversation_id", str, nullable=True)
    s.routes.append({"topic_id": body.get("topic_id"), "conversation_id": body.get("conversation_id"),
                     "reason": body.get("reason") or "scripted", "fail": bool(body.get("fail"))})
    return ok({"ok": True})


async def t_agent_message(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    text = want(body, "text", str)
    role = body.get("role", "agent")
    kind = body.get("kind", "text" if role == "agent" else "note")
    count = body.get("count", 1)
    summary = want(body, "summary", str, optional=True) if role == "agent" else None
    if role not in ("agent", "notice") or not isinstance(count, int) or not 1 <= count <= 5000:
        raise Refusal(400, "bad_request", "role is agent or notice; count 1 to 5000")
    if "conversation_id" in body:
        conv = s.conversation(body["conversation_id"])
    else:
        topic = some_topic(s, body)
        if topic["parent_id"] is None:
            raise Refusal(400, "bad_request", "the root takes no conversations")
        conv = s.new_conversation(topic["id"], text, body.get("origin", "chat"))
    msg = None
    for i in range(1, count + 1):
        msg = s.add_message(conv, role, text if count == 1 else f"{text} {i}", kind=kind, stamp_conv=False,
                            summary=summary)
        s.message_shown(msg)
    s.stamp_conv(conv)
    if (sid := body.get("schedule_id")) and sid in s.schedules:
        sch = s.schedules[sid]
        sch["last_firing"] = {"at": s.now(), "outcome": "fired", "conversation_id": conv["id"]}
        s.touch_schedule(sch)
    return ok({"conversation": s.conversation_json(conv), "message": dict_message(msg)}, 201)


async def t_reminder(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    text = want(body, "text", str)
    step, top = body.get("step", "bubble"), body.get("top_step", "nag")
    if step not in STEPS or top not in STEPS:
        raise Refusal(400, "bad_request", "step and top_step are steps")
    conv = s.conversation(body["conversation_id"]) if "conversation_id" in body else \
        s.new_conversation(some_topic(s, body)["id"], text, "reminder")
    t = s.now()
    r = {"id": new_id("r", 3), "topic_id": conv["topic_id"], "conversation_id": conv["id"], "text": text,
         "reminder": bool(body.get("reminder", True)), "step": step, "top_step": top, "state": "open",
         "snoozed_until": None, "next_escalation_at": None, "created_at": t, "updated_at": t, "outcomes": [], "seq": 0}
    s.reminders[r["id"]] = r
    carrier = s.add_message(conv, "agent", text, reminder_id=r["id"])
    s.touch_reminder(r, "delivered")
    s.reminder_pushed(r, carrier["id"])
    return ok(s.reminder_json(r), 201)


async def t_reminder_step(request: web.Request) -> web.Response:
    s = S(request)
    r = s.reminders.get(request.match_info["id"])
    if r is None:
        raise Refusal(404, "not_found", "no such reminder")
    body = await body_of(request)
    if body.get("step") not in STEPS:
        raise Refusal(400, "bad_request", "step is a step")
    r["step"] = body["step"]
    if r["state"] == "snoozed":
        r["state"], r["snoozed_until"] = "open", None
    s.touch_reminder(r, "escalated")
    carrier = next((m["id"] for m in s.messages.values() if m["reminder_id"] == r["id"]), "")
    s.reminder_pushed(r, carrier)
    return ok(s.reminder_json(r))


async def t_schedule(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    topic = s.topic(want(body, "topic_id", str))
    kind = want(body, "kind", str)
    if kind not in ("once", "cron"):
        raise Refusal(400, "bad_request", "kind is once or cron")
    if "conversation_id" in body:
        s.conversation(body["conversation_id"])
    x = {"id": secrets.token_hex(3), "topic_id": topic["id"], "conversation_id": body.get("conversation_id"),
         "kind": kind, "cron": body.get("cron") if kind == "cron" else None,
         "fire_at": body.get("fire_at") if kind == "once" else None, "next_fire_at": None,
         "prompt": want(body, "prompt", str), "skip_chance": float(body.get("skip_chance", 0)), "state": "active",
         "paused_by": None, "paused_by_topic": None, "last_firing": None, "seq": 0}
    if kind == "cron" and not x["cron"] or kind == "once" and not isinstance(x["fire_at"], (int, float)):
        raise Refusal(400, "bad_request", "a cron schedule needs cron, a once schedule fire_at")
    x["next_fire_at"] = s.next_fire(x)
    s.schedules[x["id"]] = x
    s.touch_schedule(x)
    return ok(s.schedule_json(x), 201)


async def t_call(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    if (running := s.active_call()) is not None:
        raise Refusal(409, "call_in_progress", "a call is already running", {"call": s.call_json(running)})
    rid = body.get("reminder_id")
    if rid is not None and rid not in s.reminders:
        raise Refusal(404, "not_found", f"no reminder {rid}")
    if "conversation_id" in body:
        conv = s.conversation(body["conversation_id"])
    elif rid:
        conv = s.conversations[s.reminders[rid]["conversation_id"]]
    else:
        conv = s.new_conversation(some_topic(s, body)["id"], "Call", "voice")
    return ok({"call": s.call_json(s.begin_call(conv, "incoming", rid))}, 201)


async def t_call_end(request: web.Request) -> web.Response:
    s = S(request)
    call = s.calls.get(request.match_info["id"])
    if call is None or call["state"] == "ended":
        raise Refusal(404, "not_found", "no such call, or it is over")
    s.end_call(call, "hangup" if call["socket"] else "unanswered")
    return ok({"call": s.call_json(call)})


async def t_pushes(request: web.Request) -> web.Response:
    return ok({"pushes": S(request).pushes})


async def t_clock(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    advance = want(body, "advance_s", (int, float))
    if advance < 0:
        raise Refusal(400, "bad_request", "the clock only moves forward")
    s.offset += advance
    s.settle()
    s.release_held()
    return ok({"now": s.now()})


async def t_restart(request: web.Request) -> web.Response:
    """As a restart of Claub: turns stop and their conversations go idle (announced), sockets close,
    presence and calls are forgotten; everything stored stays."""
    s = S(request)
    for turn in list(s.turns.values()):
        if turn.task:
            turn.task.cancel()
    for turn in list(s.turns.values()):
        s.finish(turn)
    for call in list(s.calls.values()):
        s.end_call(call, "error")
    for sock in list(s.sockets):
        await sock.ws.close(code=WSCloseCode.SERVICE_RESTART, message=b"restart")
    s.presence.clear()
    return ok({"ok": True})


def admin(s: State, argv: list[str]) -> tuple[int, str, str]:
    """The topics admin command, as an outside writer (actor `admin`)."""

    def ref(name: str) -> dict:
        found = [t for t in s.topics.values() if name in (t["id"], t["title"])]
        if len(found) != 1:
            raise ValueError(f"no single topic named {name!r}")
        return found[0]

    try:
        if not argv:
            raise ValueError("usage: list | show | set | create | rename | close | reopen | log")
        cmd, args = argv[0], argv[1:]
        if cmd == "list":
            lines = []

            def walk(t: dict, depth: int) -> None:
                lines.append(f"{'  ' * depth}{t['title']} [{t['id']}]{' (closed)' if t['state'] == 'closed' else ''}")
                for c in s.children(t["id"]):
                    walk(c, depth + 1)

            walk(s.root, 0)
            return 0, "\n".join(lines) + "\n", ""
        if cmd == "show" and len(args) == 1:
            return 0, json.dumps(s.topic_json(ref(args[0])), indent=2) + "\n", ""
        if cmd == "set" and len(args) >= 2:
            t = ref(args[0])
            for a in args[1:]:
                key, _, raw = a.partition("=")
                try:
                    value = json.loads(raw) if raw not in ("", "null") else None
                except ValueError:
                    value = raw
                check_settings({key: value}, allow_null=True)
                before = t["settings"].get(key)
                if value is None:
                    t["settings"].pop(key, None)
                else:
                    t["settings"][key] = value
                s.log_topic(t["id"], "admin", "set", key, before, value)
            s.assign_color(t)
            s.touch_topics(s.subtree(t["id"]))
            return 0, "set\n", ""
        if cmd == "create" and len(args) == 2:
            parent = ref(args[0])
            if parent["state"] == "closed":
                raise ValueError("the parent is closed")
            t = s._topic(args[1], parent["id"], {}, s.now())
            s.stamp(t)
            s.log_topic(t["id"], "admin", "create", None, None, args[1])
            return 0, f"{t['id']}\n", ""
        if cmd == "rename" and len(args) == 2:
            t = ref(args[0])
            s.log_topic(t["id"], "admin", "rename", None, t["title"], args[1])
            t["title"] = args[1]
            s.touch_topics(s.subtree(t["id"]))
            return 0, "renamed\n", ""
        if cmd == "close" and len(args) == 1:
            return 0, " ".join(close_topic(s, ref(args[0]), "admin")) + "\n", ""
        if cmd == "reopen" and len(args) == 1:
            return 0, " ".join(reopen_topic(s, ref(args[0]), "admin")) + "\n", ""
        if cmd == "log":
            entries = [e for e in s.topic_log if not args or e["topic_id"] == ref(args[0])["id"]]
            return 0, "".join(f"{e['actor']} {e['action']} {e['key'] or ''}\n" for e in entries[-50:]), ""
        raise ValueError(f"unknown command {' '.join(argv)!r}")
    except (ValueError, Refusal) as e:
        return 1, "", f"{e}\n"


async def t_admin(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    argv = want(body, "argv", list)
    code, out, err = admin(s, [str(a) for a in argv])
    return ok({"exit": code, "stdout": out, "stderr": err})


async def t_capabilities(request: web.Request) -> web.Response:
    """The capabilities the server answers with (fake only), e.g. without `instructions`."""
    s = S(request)
    caps = want(await body_of(request), "capabilities", list)
    if not all(isinstance(c, str) for c in caps):
        raise Refusal(400, "bad_request", "capabilities is a list of names")
    s.capabilities = list(dict.fromkeys(caps))
    return ok({"ok": True})


async def t_background(request: web.Request) -> web.Response:
    """The background tasks a conversation's agent runs (fake only, 2.12): the conversation is stamped."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    tasks = body.get("tasks")
    keys = ("id", "description", "kind", "started_at")
    if not isinstance(tasks, list) or not all(
            isinstance(t, dict) and set(keys) <= set(t) <= {*keys, "detail"} and all(isinstance(t[k], str) for k in keys[:3])
            and isinstance(t["started_at"], (int, float)) and not isinstance(t["started_at"], bool)
            and (t.get("detail") is None or isinstance(t["detail"], str)) for t in tasks):
        raise Refusal(400, "bad_request", "tasks is a list of BackgroundTask")
    # Its whole command or prompt (2.34) goes out as the real server sends it: null when it has none.
    c["background_tasks"] = [{**{k: t[k] for k in keys}, "detail": t.get("detail")} for t in tasks]
    s.stamp_conv(c)
    return ok({"ok": True})


async def t_background_view(request: web.Request) -> web.Response:
    """What a background task shows while it runs (fake only, 2.51)."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    keys = {"status", "items", "running", "output", "lines"}
    if not isinstance(body.get("task_id"), str) or not isinstance(body.get("view"), dict) or set(body["view"]) != keys:
        raise Refusal(400, "bad_request", "task_id is a string and view a BackgroundView")
    s.background_views[c["id"], body["task_id"]] = body["view"]
    return ok({"ok": True})


async def get_background(request: web.Request) -> web.Response:
    """`GET /conversations/{id}/background/{task}` (2.51): what a running task has done so far."""
    s = S(request)
    c = s.conversation(request.match_info["id"])
    task = request.match_info["task"]
    if task not in [t["id"] for t in c["background_tasks"]]:
        raise Refusal(404, "not_found", "That task is not running (any more).")
    return ok(s.background_views.get((c["id"], task))
              or {"status": None, "items": [], "running": [], "output": None, "lines": []})


MAX_PINNED_LINKS = 8


def pinned_links(conv: dict, given: list, now: float) -> list[dict]:
    """A conversation's pinned links from *given* (``PinnedLinkInput``s, the server's checks; 2.13): a url pinned
    before keeps its ``at``, a repeated url counts once."""
    if len(given) > MAX_PINNED_LINKS:
        raise Refusal(400, "bad_request", f"at most {MAX_PINNED_LINKS} pinned links")
    before = {link["url"]: link["at"] for link in conv.get("pinned_links") or []}
    out: list[dict] = []
    for link in given:
        if not isinstance(link, dict) or set(link) != {"url", "title"} or not all(
                isinstance(link[k], str) for k in ("url", "title")):
            raise Refusal(400, "bad_request", "a pinned link is {url, title}")
        url, title = link["url"].strip(), " ".join(link["title"].split())
        if not url.startswith(("http://", "https://")) or len(url) > 2048 or len(title) > 80:
            raise Refusal(400, "bad_request", "a pinned link is an http(s) url with a title of at most 80 characters")
        if all(o["url"] != url for o in out):
            out.append({"url": url, "title": title or url, "at": before.get(url, now)})
    return out


async def t_pinned_links(request: web.Request) -> web.Response:
    """The links a conversation's agent has pinned (fake only, 2.13): the conversation is stamped."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    links = body.get("links")
    if not isinstance(links, list):
        raise Refusal(400, "bad_request", "links is a list of PinnedLinkInput")
    c["pinned_links"] = pinned_links(c, links, s.now())
    s.stamp_conv(c)
    return ok({"ok": True})


async def t_continuation(request: web.Request) -> web.Response:
    """A conversation's pending continuation (fake only, 2.29), as its agent's ``continue_here`` leaves it and its
    firing clears it: the conversation is stamped."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    given = body.get("continuation", "absent")
    if given is not None and not (
            isinstance(given, dict) and set(given) | {"after_restart"} == {"set_at", "due_at", "after_restart"}
            and isinstance(given.get("after_restart", False), bool)
            and all(isinstance(given[k], int | float) and not isinstance(given[k], bool) for k in ("set_at", "due_at"))):
        raise Refusal(400, "bad_request", "continuation is a PendingContinuation or null")
    c["continuation"] = dict(given) if given is not None else None
    s.stamp_conv(c)
    return ok({"ok": True})


async def t_context(request: web.Request) -> web.Response:
    """What a conversation's last turn left (fake only, 2.17): its context reading and model; the conversation is stamped."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    pct, model = body.get("context_pct"), body.get("model")
    if not (pct is None or isinstance(pct, int | float)) or not (model is None or isinstance(model, str)):
        raise Refusal(400, "bad_request", "context_pct is a number or null, model a string or null")
    c["context_pct"], c["model"] = pct, model
    s.stamp_conv(c)
    return ok({"ok": True})


def _secret_state(s, rec: dict) -> dict:
    """The request of a secret record as it is now, expiring a pending one whose time is up."""
    msg = s.messages[rec["message_id"]]
    secret = msg["secret"]
    if secret["state"] == "pending" and s.now() >= secret["expires_at"]:
        msg["secret"] = {**{k: v for k, v in secret.items() if k != "seal"}, "state": "expired"}
        s.stamp(msg)
    return msg["secret"]


# Sealed secrets (2.54; README, "Sealed secrets"). The identity is fixed and public, as the fake's is no secret: a
# client that keeps its local storage across runs of the fake keeps trusting it. `other_identity` in `/_test/secret`
# signs with another one, as a server whose key changed does.
_IDENTITY = ec.derive_private_key(0xC1A0B, ec.SECP256R1())
_OTHER_IDENTITY = ec.derive_private_key(0xC1A0C, ec.SECP256R1())


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64url(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _point(key: ec.EllipticCurvePrivateKey) -> str:
    return _b64url(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def _seal_for(identity: ec.EllipticCurvePrivateKey, private: ec.EllipticCurvePrivateKey,
              sid: str, label: str, reason: str) -> dict:
    key = _point(private)
    text = f"claub-secret-v1\n{sid}\n{label}\n{reason}\n{key}"
    r, s = decode_dss_signature(identity.sign(text.encode(), ec.ECDSA(hashes.SHA256())))
    return {"key": key, "identity": _point(identity), "signature": _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}


def _open_sealed(rec: dict, sid: str, sealed: Any) -> str:
    try:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _unb64url(sealed["key"]))
        info = f"claub-secret-v1\n{sid}\n{_point(rec['private'])}\n{sealed['key']}".encode()
        okm = HKDF(hashes.SHA256(), 44, None, info).derive(rec["private"].exchange(ec.ECDH(), peer))
        padded = AESGCM(okm[:32]).decrypt(okm[32:], _unb64url(sealed["box"]), sid.encode())
        value = padded[:padded.rindex(b"\x80")].decode()
    except (InvalidTag, ValueError, KeyError, TypeError):
        raise Refusal(400, "bad_request", "The value could not be opened: it was not sealed for this request.") from None
    if not value or len(value) > 4096:
        raise Refusal(400, "bad_request", "The value must be 1 to 4096 characters.")
    return value


async def answer_secret(request: web.Request) -> web.Response:
    """`POST /secrets/{id}` (2.18, sealed since 2.54): the user's answer; without `sealed` it is a skip."""
    s = S(request)
    body = await body_of(request)
    if "value" not in body:
        raise Refusal(400, "bad_request", "value is required (null skips the request)")
    if body["value"] is not None:
        raise Refusal(400, "sealing_required", "This version sends passwords unencrypted. Update or reload the app.")
    rec = s.secrets.get(request.match_info["id"])
    if rec is None:
        raise Refusal(404, "not_found", "There is no such secret request.")
    secret = _secret_state(s, rec)
    if secret["state"] != "pending":
        raise Refusal(409, "secret_closed", "This request is no longer waiting for an answer.",
                      {"state": secret["state"]})
    sealed = body.get("sealed")
    value = None if sealed is None else _open_sealed(rec, request.match_info["id"], sealed)
    msg = s.messages[rec["message_id"]]
    secret = {k: v for k, v in secret.items() if k != "seal"}
    msg["secret"] = {**secret, "state": "provided" if value is not None else "skipped"}
    rec["value"] = value
    s.stamp(msg)
    return ok({"secret": msg["secret"]})


async def t_secret(request: web.Request) -> web.Response:
    """The conversation's agent asks for a secret (fake only, 2.18): a `secret` notice, pending."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    label, reason, timeout = body.get("label"), body.get("reason", ""), body.get("timeout_s", 600)
    if not isinstance(label, str) or not label or not isinstance(reason, str) or not isinstance(timeout, int | float):
        raise Refusal(400, "bad_request", "label and reason are strings, timeout_s a number")
    sid = f"sec_{len(s.secrets) + 1}"
    msg = s.add_message(c, "notice", f"🔒 Asks for: {label}", kind="secret")
    private = ec.generate_private_key(ec.SECP256R1())
    identity = _OTHER_IDENTITY if body.get("other_identity") else _IDENTITY
    msg["secret"] = {"id": sid, "label": label, "reason": reason, "state": "pending",
                     "expires_at": s.now() + float(timeout), "seal": _seal_for(identity, private, sid, label, reason)}
    s.stamp(msg)
    s.secrets[sid] = {"message_id": msg["id"], "value": None, "private": private}
    return ok({"secret": msg["secret"], "message_id": msg["id"], "value": None})


SUBAGENT_STATUSES = ("running", "completed", "failed", "stopped", "interrupted")
SUBAGENT_WORDS = {"running": "running", "completed": "finished", "failed": "failed", "stopped": "stopped",
                  "interrupted": "was interrupted by a restart"}


def _subagent_text(card: dict) -> str:
    model = f" ({card['model']})" if card.get("model") else ""
    return f"Subagent “{card['description']}”{model} {SUBAGENT_WORDS[card['status']]}"


def _subagent_said(s, sid: str, role: str, text: str) -> dict:
    s.order += 1
    return {"id": f"m_{s.order}", "order": s.order, "conversation_id": sid, "turn_id": None, "role": role,
            "kind": "text", "text": text, "activity": None, "attachments": [], "reminder_id": None, "client_id": None,
            "steered": False, "source": None, "at": s.now(), "seq": s.seq, "summary": None, "secret": None,
            "subagent": None}


def _subagent_update(s, rec: dict, body: dict) -> dict:
    msg = s.messages[rec["message_id"]]
    card = dict(msg["subagent"])
    status = body.get("status", card["status"])
    if status not in SUBAGENT_STATUSES:
        raise Refusal(400, "bad_request", f"status is one of {', '.join(SUBAGENT_STATUSES)}")
    reply = body.get("reply")
    if reply is not None and (not isinstance(reply, str) or not reply):
        raise Refusal(400, "bad_request", "reply is a nonempty string")
    if reply is not None:
        rec["transcript"].append(_subagent_said(s, card["id"], "agent", reply))
        card["summary"] = next((ln.strip() for ln in reply.splitlines() if ln.strip()), None)
    card["status"] = status
    card["ended_at"] = None if status == "running" else s.now()
    msg["subagent"], msg["text"] = card, _subagent_text(card)
    s.stamp(msg)
    c = s.conversations[rec["parent"]]
    tasks = [t for t in (c.get("background_tasks") or []) if t["id"] != card["id"]]
    if status == "running":
        tasks.append({"id": card["id"], "description": card["description"], "kind": "subagent",
                      "started_at": card["started_at"], "detail": rec["prompt"]})
    c["background_tasks"] = tasks
    s.stamp(c)
    return card


async def t_subagent(request: web.Request) -> web.Response:
    """The conversation's agent starts a subagent (fake only, 2.35): a `subagent` notice whose card runs, its
    prompt as the transcript's first message. `status` and `reply` set where it is at once (see
    `/_test/subagent/{id}`)."""
    s = S(request)
    body = await body_of(request)
    c = s.conversation(body.get("conversation_id"))
    description, prompt, model = body.get("description"), body.get("prompt"), body.get("model")
    if not isinstance(description, str) or not description or not isinstance(prompt, str) or not prompt \
            or (model is not None and not isinstance(model, str)):
        raise Refusal(400, "bad_request", "description and prompt are nonempty strings; model a string or null")
    sid = new_id("c")
    card = {"id": sid, "description": description, "model": model, "status": "running",
            "started_at": s.now(), "ended_at": None, "summary": None}
    msg = s.add_message(c, "notice", _subagent_text(card), kind="subagent")
    msg["subagent"] = card
    rec = s.subagents[sid] = {"parent": c["id"], "message_id": msg["id"], "prompt": prompt,
                              "transcript": [_subagent_said(s, sid, "user", prompt)]}
    card = _subagent_update(s, rec, body)
    return ok({"subagent": card, "message_id": msg["id"]})


async def t_subagent_update(request: web.Request) -> web.Response:
    """A subagent's card moves on (fake only, 2.35): `status`, and `reply` adds its reply to the transcript."""
    s = S(request)
    rec = s.subagents.get(request.match_info["id"])
    if rec is None:
        raise Refusal(404, "not_found", "no such subagent")
    return ok({"subagent": _subagent_update(s, rec, await body_of(request))})


async def list_subagents(request: web.Request) -> web.Response:
    """`GET /conversations/{id}/subagents` (2.35)."""
    s = S(request)
    c = s.conversation(request.match_info["id"])
    cards = [s.messages[r["message_id"]]["subagent"] for r in s.subagents.values()
             if r["parent"] == c["id"] and r["message_id"] in s.messages]
    return ok({"subagents": sorted(cards, key=lambda card: card["started_at"])})


async def get_subagent(request: web.Request) -> web.Response:
    """`GET /conversations/{id}/subagents/{subagent}` (2.35): its card and transcript."""
    s = S(request)
    c = s.conversation(request.match_info["id"])
    rec = s.subagents.get(request.match_info["subagent"])
    if rec is None or rec["parent"] != c["id"] or rec["message_id"] not in s.messages:
        raise Refusal(404, "not_found", "That subagent is not there (any more).")
    return ok({"subagent": s.messages[rec["message_id"]]["subagent"], "messages": rec["transcript"]})


async def t_secret_get(request: web.Request) -> web.Response:
    """A secret request as it is now, with the value the user gave (fake only)."""
    s = S(request)
    rec = s.secrets.get(request.match_info["id"])
    if rec is None:
        raise Refusal(404, "not_found", "no such secret request")
    return ok({"secret": _secret_state(s, rec), "message_id": rec["message_id"], "value": rec["value"]})


async def t_usage(request: web.Request) -> web.Response:
    """The subscription usage the server holds (fake only): a `usage` frame to every socket."""
    s = S(request)
    body = await body_of(request)
    windows = {}
    for name in ("five_hour", "seven_day"):
        w = body.get(name)
        if w is not None:
            if not (isinstance(w, dict) and all(isinstance(w.get(k), (int, float)) and not isinstance(w.get(k), bool)
                                                for k in ("utilization", "resets_at"))):
                raise Refusal(400, "bad_request", f"{name} is a UsageWindow or null")
            w = {"utilization": w["utilization"], "resets_at": w["resets_at"]}
        windows[name] = w
    if windows["five_hour"] is None and windows["seven_day"] is None:
        s.usage = None
    else:
        s.usage = {"type": "usage", **windows, "observed_at": s.now()}
        providers = body.get("providers")
        if providers is not None:
            if not isinstance(providers, dict):
                raise Refusal(400, "bad_request", "providers is an object of ProviderUsage")
            s.usage["providers"] = providers
        s.ephemeral(s.usage)
    return ok({"ok": True})


async def t_features(request: web.Request) -> web.Response:
    return ok({"features": list(FEATURES)})


async def t_voice(request: web.Request) -> web.Response:
    s = S(request)
    body = await body_of(request)
    if "transcribe_s" in body:  # a test holds a dictation's words back; not part of the reported state
        s.transcribe_s = float(want(body, "transcribe_s", (int, float)))
    for key in ("connect_delay_s", "max_speech_s", "lost_grace_s"):
        if key in body:
            s.voice[key] = float(want(body, key, (int, float)))
    if "fail_calls" in body:
        s.voice["fail_calls"] = want(body, "fail_calls", bool)
    if "recognition" in body:
        if body["recognition"] not in ("ok", "error"):
            raise Refusal(400, "bad_request", "recognition is ok or error")
        s.voice["recognition"] = body["recognition"]
    if "transcript" in body:
        s.voice["transcript"] = want(body, "transcript", str)
    return ok(dict(s.voice))


async def t_log(request: web.Request) -> web.Response:
    lines = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in S(request).log)
    return web.Response(text=lines, content_type="application/x-ndjson")


# ------------------------------------------------------------ the app

async def on_cleanup(app: web.Application) -> None:
    tasks = list(app[STATE].tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


FAKE_MODELS = [
    {"value": "opus", "label": "Opus 5.5 — For complex work and everyday tasks", "backend": "claude"},
    {"value": "sonnet", "label": "Sonnet 5 — Efficient for routine tasks", "backend": "claude"},
    {"value": "haiku", "label": "Haiku 4.5 — Fastest for quick answers", "backend": "claude"},
    {"value": "gemini-4-neon", "label": "Gemini 4 Neon", "backend": "agy"},
    {"value": "gemini-4-carbon", "label": "Gemini 4 Carbon", "backend": "agy"},
    {"value": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "backend": "agy"},
    {"value": "agy/claude-opus-5-5", "label": "Claude Opus 5.5 (agy)", "backend": "agy"},
    # 2.42: the instance's own model server.
    {"value": "local/qwen4-35b-a3b-iq4xs-108k", "label": "Qwen4 35B-A3B", "backend": "local"},
    {"value": "local/qwen3.8-27b-q6-mixed-108k", "label": "Qwen3.8 27B", "backend": "local"},
]


async def list_models(req: web.Request) -> web.Response:
    """The fake catalog, the settings' ``pinned_models`` first and marked (2.24)."""
    pins = S(req).settings["pinned_models"]
    rank = {v: i for i, v in enumerate(pins)}
    first = sorted((m for m in FAKE_MODELS if m["value"] in rank), key=lambda m: rank[m["value"]])
    rest = [m for m in FAKE_MODELS if m["value"] not in rank]
    return web.json_response({"models": [{**m, "pinned": True} for m in first] + [{**m, "pinned": False} for m in rest]})


def make_app(token: str, min_clients: dict[str, int] | None = None) -> web.Application:
    app = web.Application(middlewares=[middleware], client_max_size=LIMITS["upload_bytes"] + 1024 * 1024)
    app[TOKEN] = token
    app[MIN_CLIENTS] = dict(min_clients or {})
    app[STATE] = State(min_clients=app[MIN_CLIENTS])
    a = API
    app.add_routes([
        web.get(f"{a}/sync", get_sync), web.get(f"{a}/changes", get_changes), web.get(f"{a}/events", events_ws),
        web.get(f"{a}/topics", get_topics), web.post(f"{a}/topics", create_topic),
        web.get(f"{a}/topics/{{id}}", get_topic), web.patch(f"{a}/topics/{{id}}", patch_topic),
        web.delete(f"{a}/topics/{{id}}", delete_topic), web.post(f"{a}/topics/{{id}}/move", move_topic),
        web.post(f"{a}/topics/{{id}}/close", post_close_topic), web.post(f"{a}/topics/{{id}}/reopen", post_reopen_topic),
        web.post(f"{a}/topics/{{id}}/prepare", post_prepare_topic),
        web.get(f"{a}/topics/{{id}}/avatar", get_avatar), web.get(f"{a}/topics/{{id}}/log", get_topic_log),
        web.get(f"{a}/topics/{{id}}/instructions", get_instructions),
        web.put(f"{a}/topics/{{id}}/instructions", put_instructions),
        web.get(f"{a}/conversations", list_conversations), web.post(f"{a}/conversations", create_conversation),
        web.post(f"{a}/route", route_message), web.post("/_test/route", t_route), web.post("/_test/machine", t_machine),
        web.post("/_test/turn_status", t_turn_status),
        web.get(f"{a}/conversations/{{id}}", get_conversation),
        web.patch(f"{a}/conversations/{{id}}", patch_conversation),
        web.post(f"{a}/conversations/{{id}}/move", move_conversation),
        web.post(f"{a}/conversations/{{id}}/promote", promote_conversation),
        web.post(f"{a}/conversations/{{id}}/trash", trash_conversation),
        web.post(f"{a}/conversations/{{id}}/restore", restore_conversation),
        web.post(f"{a}/conversations/{{id}}/interrupt", interrupt_conversation),
        web.post(f"{a}/conversations/{{id}}/send-now", send_now_conversation),
        web.post(f"{a}/conversations/{{id}}/clear", clear_conversation),
        web.post(f"{a}/conversations/{{id}}/compact", compact_conversation),
        web.post(f"{a}/conversations/{{id}}/read", read_conversation),
        web.post(f"{a}/conversations/{{id}}/unread", unread_conversation),
        web.get(f"{a}/conversations/{{id}}/background/{{task}}", get_background),
        web.get(f"{a}/conversations/{{id}}/subagents", list_subagents),
        web.get(f"{a}/conversations/{{id}}/subagents/{{subagent}}", get_subagent),
        web.get(f"{a}/conversations/{{id}}/messages", get_messages),
        web.post(f"{a}/conversations/{{id}}/messages", post_message),
        web.get(f"{a}/embeds", get_embeds),
        web.put(f"{a}/embeds/{{name}}/conversations/{{key}}", put_embed_conversation),
        web.post(f"{a}/embeds/{{name}}/conversations/{{key}}/messages", post_embed_message),
        web.post(f"{a}/uploads", upload), web.get(f"{a}/attachments/{{id}}", get_attachment),
        web.get(f"{a}/messages/{{id}}/speech", get_speech),
        web.get(f"{a}/search", search),
        web.get(f"{a}/icons", icons),
        web.get(f"{a}/pages/{{id}}", get_page),
        web.get(f"{a}/reminders", list_reminders), web.post(f"{a}/reminders/{{id}}/actions", reminder_action),
        web.get(f"{a}/schedules", list_schedules), web.post(f"{a}/schedules/{{id}}/pause", pause_schedule),
        web.post(f"{a}/schedules/{{id}}/resume", resume_schedule), web.delete(f"{a}/schedules/{{id}}", delete_schedule),
        web.get(f"{a}/pins", get_pins), web.put(f"{a}/pins", put_pins), web.post(f"{a}/pins", post_pin),
        web.delete(f"{a}/pins/{{kind}}/{{id}}", delete_pin),
        web.get(f"{a}/settings", get_settings), web.patch(f"{a}/settings", patch_settings),
        web.get(f"{a}/status", get_status),
        web.get(f"{a}/models", list_models),
        web.get(f"{a}/devices", list_devices), web.put(f"{a}/devices/{{id}}", put_device),
        web.delete(f"{a}/devices/{{id}}", delete_device), web.get(f"{a}/push/webpush-key", webpush_key),
        web.get(f"{a}/android/releases", android_releases),
        web.get(f"{a}/android/release", android_release), web.put(f"{a}/android/release", publish_android_release),
        web.get(f"{a}/android/release/apk", android_apk),
        web.post(f"{a}/calls", start_call), web.get(f"{a}/calls/current", current_call),
        web.post(f"{a}/calls/{{id}}/decline", decline_call), web.get(f"{a}/calls/{{id}}/audio", call_audio_ws),
        web.get(f"{a}/ask", ask_ws),
        web.get(f"{a}/dictate", dictate_ws),
        web.post("/_test/reset", t_reset), web.post("/_test/script", t_script),
        web.post("/_test/agent_message", t_agent_message), web.post("/_test/reminder", t_reminder),
        web.post("/_test/reminder/{id}/step", t_reminder_step), web.post("/_test/schedule", t_schedule),
        web.post("/_test/call", t_call), web.post("/_test/call/{id}/end", t_call_end),
        web.get("/_test/pushes", t_pushes), web.post("/_test/clock", t_clock), web.post("/_test/restart", t_restart),
        web.post("/_test/admin", t_admin), web.get("/_test/features", t_features),
        web.post("/_test/capabilities", t_capabilities), web.post("/_test/usage", t_usage),
        web.post("/_test/background", t_background), web.post("/_test/background_view", t_background_view), web.post("/_test/pinned_links", t_pinned_links),
        web.post("/_test/continuation", t_continuation),
        web.post("/_test/context", t_context),
        web.post(f"{a}/secrets/{{id}}", answer_secret),
        web.post("/_test/secret", t_secret), web.get("/_test/secret/{id}", t_secret_get),
        web.post("/_test/subagent", t_subagent), web.post("/_test/subagent/{id}", t_subagent_update),
        web.post("/_test/voice", t_voice),
        web.get("/_test/log", t_log), web.post("/_test/dictate/drop", t_dictate_drop),
    ])
    app.on_cleanup.append(on_cleanup)
    return app


def parse_min_client(value: str) -> tuple[str, int]:
    name, _, build = value.partition("/")
    if not name or not build.isdigit():
        raise argparse.ArgumentTypeError("NAME/BUILD, for example android/12")
    return name, int(build)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1", help="bind address; the emulator reaches 127.0.0.1 as 10.0.2.2")
    parser.add_argument("--port", type=int, default=9421)
    parser.add_argument("--token", default="dev-token")
    parser.add_argument("--min-client", type=parse_min_client, action="append", default=None, metavar="NAME/BUILD",
                        help="oldest client build served (426 below it); repeatable; default conformance/1")
    args = parser.parse_args()
    mins = dict(args.min_client) if args.min_client else {"conformance": 1}
    web.run_app(make_app(args.token, mins), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
