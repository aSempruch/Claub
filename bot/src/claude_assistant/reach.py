"""Reaching Alan: reminders, steps, reach settings, and the escalation rules.

A reminder is delivered at a step (``quiet < bubble < nag < call``) and, if it
is a reminder rather than a one-off message, climbs towards its ``top_step``
until Alan acts on it. How loud it may get is capped by its topic's resolved
``ceiling`` setting (the instance's ``default_ceiling``, ``nag``, when no topic
up the chain sets one), and lowered further inside quiet hours. A reminder
belongs to its conversation's topic. ``due`` and
``schedule_next`` are the rules; they are pure (they take ``now`` and do no
I/O) so the engine that drives them (reach_engine) can be tested by the clock.

State lives in the instance store (``data/claub.sqlite3``), never in
claub.yaml: Alan changes it from the phone.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import time
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import IntEnum
from zoneinfo import ZoneInfo

from claude_assistant.config import VALID_EFFORT_LEVELS
from claude_assistant.model_catalog import DEFAULT_PINNED_MODELS
from claude_assistant.store import Store

log = logging.getLogger(__name__)

STATES = ("open", "snoozed", "done", "skipped", "replied")
OPEN_STATES = ("open", "snoozed")
EVENTS = (
    "delivered", "seen", "escalated", "snoozed", "declined", "ignored",
    "done", "skipped", "replied", "unanswered",
)
# A call that goes unanswered is retried once, then the reminder stays at its step.
CALL_ATTEMPTS = 2


class Step(IntEnum):
    QUIET = 0
    BUBBLE = 1
    NAG = 2
    CALL = 3

    @classmethod
    def parse(cls, s: str) -> Step:
        try:
            return cls[s.upper()]
        except (KeyError, AttributeError):
            raise ValueError(f"unknown step {s!r}") from None

    @property
    def label(self) -> str:
        return self.name.lower()


@dataclass
class Outcome:
    at: float
    event: str
    step: Step

    def __post_init__(self) -> None:
        if self.event not in EVENTS:
            raise ValueError(f"unknown outcome event {self.event!r}")

    def to_json(self) -> dict:
        return {"at": self.at, "event": self.event, "step": self.step.label}

    @classmethod
    def from_json(cls, d: dict) -> Outcome:
        return cls(at=d["at"], event=d["event"], step=Step.parse(d["step"]))


@dataclass
class Reminder:
    id: str
    agent: str
    conversation_id: str
    text: str
    reminder: bool
    step: Step
    top_step: Step
    state: str
    snoozed_until: float | None
    next_escalation_at: float | None
    created_at: float
    updated_at: float
    outcomes: list[Outcome] = field(default_factory=list)
    # Not on the wire: the engine's own bookkeeping.
    call_attempts: int = 0
    last_delivered_step: Step | None = None
    # Its topic and its latest stamp (schema 3).
    topic_id: str | None = field(default=None, compare=False)
    seq: int = field(default=0, compare=False)
    # Its topic's resolved ``ceiling`` when it was read from the store (None for one made by hand: the rules
    # then go by the settings' ``default_ceiling``).
    ceiling: Step | None = field(default=None, compare=False)

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "agent": self.agent,
            "conversation_id": self.conversation_id,
            "text": self.text,
            "reminder": self.reminder,
            "step": self.step.label,
            "top_step": self.top_step.label,
            "state": self.state,
            "snoozed_until": self.snoozed_until,
            "next_escalation_at": self.next_escalation_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "outcomes": [o.to_json() for o in self.outcomes],
        }


_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _minutes(hhmm: str) -> int:
    m = _HHMM.match(hhmm) if isinstance(hhmm, str) else None
    if not m:
        raise ValueError(f"bad time {hhmm!r}, expected HH:MM")
    return int(m.group(1)) * 60 + int(m.group(2))


@dataclass(frozen=True)
class QuietHours:
    """Reach's quiet hours, set from the phone. Not quiet_hours.QuietHours, which gates schedules."""

    start: str  # "HH:MM"
    end: str  # "HH:MM"; below start, the window wraps past midnight
    ceiling: Step
    timezone: str | None = None  # IANA zone whose clock the hours are on; None is local time

    def __post_init__(self) -> None:
        _minutes(self.start)
        _minutes(self.end)
        if self.timezone is not None:
            ZoneInfo(self.timezone)  # raises for an unknown zone

    def contains(self, when: datetime) -> bool:
        clock = when.astimezone(ZoneInfo(self.timezone) if self.timezone else None)
        t, start, end = clock.hour * 60 + clock.minute, _minutes(self.start), _minutes(self.end)
        if start <= end:
            return start <= t < end
        return t >= start or t < end

    def to_json(self) -> dict:
        return {"start": self.start, "end": self.end, "ceiling": self.ceiling.label, "timezone": self.timezone}

    @classmethod
    def from_json(cls, d: dict) -> QuietHours:
        try:
            return cls(start=d["start"], end=d["end"], ceiling=Step.parse(d["ceiling"]), timezone=d.get("timezone"))
        except (KeyError, TypeError) as e:
            raise ValueError(f"bad quiet_hours {d!r}") from e


