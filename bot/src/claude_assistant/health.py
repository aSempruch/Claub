"""Claub's health registry: which subsystems work, and few, useful notices when they don't.

Every background loop reports here: ``ok`` on each success, ``fail`` in its
``except``. ``snapshot()`` (shown in ``/status``) keeps one entry per
subsystem, such as ``heartbeat:analyst``. Notices are about a subsystem's
*family*, the part of its name before ``:`` (``heartbeat``):

- A family's failing notice goes out at most once per ``repeat_s``, however
  its members flap between ok and failing; the time of the last one
  survives recoveries. It names the members failing when it is sent
  (``heartbeat is failing for research, analyst: <first error>``).
- "Recovered" is sent only after a failing notice, once every member of the
  family has been ok for ``recover_s`` without a break, and at most once
  per failing notice.
- At most one notice per ``budget_s`` for the whole instance. Notices that
  come while the budget is spent are held and go out together as one
  digest when it allows the next.

Reporting must never make things worse: ``ok`` and ``fail`` never raise and
never block. Notices are sent from a task of their own, each given at most
``NOTICE_TIMEOUT_S``, whose failure is only logged. Without a notifier
(``CLAUB_ALERTS=off``) everything is recorded and logged, and nothing sent.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger(__name__)

# Longest error text a notice or the snapshot carries.
MAX_ERROR_CHARS = 300
# Longest one notice may take to send before it is given up (it may wait
# for Discord's first connection, see ClaubCore.alert).
NOTICE_TIMEOUT_S = 180
# How long a notice waits before it is sent, so members of a family that
# fail together go into one notice.
COALESCE_S = 2.0


def _one_line(error: object) -> str:
    text = " ".join(str(error).split()) or type(error).__name__
    return text if len(text) <= MAX_ERROR_CHARS else text[: MAX_ERROR_CHARS - 1] + "…"


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def family(subsystem: str) -> str:
    return subsystem.split(":", 1)[0]


@dataclass
class _State:
    last_ok: float | None = None
    last_fail: float | None = None
    error: str | None = None
    # Failures in a row; 0 while the subsystem works.
    failures: int = 0
    # Since when it has worked without a break; None while failing.
    ok_since: float | None = None


@dataclass
class _Family:
    # When its last failing notice was queued; kept across recoveries.
    notice_at: float | None = None
    # A failing notice went out and no recovery notice since.
    notified: bool = False
    timer: asyncio.Task | None = None


class Health:
    def __init__(
        self,
        notify: Callable[[str], Awaitable[None]] | None = None,
        *,
        instance: str = "claub",
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        repeat_s: float = 3600,
        recover_s: float = 600,
        budget_s: float = 300,
    ) -> None:
        self._notify = notify
        self.instance = instance
        self._clock = clock
        self._sleep = sleep
        self.repeat_s = repeat_s
        self.recover_s = recover_s
        self.budget_s = budget_s
        self._states: dict[str, _State] = {}
        self._families: dict[str, _Family] = {}
        # Notices waiting to go out: ("failing" | "recovered", family).
        self._outbox: list[tuple[str, str]] = []
        self._pump: asyncio.Task | None = None
        self._last_sent: float | None = None

    # --- Reporting ---

    def ok(self, subsystem: str) -> None:
        """Record a success of *subsystem*; may lead to its family's recovery notice."""
        try:
            now = self._clock()
            state = self._states.setdefault(subsystem, _State())
            if state.failures or state.ok_since is None:
                state.ok_since = now
            state.last_ok = now
            state.failures, state.error = 0, None
            self._check_recovery(family(subsystem))
        except Exception:
            log.exception("Could not record that %s works", subsystem)

    def fail(self, subsystem: str, error: object) -> None:
        """Record a failure of *subsystem*; its family's notice goes out unless one did within ``repeat_s``."""
        try:
            now = self._clock()
            state = self._states.setdefault(subsystem, _State())
            state.last_fail, state.error = now, _one_line(error)
            state.failures += 1
            state.ok_since = None
            fam = self._families.setdefault(family(subsystem), _Family())
            if fam.notice_at is None or now - fam.notice_at >= self.repeat_s:
                fam.notice_at, fam.notified = now, True
                self._queue("failing", family(subsystem))
        except Exception:
            log.exception("Could not record that %s failed", subsystem)

    def snapshot(self) -> dict:
        """Every subsystem reported so far: ``{name: {ok, last_ok, last_fail, error, failures}}``."""
        return {
            name: {
                "ok": state.failures == 0,
                "last_ok": _iso(state.last_ok),
                "last_fail": _iso(state.last_fail),
                "error": state.error,
                "failures": state.failures,
            }
            for name, state in sorted(self._states.items())
        }

    def close(self) -> None:
        """Cancel the notices still waiting (at shutdown)."""
        tasks = [self._pump] + [f.timer for f in self._families.values()]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()

    # --- Recovery ---

    def _members(self, name: str) -> list[tuple[str, _State]]:
        return [(sub, state) for sub, state in self._states.items() if family(sub) == name]

    def _recovery_wait(self, name: str) -> float | None:
        """Seconds until *name* may be called recovered; None when it is failing or was not notified."""
        fam = self._families.get(name)
        members = self._members(name)
        if fam is None or not fam.notified or any(s.failures or s.ok_since is None for _, s in members):
            return None
        return max(s.ok_since for _, s in members) + self.recover_s - self._clock()

    def _check_recovery(self, name: str) -> None:
        wait = self._recovery_wait(name)
        if wait is None:
            return
        if wait <= 0:
            self._families[name].notified = False
            self._queue("recovered", name)
            return
        fam = self._families[name]
        if fam.timer is None or fam.timer.done():
            try:
                fam.timer = asyncio.get_running_loop().create_task(self._recovery_timer(name))
            except RuntimeError:
                pass  # no loop: the next ok() checks again

    async def _recovery_timer(self, name: str) -> None:
        """Wait out ``recover_s`` for a family whose members stop reporting once they work."""
        while True:
            wait = self._recovery_wait(name)
            if wait is None:
                return
            if wait <= 0:
                self._families[name].notified = False
                self._queue("recovered", name)
                return
            await self._sleep(wait)

    # --- Sending ---

    def _queue(self, kind: str, name: str) -> None:
        log.warning("Health: %s %s", name, kind)
        if self._notify is None:
            return
        self._outbox.append((kind, name))
        if self._pump is None or self._pump.done():
            try:
                self._pump = asyncio.get_running_loop().create_task(self._send_queued())
            except RuntimeError:
                log.warning("No event loop to send the health notice from; it waits for the next one")

    def _render(self, kind: str, name: str) -> tuple[str, str] | None:
        """(full notice, digest entry) for a queued notice, or None when it no longer applies."""
        failing = [(sub, s) for sub, s in self._members(name) if s.failures]
        if kind == "recovered":
            if failing:
                self._families[name].notified = True
                return None
            return f"Claub {self.instance}: {name} recovered", f"{name} recovered"
        if not failing:
            self._families[name].notified = False  # recovered before it was sent
            return None
        agents = [sub.split(":", 1)[1] for sub, _ in failing if ":" in sub]
        error = failing[0][1].error
        who = f" for {', '.join(agents)}" if agents else ""
        return f"Claub {self.instance}: {name} is failing{who}: {error}", name

    async def _send_queued(self) -> None:
        await self._sleep(COALESCE_S)
        while self._outbox:
            if self._last_sent is not None:
                wait = self._last_sent + self.budget_s - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                    continue
            queued, self._outbox = self._outbox, []
            seen: set[tuple[str, str]] = set()
            rendered = []
            for item in queued:
                if item in seen:
                    continue
                seen.add(item)
                notice = self._render(*item)
                if notice is not None:
                    rendered.append(notice)
            if not rendered:
                continue
            if len(rendered) == 1:
                text = rendered[0][0]
            else:
                text = (f"Claub {self.instance}: {len(rendered)} more problems: "
                        + "; ".join(entry for _, entry in rendered) + " — see /status")
            self._last_sent = self._clock()
            await self._deliver(text)

    async def _deliver(self, text: str) -> None:
        try:
            await asyncio.wait_for(self._notify(text), NOTICE_TIMEOUT_S)
        except Exception:
            log.exception("Could not send the health notice %r", text)
