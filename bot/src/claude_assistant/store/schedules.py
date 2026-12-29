"""Schedules and their firings.

A schedule belongs to a topic (its agent's, in step 1). ``fire_at`` is the
planned time of its next firing (a one-shot's one absolute time; a
recurring schedule's next cron occurrence) and ``next_fire_at`` that time
plus the jitter drawn when the schedule was armed, which is when the due-loop
fires it. A one-shot is ``done`` once its firing starts, never deleted;
one that was overdue too long is ``missed``. ``id`` is the 6-hex id agents
see.

A firing is written when it starts (``outcome`` ``running``) and updated
when it ends. ``schedule_id`` has no foreign key: heartbeat wakes use
``heartbeat`` and chain wakes ``chain``, and a schedule an agent deleted
keeps its history. Each firing keeps the ``cron`` and ``prompt`` it ran with.
"""
from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from claude_assistant.store.db import Database

SCHEDULE_STATES = ("active", "paused", "done", "missed")
LANES = ("schedule", "heartbeat", "chain")


@dataclass(frozen=True)
class Schedule:
    id: str
    topic_id: str
    conversation_id: str | None
    kind: str  # "once" | "cron"
    cron: str | None
    fire_at: float | None
    next_fire_at: float | None
    skip_chance: float
    prompt: str
    state: str
    created_by: str | None
    created_at: float
    updated_at: float
    # Who paused it (``user``, or ``close:<topic id>``), and its latest stamp (schema 3).
    paused_by: str | None = field(default=None, compare=False)
    seq: int = field(default=0, compare=False)
    # A one-shot whose firing runs in its ``conversation_id`` (schema 13; the usage limit's, ``usage_limit``).
    resumes: bool = field(default=False, compare=False)

    @property
    def one_shot(self) -> bool:
        return self.kind == "once"


@dataclass(frozen=True)
class Firing:
    id: int
    lane: str
    schedule_id: str | None
    topic_id: str
    cron: str | None
    prompt: str | None
    one_shot: bool | None
    reason: str | None
    planned_at: float | None
    started_at: float
    ended_at: float | None
    outcome: str | None
    conversation_id: str | None


def _schedule(r: sqlite3.Row, privacy=None) -> Schedule:
    dec = privacy.decrypt if privacy is not None else (lambda v: v)
    return Schedule(
        id=r["id"], topic_id=r["topic_id"], conversation_id=r["conversation_id"], kind=r["kind"], cron=r["cron"],
        fire_at=r["fire_at"], next_fire_at=r["next_fire_at"], skip_chance=r["skip_chance"], prompt=dec(r["prompt"]),
        state=r["state"], created_by=r["created_by"], created_at=r["created_at"], updated_at=r["updated_at"],
        paused_by=r["paused_by"], seq=r["seq"], resumes=bool(r["resumes"]),
    )


def _firing(r: sqlite3.Row, privacy=None) -> Firing:
    dec = privacy.decrypt if privacy is not None else (lambda v: v)
    return Firing(
        id=r["id"], lane=r["lane"], schedule_id=r["schedule_id"], topic_id=r["topic_id"], cron=r["cron"],
        prompt=dec(r["prompt"]), one_shot=None if r["one_shot"] is None else bool(r["one_shot"]),
        reason=dec(r["reason"]), planned_at=r["planned_at"], started_at=r["started_at"], ended_at=r["ended_at"],
        outcome=r["outcome"], conversation_id=r["conversation_id"],
    )