@dataclass(frozen=True)
class Escalation:
    bubble_to_nag_s: int = 3600
    nag_to_call_s: int = 3600
    nag_repeat_s: int = 1800
    snooze_s: int = 1800
    ring_s: int = 45

    def to_json(self) -> dict:
        return asdict(self)

    def merged(self, patch: dict) -> Escalation:
        """Per-key merge; ``None`` restores a key's default. Unknown keys are ignored."""
        known = {f.name: f.default for f in fields(self)}
        changes = {}
        for key, value in patch.items():
            if key not in known:
                continue
            if value is None:
                value = known[key]
            # JSON clients may send 3600.0 for 3600.
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"escalation.{key} must be a positive integer, got {value!r}")
            changes[key] = value
        return replace(self, **changes)


@dataclass
class Settings:
    quiet_hours: QuietHours | None = None
    escalation: Escalation = field(default_factory=Escalation)
    # The ceiling a topic has when nothing up its chain sets one (protocol v2's ``Settings.default_ceiling``).
    default_ceiling: Step = Step.NAG
    # The models every picker shows first, the rest behind "More" (protocol 2.24's ``Settings.pinned_models``).
    pinned_models: tuple[str, ...] = DEFAULT_PINNED_MODELS
    # Default effort level per model id (protocol 2.27's ``Settings.model_efforts``).
    model_efforts: dict[str, str] = field(default_factory=dict)
    # Home's tabs in Alan's order, as tab ids ("agents", a machine's name), the same on every client
    # (protocol 2.45's ``Settings.tab_order``); a tab not in it goes after the ones that are.
    tab_order: tuple[str, ...] = ()

    def to_json(self) -> dict:
        """As the settings row keeps them."""
        return {
            "quiet_hours": self.quiet_hours.to_json() if self.quiet_hours else None,
            "escalation": self.escalation.to_json(),
            "default_ceiling": self.default_ceiling.label,
            "pinned_models": list(self.pinned_models),
            "model_efforts": dict(self.model_efforts),
            "tab_order": list(self.tab_order),
        }

    @classmethod
    def from_json(cls, d: dict) -> Settings:
        return cls().merged(d)

    def merged(self, patch: dict) -> Settings:
        """Apply ``PATCH /settings``: top-level keys replace; ``escalation`` merges per key.

        Unknown keys are ignored, as the protocol requires. Raises
        ``ValueError`` for a bad value, leaving ``self`` untouched.
        """
        out = replace(self, model_efforts=dict(self.model_efforts))
        if "quiet_hours" in patch:
            qh = patch["quiet_hours"]
            if qh is not None and not isinstance(qh, dict):
                raise ValueError(f"quiet_hours must be an object or null, got {qh!r}")
            out.quiet_hours = QuietHours.from_json(qh) if qh is not None else None
        if "escalation" in patch:
            if not isinstance(patch["escalation"], dict):
                raise ValueError(f"escalation must be an object, got {patch['escalation']!r}")
            out.escalation = self.escalation.merged(patch["escalation"])
        if "default_ceiling" in patch:
            out.default_ceiling = Step.parse(patch["default_ceiling"])
        if "pinned_models" in patch:
            out.pinned_models = _pinned_models(patch["pinned_models"])
        if "model_efforts" in patch:
            out.model_efforts = _merge_model_efforts(self.model_efforts, patch["model_efforts"])
        if "tab_order" in patch:
            out.tab_order = _tab_order(patch["tab_order"])
        return out


MAX_PINNED_MODELS = 20
MAX_MODEL_EFFORTS = 50
MAX_TABS = 50


def _merge_model_efforts(current: dict[str, str], value: object) -> dict[str, str]:
    """``model_efforts`` from a patch: merged per model id; a null value removes that model's default."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"model_efforts must be an object, got {value!r}")
    merged = dict(current)
    for key, level in value.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise ValueError(f"model_efforts keys must be model names, got {key!r}")
        name = key.strip()
        if level is None:
            merged.pop(name, None)
        elif isinstance(level, str) and level in VALID_EFFORT_LEVELS:
            merged[name] = level
        else:
            valid = ", ".join(sorted(VALID_EFFORT_LEVELS))
            raise ValueError(f"model_efforts[{name!r}] must be one of {valid}, or null, got {level!r}")
    if len(merged) > MAX_MODEL_EFFORTS:
        raise ValueError(f"model_efforts takes at most {MAX_MODEL_EFFORTS} models")
    return merged


def _pinned_models(value: object) -> tuple[str, ...]:
    """``pinned_models`` from a patch: model ids in order, duplicates dropped; null restores the default."""
    if value is None:
        return DEFAULT_PINNED_MODELS
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and len(v) <= 200 for v in value):
        raise ValueError(f"pinned_models must be a list of model names or null, got {value!r}")
    out = tuple(dict.fromkeys(v.strip() for v in value))
    if len(out) > MAX_PINNED_MODELS:
        raise ValueError(f"pinned_models takes at most {MAX_PINNED_MODELS} models")
    return out


def _tab_order(value: object) -> tuple[str, ...]:
    """``tab_order`` from a patch: tab ids in order, duplicates dropped; null clears it (the default order)."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() and len(v) <= 200 for v in value):
        raise ValueError(f"tab_order must be a list of tab ids or null, got {value!r}")
    out = tuple(dict.fromkeys(v.strip() for v in value))
    if len(out) > MAX_TABS:
        raise ValueError(f"tab_order takes at most {MAX_TABS} tabs")
    return out


# --- The rules ---


def lowered(ceiling: Step, settings: Settings, now: datetime) -> Step:
    """A topic's *ceiling* as it holds at ``now``: lowered to the quiet hours' inside them."""
    qh = settings.quiet_hours
    if qh is not None and qh.contains(now):
        ceiling = min(ceiling, qh.ceiling)
    return ceiling


def _ceiling_at(settings: Settings, reminder: Reminder, now: float) -> Step:
    """The loudest step *reminder* may be shown at now: its topic's ceiling, lowered in quiet hours."""
    ceiling = reminder.ceiling if reminder.ceiling is not None else settings.default_ceiling
    return lowered(ceiling, settings, datetime.fromtimestamp(now, timezone.utc))


def due(reminder: Reminder, settings: Settings, now: float) -> Step | None:
    """The step to deliver ``reminder`` at now, or None when nothing is due.

    Nothing is ever due above the effective ceiling. A delivery that would be
    louder waits (``None``) rather than going out quieter, except a snooze
    ending, which re-delivers once at up to the ceiling so the reminder
    resurfaces. So a reminder held by quiet hours stays where it is and
    resumes at the hours' end. A reminder at call rings at most
    ``CALL_ATTEMPTS`` times in all; once they are used, a snooze ending
    re-delivers it as a nag.
    """
    if not reminder.reminder or reminder.state not in OPEN_STATES:
        return None
    ceiling = _ceiling_at(settings, reminder, now)
    step = reminder.step

    if reminder.state == "snoozed":
        if reminder.snoozed_until is None or now < reminder.snoozed_until:
            return None
        if step == Step.CALL and reminder.call_attempts >= CALL_ATTEMPTS:
            # Its calls are used up (a decline is a snooze, so this ends ring-decline loops).
            return min(Step.NAG, ceiling)
        return min(step, ceiling)

    if reminder.next_escalation_at is None or now < reminder.next_escalation_at:
        return None
    if step == Step.CALL:
        # The retry of an unanswered call; after it, no more calls.
        if reminder.call_attempts < CALL_ATTEMPTS and ceiling >= Step.CALL:
            return Step.CALL
        return None
    target = min(Step(step + 1), reminder.top_step, ceiling)
    if target > step:
        return target
    if step == Step.NAG and ceiling >= Step.NAG:
        return Step.NAG  # nag is as high as it goes: repeat it
    return None