class Schedules:
    def __init__(self, db: Database) -> None:
        self._db = db

    def new_id(self) -> str:
        """6 random hex digits no schedule has (done and missed ones included)."""
        while True:
            schedule_id = os.urandom(3).hex()
            if self.get(schedule_id) is None:
                return schedule_id

    def create(
        self, topic_id: str, *, kind: str, prompt: str, cron: str | None = None, fire_at: float | None = None,
        next_fire_at: float | None = None, skip_chance: float = 0.0, state: str = "active",
        created_by: str | None = None, schedule_id: str | None = None, conversation_id: str | None = None,
        created_at: float | None = None, resumes: bool = False,
    ) -> Schedule:
        now = time.time() if created_at is None else created_at
        if resumes and (kind != "once" or conversation_id is None):
            raise ValueError("only a one-shot with a conversation resumes it")
        with self._db.transaction():
            schedule_id = schedule_id or self.new_id()
            priv = self._db.privacy.is_private_topic(topic_id)
            stored_prompt = self._db.privacy.encrypt(priv, prompt)
            self._db.execute(
                "INSERT INTO schedules(id, topic_id, conversation_id, kind, cron, fire_at, next_fire_at, skip_chance,"
                " prompt, state, created_by, created_at, updated_at, resumes)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (schedule_id, topic_id, conversation_id, kind, cron, fire_at, next_fire_at, skip_chance,
                 stored_prompt, state, created_by, now, now, int(resumes)),
            )
            return self.get(schedule_id)

    def resuming(self, conversation_id: str) -> list[Schedule]:
        """The active or paused one-shots that resume *conversation_id* (``resumes``)."""
        return [_schedule(r, self._db.privacy) for r in self._db.all(
            "SELECT * FROM schedules WHERE conversation_id=? AND resumes=1 AND state IN ('active', 'paused')",
            (conversation_id,))]

    def get(self, schedule_id: str) -> Schedule | None:
        row = self._db.one("SELECT * FROM schedules WHERE id=?", (schedule_id,))
        return _schedule(row, self._db.privacy) if row else None

    def list(self, *, topic_id: str | None = None, states: Sequence[str] = ("active",),
             topic_ids: Sequence[str] | None = None) -> list[Schedule]:
        """Schedules in *states*, oldest first (by creation), optionally of one topic or of *topic_ids*."""
        sql = f"SELECT * FROM schedules WHERE state IN ({','.join('?' * len(states))})"
        args: list = list(states)
        if topic_id is not None:
            sql += " AND topic_id=?"
            args.append(topic_id)
        if topic_ids is not None:
            sql += f" AND topic_id IN ({','.join('?' * len(topic_ids)) or 'NULL'})"
            args.extend(topic_ids)
        return [_schedule(r, self._db.privacy) for r in self._db.all(sql + " ORDER BY created_at, rowid", args)]

    def delete(self, schedule_id: str) -> bool:
        return self._db.execute("DELETE FROM schedules WHERE id=?", (schedule_id,)).rowcount == 1

    def arm(self, schedule_id: str, *, fire_at: float, next_fire_at: float) -> None:
        """Plan the next firing: at *fire_at*, fired at *next_fire_at* (with its jitter)."""
        self._db.execute(
            "UPDATE schedules SET fire_at=?, next_fire_at=?, updated_at=? WHERE id=?",
            (fire_at, next_fire_at, time.time(), schedule_id),
        )

    def set_state(self, schedule_id: str, state: str) -> None:
        if state not in SCHEDULE_STATES:
            raise ValueError(f"unknown schedule state {state!r}")
        self._db.execute(
            "UPDATE schedules SET state=?, updated_at=? WHERE id=?", (state, time.time(), schedule_id),
        )

    def pause(self, schedule_id: str, by: str = "user") -> bool:
        """Pause an active schedule (marked *by*) and take it out of the due-loop; whether it was active."""
        return self._db.execute(
            "UPDATE schedules SET state='paused', paused_by=?, next_fire_at=NULL, updated_at=? WHERE id=?"
            " AND state='active'", (by, time.time(), schedule_id)).rowcount == 1

    def resume(self, schedule_id: str, *, fire_at: float | None, next_fire_at: float | None) -> bool:
        """Make a paused schedule active again, armed for *next_fire_at*; whether it was paused."""
        return self._db.execute(
            "UPDATE schedules SET state='active', paused_by=NULL, fire_at=?, next_fire_at=?, updated_at=?"
            " WHERE id=? AND state='paused'", (fire_at, next_fire_at, time.time(), schedule_id)).rowcount == 1

    def due(self, now: float) -> list[Schedule]:
        """Active, armed schedules whose ``next_fire_at`` has come, soonest first."""
        return [_schedule(r, self._db.privacy) for r in self._db.all(
            "SELECT * FROM schedules WHERE state='active' AND next_fire_at IS NOT NULL AND next_fire_at <= ?"
            " ORDER BY next_fire_at", (now,),
        )]

    def next_due(self) -> float | None:
        return self._db.one(
            "SELECT min(next_fire_at) FROM schedules WHERE state='active' AND next_fire_at IS NOT NULL",
        )[0]

    def disarm(self, schedule_id: str) -> None:
        """Take a schedule out of the due-loop until it is armed again (its agent is gone, or it cannot advance)."""
        self._db.execute(
            "UPDATE schedules SET next_fire_at=NULL, updated_at=? WHERE id=?", (time.time(), schedule_id),
        )

    def counts_by_state(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self._db.all("SELECT state, count(*) FROM schedules GROUP BY state")}