def schedule_next(reminder: Reminder, settings: Settings, now: float) -> None:
    """Set ``next_escalation_at`` from the delay of the reminder's current step.

    Only open reminders that can still change get a time: a snoozed one waits
    on ``snoozed_until``, and a closed one or a one-off message never escalates.
    A quiet reminder climbs on the first rung's delay (``bubble_to_nag_s``).
    At nag, the call delay applies only while a call is allowed now; otherwise
    nag repeats, and a repeat time is also when a cap that lifted gets noticed.
    """
    esc = settings.escalation
    delay: int | None = None
    if reminder.reminder and reminder.state == "open":
        step, top = reminder.step, reminder.top_step
        if step in (Step.QUIET, Step.BUBBLE):
            delay = esc.bubble_to_nag_s if top > step else None
        elif step == Step.NAG:
            can_call = top > Step.NAG and _ceiling_at(settings, reminder, now) >= Step.CALL
            delay = esc.nag_to_call_s if can_call else esc.nag_repeat_s
        elif reminder.call_attempts < CALL_ATTEMPTS:
            delay = esc.nag_repeat_s
    reminder.next_escalation_at = now + delay if delay is not None else None


# --- The store ---

_COLUMNS = (
    "id, topic_id, conversation_id, text, reminder, step, top_step, state, snoozed_until,"
    " next_escalation_at, created_at, updated_at, outcomes, call_attempts, last_delivered_step"
)


class ReachStore:
    """Reminders and reach settings, in the instance store (``data/claub.sqlite3``).

    A reminder belongs to a core conversation and to that conversation's
    topic (it follows the conversation when it is moved);
    ``Reminder.agent`` is the agent that topic's conversations run as, and
    ``Reminder.ceiling`` the topic's resolved ``ceiling`` setting.

    """

    SETTINGS_KEY = "reach"

    def __init__(self, store: Store) -> None:
        self.store = store
        self._db = store.db

    def close(self) -> None:
        """Nothing to close: the store owns the connection."""

    # --- Agents and topics ---

    def _topic(self, agent: str) -> str:
        return self.store.topics.id_of(agent)

    def _agent(self, topic_id: str) -> str:
        return self.store.topics.agent_of(topic_id) or topic_id

    def _topic_of(self, r: Reminder) -> str:
        """The topic *r* belongs to: its conversation's."""
        conversation = self.store.conversations.get(r.conversation_id)
        return conversation.topic_id if conversation is not None else (r.topic_id or self._topic(r.agent))

    def ceiling(self, topic_id: str, default: Step | None = None) -> Step:
        """The topic's resolved ``ceiling``: its own or the nearest ancestor's, else the instance default."""
        if default is None:
            default = self._default_ceiling()
        try:
            value = self.store.topics.resolve_sourced(topic_id, {"ceiling": default.label})["ceiling"].value
            return Step.parse(value)
        except (KeyError, ValueError):
            return default

    def _default_ceiling(self) -> Step:
        row = self._db.one("SELECT value FROM settings WHERE key = ?", (self.SETTINGS_KEY,))
        try:
            return Step.parse(json.loads(row["value"]).get("default_ceiling", "nag")) if row else Step.NAG
        except ValueError:
            return Step.NAG

    def _row(self, r: Reminder) -> tuple:
        topic_id = self._topic_of(r)
        priv = self._db.privacy.is_private_topic(topic_id)
        return (
            r.id, topic_id, r.conversation_id, self._db.privacy.encrypt(priv, r.text), int(r.reminder), r.step.label,
            r.top_step.label, r.state, r.snoozed_until, r.next_escalation_at, r.created_at, r.updated_at,
            json.dumps([o.to_json() for o in r.outcomes]), r.call_attempts,
            r.last_delivered_step.label if r.last_delivered_step is not None else None,
        )

    def _reminder(self, row: sqlite3.Row) -> Reminder:
        last = row["last_delivered_step"]
        return Reminder(
            id=row["id"], agent=self._agent(row["topic_id"]), conversation_id=row["conversation_id"],
            text=self._db.privacy.decrypt(row["text"]), reminder=bool(row["reminder"]), step=Step.parse(row["step"]),
            top_step=Step.parse(row["top_step"]), state=row["state"], snoozed_until=row["snoozed_until"],
            next_escalation_at=row["next_escalation_at"], created_at=row["created_at"], updated_at=row["updated_at"],
            outcomes=[Outcome.from_json(o) for o in json.loads(row["outcomes"])],
            call_attempts=row["call_attempts"],
            last_delivered_step=Step.parse(last) if last is not None else None,
            topic_id=row["topic_id"], seq=row["seq"], ceiling=self.ceiling(row["topic_id"]),
        )

    # --- Reminders ---

    @staticmethod
    def _draw_id() -> str:
        return "r_" + secrets.token_hex(3)

    def new_id(self) -> str:
        """An unused reminder ID, for a message that must carry its reminder's ID before the reminder exists."""
        while True:
            rid = self._draw_id()
            if self.get(rid) is None:
                return rid

    def create(
        self, agent: str, conversation_id: str, text: str, step: Step, top_step: Step, reminder: bool,
        reminder_id: str | None = None,
    ) -> Reminder:
        """A new open reminder in core conversation *conversation_id*, scheduled from the current settings.

        With *reminder_id* (from ``new_id``) it gets that ID, and an ID taken
        meanwhile raises ``sqlite3.IntegrityError``; otherwise one is drawn.
        """
        if top_step < step:
            raise ValueError(f"top_step {top_step.label} is below step {step.label}")
        settings = self.settings()
        now = time.time()
        r = Reminder(
            id="", agent=agent, conversation_id=conversation_id, text=text, reminder=reminder,
            step=step, top_step=top_step, state="open", snoozed_until=None, next_escalation_at=None,
            created_at=now, updated_at=now,
        )
        r.topic_id = self._topic_of(r)
        r.ceiling = self.ceiling(r.topic_id, settings.default_ceiling)
        schedule_next(r, settings, now)
        while True:
            r.id = reminder_id or self._draw_id()
            try:
                self._db.execute(f"INSERT INTO reminders ({_COLUMNS}) VALUES ({','.join('?' * 15)})", self._row(r))
                return r
            except sqlite3.IntegrityError:
                if reminder_id is not None or self.get(r.id) is None:
                    raise  # a taken reserved id, or another constraint (no such conversation)
                continue  # 24 bits of id: a collision is rare but possible; draw again

    def get(self, reminder_id: str) -> Reminder | None:
        row = self._db.one("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        return self._reminder(row) if row else None

    def update(self, reminder: Reminder) -> Reminder:
        """Write the whole reminder back, stamping ``updated_at``. ``KeyError`` if it does not exist."""
        if reminder.state not in STATES:
            raise ValueError(f"unknown reminder state {reminder.state!r}")
        reminder.updated_at = time.time()
        row = self._row(reminder)
        cur = self._db.execute(
            "UPDATE reminders SET topic_id=?, conversation_id=?, text=?, reminder=?, step=?, top_step=?,"
            " state=?, snoozed_until=?, next_escalation_at=?, created_at=?, updated_at=?, outcomes=?,"
            " call_attempts=?, last_delivered_step=? WHERE id = ?",
            row[1:] + row[:1],
        )
        if cur.rowcount == 0:
            raise KeyError(f"unknown reminder {reminder.id!r}")
        return reminder

    def _select(self, where: str, args: tuple) -> list[Reminder]:
        rows = self._db.all(f"SELECT * FROM reminders WHERE {where} ORDER BY created_at DESC, rowid DESC", args)
        return [self._reminder(r) for r in rows]

    def open(self) -> list[Reminder]:
        """Open or snoozed reminders not paused by a closed topic, newest first (what escalation works on)."""
        return self._select("state IN ('open', 'snoozed') AND paused_by IS NULL", ())

    def open_or_snoozed(self) -> list[Reminder]:
        """Open or snoozed reminders, paused or not, newest first (what a v2 bootstrap holds)."""
        return self._select("state IN ('open', 'snoozed')", ())

    def recent(self, days: int = 7) -> list[Reminder]:
        """Everything touched in the last ``days`` days, plus anything still open; newest first."""
        cutoff = time.time() - days * 86400
        return self._select("(updated_at >= ? OR state IN ('open', 'snoozed'))", (cutoff,))

    def for_agent(self, agent: str, days: int = 7) -> list[Reminder]:
        """The reminders in the agent's top-level topic and the topics below it."""
        topic = self.store.topics.by_agent(agent)
        if topic is None:
            return []
        cutoff = time.time() - days * 86400
        ids = self.store.topics.subtree(topic.id)
        return self._select(
            f"topic_id IN ({','.join('?' * len(ids))}) AND (updated_at >= ? OR state IN ('open', 'snoozed'))",
            (*ids, cutoff),
        )

    # --- Settings ---

    def settings(self) -> Settings:
        row = self._db.one("SELECT value FROM settings WHERE key = ?", (self.SETTINGS_KEY,))
        return Settings.from_json(json.loads(row["value"]) if row else {})

    def save_settings(self, s: Settings) -> None:
        self._db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (self.SETTINGS_KEY, json.dumps(s.to_json())),
        )