class Firings:
    def __init__(self, db: Database) -> None:
        self._db = db

    def last_for(self, schedule_ids: Sequence[str]) -> dict[str, Firing]:
        """Each schedule's latest firing, for those that fired."""
        ids = list(dict.fromkeys(schedule_ids))
        if not ids:
            return {}
        rows = self._db.all(
            f"SELECT f.* FROM firings f JOIN (SELECT schedule_id, max(id) AS id FROM firings WHERE lane='schedule'"
            f" AND schedule_id IN ({','.join('?' * len(ids))}) GROUP BY schedule_id) last ON last.id = f.id", ids)
        return {r["schedule_id"]: _firing(r, self._db.privacy) for r in rows}

    def start(
        self, *, lane: str, topic_id: str, schedule_id: str | None = None, cron: str | None = None,
        prompt: str | None = None, one_shot: bool | None = None, reason: str | None = None,
        planned_at: float | None = None, started_at: float | None = None, outcome: str = "running",
        ended_at: float | None = None, conversation_id: str | None = None,
    ) -> int:
        """Write a firing as it starts; one already over (a skip) passes its *outcome* and *ended_at*."""
        if lane not in LANES:
            raise ValueError(f"unknown lane {lane!r}")
        priv = self._db.privacy.is_private_topic(topic_id)
        cursor = self._db.execute(
            "INSERT INTO firings(lane, schedule_id, topic_id, cron, prompt, one_shot, reason, planned_at,"
            " started_at, ended_at, outcome, conversation_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (lane, schedule_id, topic_id, cron, self._db.privacy.encrypt(priv, prompt),
             None if one_shot is None else int(one_shot), self._db.privacy.encrypt(priv, reason),
             planned_at, time.time() if started_at is None else started_at, ended_at, outcome, conversation_id),
        )
        return int(cursor.lastrowid)

    def end(self, firing_id: int, outcome: str, *, ended_at: float | None = None) -> None:
        self._db.execute(
            "UPDATE firings SET outcome=?, ended_at=? WHERE id=?",
            (outcome, time.time() if ended_at is None else ended_at, firing_id),
        )

    def running(self, schedule_id: str) -> bool:
        """Whether a firing of this schedule is still running (one firing of a schedule at a time)."""
        return self._db.one(
            "SELECT 1 FROM firings WHERE schedule_id=? AND outcome='running' LIMIT 1", (schedule_id,),
        ) is not None

    def interrupt_running(self, now: float) -> list[Firing]:
        """At startup: end the firings a crash or a kill left ``running`` as ``interrupted``; returns them."""
        with self._db.transaction():
            rows = self._db.all("SELECT * FROM firings WHERE outcome='running' ORDER BY id")
            self._db.execute("UPDATE firings SET outcome='interrupted', ended_at=? WHERE outcome='running'", (now,))
        return [_firing(r, self._db.privacy) for r in rows]

    def set_conversation(self, firing_id: int, conversation_id: str) -> None:
        self._db.execute("UPDATE firings SET conversation_id=? WHERE id=?", (conversation_id, firing_id))

    def get(self, firing_id: int) -> Firing | None:
        row = self._db.one("SELECT * FROM firings WHERE id=?", (firing_id,))
        return _firing(row, self._db.privacy) if row else None

    def since(self, started_after: float, *, topic_id: str | None = None, agent: str | None = None) -> list[Firing]:
        """Firings that started after *started_after*, oldest first: in *topic_id*, or of *agent* (its labelled
        topic and those below it whose agent it is, as ``Topics.agent_of`` reads it), when given."""
        sql, args = "SELECT * FROM firings WHERE started_at >= ?", [started_after]
        if topic_id is not None:
            sql += " AND topic_id=?"
            args.append(topic_id)
        if agent is not None:
            sql = ("WITH RECURSIVE mine(id) AS (SELECT id FROM topics WHERE agent=?"
                   " UNION ALL SELECT t.id FROM topics t JOIN mine ON t.parent_id = mine.id WHERE t.agent IS NULL) "
                   + sql + " AND topic_id IN (SELECT id FROM mine)")
            args.insert(0, agent)
        return [_firing(r, self._db.privacy) for r in self._db.all(sql + " ORDER BY started_at, id", args)]

    def prune(self, before: float) -> int:
        """Forget firings that started before *before* (the retention window)."""
        return self._db.execute("DELETE FROM firings WHERE started_at < ?", (before,)).rowcount
