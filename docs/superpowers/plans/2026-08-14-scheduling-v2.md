# Scheduling v2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the scheduling v2 design (spec: `docs/superpowers/specs/2026-08-13-scheduling-v2-design.md`): randomized heartbeat lane, harness-owned chain guard, per-agent density budgets, and the crontab day-of-week bug fix.

**Architecture:** The Claub bot (`bot/src/claude_assistant/`) bridges Discord channels to persistent Claude CLI processes. A new `heartbeat.py` module runs one randomized awareness loop per agent (Tier 0 code checks, Tier 1 cheap-model triage via a one-shot `claude -p` subprocess, escalation into the agent's normal session). `discord_bot.py` gains a chain-guard hook after scheduled firings. `mcp_server.py`'s density check becomes two-layer (per-agent + global). A new `cron_compat.py` fixes the crontab→APScheduler DOW semantics mismatch.

**Tech Stack:** Python 3.12, asyncio, APScheduler 3.x, croniter, FastMCP, discord.py, pytest + pytest-asyncio.

## Global Constraints

- Run tests from `bot/`: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py` (single file: `uv run --extra dev pytest tests/test_X.py -v`).
- Never fire between 2:00–5:59 AM (existing rule: hours 2–5 blocked; exactly 1 AM and 6 AM allowed). Heartbeats redraw past 6 AM.
- Anti-rigidity invariant: every time-driven activation has randomized timing + a skip mechanism + quiet hours. No cron expressions in the heartbeat lane.
- Constants (exact values from spec): per-agent density 6/day, 30/week; global backstop 20/day, 100/week; heartbeat median 90 min clamped [30 min, 3 h], skip probability 0.20; escalation cap 4/agent/rolling-24 h; triage timeout 60 s; default triage model `claude-haiku-4-5-20251001` (env override `CLAUB_HEARTBEAT_MODEL`).
- Follow existing code style: `from __future__ import annotations`, module-level `log = logging.getLogger(__name__)`, frozen dataclasses in config, atomic JSON writes via NamedTemporaryFile+replace.
- Commit after every task with a conventional-commit message ending in the trailer:
  `Claude-Session: <private-session-url>`
- All work happens on branch `feature/scheduling-v2` (already checked out).

---

### Task 1: `cron_compat.py` — crontab→APScheduler DOW translation

APScheduler's `CronTrigger.from_crontab` passes the day-of-week field through with APScheduler semantics (0=Monday), but standard cron and `croniter` use 0=Sunday. So `0 9 * * 1` fires Tuesday instead of Monday. Fix: translate numeric DOW tokens (standard `n` → APScheduler `(n-1) % 7`) before building the trigger. Named days (`mon`..`sun`) mean the same thing in both systems and pass through. Because a wrapped range like `0-4` (Sun–Thu) is not a contiguous range after translation, numeric expressions are *expanded to explicit day lists*, translated, and re-joined.

**Files:**
- Create: `bot/src/claude_assistant/cron_compat.py`
- Test: `bot/tests/test_cron_compat.py`

**Interfaces:**
- Consumes: nothing (leaf module; only APScheduler).
- Produces: `translate_crontab(cron: str) -> str` (5-field crontab in, 5-field crontab with APScheduler-semantics DOW out; raises `ValueError` on malformed input) and `build_cron_trigger(cron: str) -> CronTrigger` (the one constructor every other module must use). Tasks 2 uses both.

- [ ] **Step 1: Write the failing tests**

```python
# bot/tests/test_cron_compat.py
from datetime import datetime

import pytest
from croniter import croniter

from claude_assistant.cron_compat import build_cron_trigger, translate_crontab


def _next_fire_weekday(cron: str) -> int:
    """Python weekday (0=Mon..6=Sun) of the trigger's next fire after a fixed Monday."""
    trigger = build_cron_trigger(cron)
    start = datetime(2026, 1, 5, 0, 0)  # a Monday
    fire = trigger.get_next_fire_time(None, start)
    return fire.weekday()


def test_numeric_monday_fires_monday() -> None:
    # Standard cron: 1 = Monday. Without translation APScheduler fires Tuesday.
    assert _next_fire_weekday("0 9 * * 1") == 0


def test_numeric_sunday_fires_sunday() -> None:
    assert _next_fire_weekday("0 9 * * 0") == 6


def test_seven_means_sunday() -> None:
    assert _next_fire_weekday("0 9 * * 7") == 6


def test_named_days_pass_through() -> None:
    assert translate_crontab("0 9 * * mon").split()[4] == "mon"
    assert _next_fire_weekday("0 9 * * mon") == 0


def test_range_expands_and_translates() -> None:
    # Standard 1-5 = Mon..Fri → APScheduler 0,1,2,3,4
    assert translate_crontab("0 9 * * 1-5").split()[4] == "0,1,2,3,4"


def test_wrapped_range_sun_to_thu() -> None:
    # Standard 0-4 = Sun,Mon,Tue,Wed,Thu → APScheduler {6,0,1,2,3}
    assert translate_crontab("0 9 * * 0-4").split()[4] == "0,1,2,3,6"


def test_list_translates() -> None:
    # Standard 1,3,5 = Mon,Wed,Fri → APScheduler 0,2,4
    assert translate_crontab("0 9 * * 1,3,5").split()[4] == "0,2,4"


def test_step_over_star() -> None:
    # */2 over standard 0-6 = {0,2,4,6} = Sun,Tue,Thu,Sat → APScheduler {6,1,3,5}
    assert translate_crontab("0 9 * * */2").split()[4] == "1,3,5,6"


def test_bare_star_untouched() -> None:
    assert translate_crontab("30 9 * * *") == "30 9 * * *"


def test_other_fields_untouched() -> None:
    assert translate_crontab("15 12 17 8 *") == "15 12 17 8 *"


def test_agrees_with_croniter() -> None:
    # The whole point: APScheduler firing day must match croniter projection.
    for cron in ("0 9 * * 1", "0 9 * * 0", "0 9 * * 1-5", "0 9 * * */2"):
        start = datetime(2026, 1, 5, 0, 0)
        croniter_day = croniter(cron, start).get_next(datetime).weekday()
        assert _next_fire_weekday(cron) == croniter_day, cron


def test_invalid_dow_raises() -> None:
    with pytest.raises(ValueError):
        translate_crontab("0 9 * * 8")


def test_wrong_field_count_raises() -> None:
    with pytest.raises(ValueError):
        translate_crontab("0 9 * *")


def test_invalid_expression_raises_from_build() -> None:
    with pytest.raises(ValueError):
        build_cron_trigger("not a cron")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_cron_compat.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'claude_assistant.cron_compat'`

- [ ] **Step 3: Implement `cron_compat.py`**

```python
# bot/src/claude_assistant/cron_compat.py
"""Crontab → APScheduler translation.

APScheduler's ``CronTrigger.from_crontab`` keeps the day-of-week field verbatim
but interprets it with APScheduler semantics (0=Monday), while standard cron
and croniter use 0=Sunday (7 also Sunday). Every ``CronTrigger`` in this
codebase must be built via :func:`build_cron_trigger` so schedules written in
standard cron semantics fire on the day the author meant — and so density
projections (croniter, standard semantics) agree with actual firings.
"""
from __future__ import annotations

from apscheduler.triggers.cron import CronTrigger

_NAMED_DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}


def _expand_numeric_part(part: str) -> list[int]:
    """Expand one comma-part of a numeric DOW field into standard day numbers."""
    body, _, step_s = part.partition("/")
    step = int(step_s) if step_s else 1
    if step < 1:
        raise ValueError(f"invalid step in day-of-week field: {part!r}")
    if body == "*":
        lo, hi = 0, 6
    elif "-" in body:
        lo_s, _, hi_s = body.partition("-")
        lo, hi = int(lo_s), int(hi_s)
    else:
        lo = hi = int(body)
    if not (0 <= lo <= 7 and 0 <= hi <= 7):
        raise ValueError(f"day-of-week value out of range 0-7: {part!r}")
    if lo > hi:
        raise ValueError(f"inverted day-of-week range: {part!r}")
    return [d for d in range(lo, hi + 1, step)]


def translate_dow_field(field: str) -> str:
    """Rewrite a standard-cron DOW field into APScheduler numeric semantics.

    Named days pass through (both systems agree on names). ``*`` without a
    step passes through. Numeric expressions are expanded to explicit day
    lists because translated ranges may wrap (standard 0-4 → {6,0,1,2,3}).
    """
    parts = field.split(",")
    if all(p == "*" for p in parts):
        return "*"
    translated_named: list[str] = []
    numeric_days: set[int] = set()
    for part in parts:
        stripped = part.lower()
        if stripped.replace("-", "").replace("/", "").isalpha() or any(
            n in stripped for n in _NAMED_DAYS
        ):
            translated_named.append(part)
        else:
            for day in _expand_numeric_part(part):
                numeric_days.add((day - 1) % 7)  # std 0/7=Sun→6, 1=Mon→0, ...
    out = sorted(numeric_days)
    return ",".join([str(d) for d in out] + translated_named)


def translate_crontab(cron: str) -> str:
    """Translate a 5-field crontab so its DOW field is APScheduler-semantic."""
    fields = cron.split()
    if len(fields) != 5:
        raise ValueError(f"expected 5-field cron expression, got {cron!r}")
    fields[4] = translate_dow_field(fields[4])
    return " ".join(fields)


def build_cron_trigger(cron: str) -> CronTrigger:
    """The only sanctioned way to build a CronTrigger from a crontab string."""
    try:
        return CronTrigger.from_crontab(translate_crontab(cron))
    except ValueError:
        raise
    except Exception as exc:  # APScheduler raises assorted types on bad input
        raise ValueError(str(exc)) from exc
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_cron_compat.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/cron_compat.py bot/tests/test_cron_compat.py && git commit -m "fix: add crontab->APScheduler DOW translation (cron_compat)

Standard cron uses 0=Sunday; APScheduler uses 0=Monday. from_crontab passed
the field through verbatim, so numeric DOW schedules fired one day late and
croniter density projections disagreed with actual firings.

Claude-Session: <private-session-url>"
```

---

### Task 2: Use `build_cron_trigger` everywhere a trigger is built

Three call sites construct `CronTrigger.from_crontab` today: job registration in `scheduler.py`, creation-time validation in `mcp_server.py`, and the nighttime check in `mcp_server.py`. All must go through `build_cron_trigger` or numeric-DOW schedules still fire on the wrong day.

**Files:**
- Modify: `bot/src/claude_assistant/scheduler.py` (the `_add_apscheduler_job` method, currently lines 134–148)
- Modify: `bot/src/claude_assistant/mcp_server.py` (`check_nighttime_hours` line ~55, validation in `_create_schedule` line ~210)
- Test: `bot/tests/test_scheduler.py`, `bot/tests/test_density.py` (add cases)

**Interfaces:**
- Consumes: `build_cron_trigger(cron: str) -> CronTrigger` from Task 1.
- Produces: no new interfaces — behavioral fix only.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_scheduler.py`:

```python
def test_numeric_dow_job_fires_on_standard_cron_day(
    store: ScheduleStore, callback: AsyncMock
) -> None:
    """Regression: '0 9 * * 1' must mean Monday (standard cron), not Tuesday."""
    from datetime import datetime
    scheduler = Scheduler(store, callback)
    scheduler.add_job("main", "x1", "0 9 * * 1", "monday task", one_shot=False)
    job = scheduler.get_jobs()[0]
    fire = job.trigger.get_next_fire_time(None, datetime(2026, 1, 5, 0, 0))  # a Monday
    assert fire.weekday() == 0
```

Append to `bot/tests/test_density.py`:

```python
def test_nighttime_check_uses_standard_dow_semantics() -> None:
    # A schedule at 9 AM on numeric DOW days must not be rejected, and one at
    # 3 AM must be, regardless of DOW translation.
    assert check_nighttime_hours("0 9 * * 1") is None
    assert check_nighttime_hours("0 3 * * 1") is not None


def test_create_schedule_rejects_invalid_dow() -> None:
    import asyncio
    from unittest.mock import MagicMock
    from claude_assistant.mcp_server import _create_schedule

    result = asyncio.get_event_loop().run_until_complete(
        _create_schedule("main", "0 9 * * 8", "p", True, MagicMock(), MagicMock())
    )
    assert result.startswith("Error: invalid cron expression")
```

If `test_density.py` has no `asyncio` event-loop-based tests, write the second test with `@pytest.mark.asyncio` / `async def` instead, matching the file's existing style:

```python
@pytest.mark.asyncio
async def test_create_schedule_rejects_invalid_dow() -> None:
    from unittest.mock import MagicMock
    from claude_assistant.mcp_server import _create_schedule

    result = await _create_schedule("main", "0 9 * * 8", "p", True, MagicMock(), MagicMock())
    assert result.startswith("Error: invalid cron expression")
```

- [ ] **Step 2: Run tests to verify the scheduler one fails**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_scheduler.py::test_numeric_dow_job_fires_on_standard_cron_day tests/test_density.py -v`
Expected: the new scheduler test FAILS (fires Tuesday, `weekday() == 1`); nighttime tests may already pass — that's fine, they pin behavior.

- [ ] **Step 3: Swap the three call sites**

In `bot/src/claude_assistant/scheduler.py`: add `from claude_assistant.cron_compat import build_cron_trigger` to imports; in `_add_apscheduler_job` replace `trigger=CronTrigger.from_crontab(entry["cron"])` with `trigger=build_cron_trigger(entry["cron"])`. Remove the now-unused `from apscheduler.triggers.cron import CronTrigger` import if nothing else uses it.

In `bot/src/claude_assistant/mcp_server.py`: add `from claude_assistant.cron_compat import build_cron_trigger` to imports. In `check_nighttime_hours` replace `trigger = CronTrigger.from_crontab(cron)` with `trigger = build_cron_trigger(cron)`. In `_create_schedule` replace the validation block

```python
    try:
        CronTrigger.from_crontab(cron)
    except Exception as exc:
        return f"Error: invalid cron expression {cron!r} — {exc}"
```

with

```python
    try:
        build_cron_trigger(cron)
    except Exception as exc:
        return f"Error: invalid cron expression {cron!r} — {exc}"
```

Remove the `CronTrigger` import from `mcp_server.py` if now unused.

- [ ] **Step 4: Run the full suite**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py`
Expected: all PASS (existing DOW-free tests are unaffected; `*`-DOW expressions translate to themselves).

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/scheduler.py bot/src/claude_assistant/mcp_server.py bot/tests/test_scheduler.py bot/tests/test_density.py && git commit -m "fix: build all CronTriggers through cron_compat DOW translation

Claude-Session: <private-session-url>"
```

---

### Task 3: `FiringHistory` — `kind` field and escalation counting

Heartbeat escalations get recorded in the same history file, tagged `"kind": "heartbeat"`. Existing entries have no `kind`; readers treat missing as `"schedule"`.

**Files:**
- Modify: `bot/src/claude_assistant/firing_history.py`
- Test: `bot/tests/test_firing_history.py` (append)

**Interfaces:**
- Consumes: nothing new.
- Produces: `FiringHistory.record(..., kind: str = "schedule")` (new keyword param, last position); `FiringHistory.count_recent_kind(agent: str, kind: str, hours: int) -> int` (non-skipped entries of that kind for that agent within the window); `FiringHistory.recent_for_agent(agent: str, days: int = 7, kind: str = "schedule") -> list[dict]` (non-skipped entries of that kind for that agent). Tasks 4, 9, 10 consume these.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_firing_history.py` (match its existing fixture style — it uses a `tmp_path`-based `FiringHistory`; reuse the file's fixture if one exists, otherwise construct inline as below):

```python
def test_record_defaults_kind_schedule(tmp_path) -> None:
    h = FiringHistory(tmp_path / "h.json")
    h.record("main", "abc", "0 9 * * *", "p", one_shot=True)
    assert h.all()[0]["kind"] == "schedule"


def test_count_recent_kind_counts_only_matching(tmp_path) -> None:
    h = FiringHistory(tmp_path / "h.json")
    h.record("main", "heartbeat", "", "reason", one_shot=True, kind="heartbeat")
    h.record("main", "abc", "0 9 * * *", "p", one_shot=True)  # schedule kind
    h.record("other", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    assert h.count_recent_kind("main", "heartbeat", hours=24) == 1
    assert h.count_recent_kind("other", "heartbeat", hours=24) == 1
    assert h.count_recent_kind("main", "schedule", hours=24) == 1


def test_count_recent_kind_treats_missing_kind_as_schedule(tmp_path) -> None:
    import json
    from datetime import datetime
    path = tmp_path / "h.json"
    path.write_text(json.dumps({"firings": [{
        "agent": "main", "schedule_id": "old", "cron": "0 9 * * *",
        "prompt": "p", "one_shot": True, "skipped": False,
        "fired_at": datetime.now().isoformat(),
    }]}))
    h = FiringHistory(path)
    assert h.count_recent_kind("main", "schedule", hours=24) == 1
    assert h.count_recent_kind("main", "heartbeat", hours=24) == 0


def test_count_recent_kind_excludes_skipped_and_old(tmp_path) -> None:
    import json
    from datetime import datetime, timedelta
    path = tmp_path / "h.json"
    now = datetime.now()
    path.write_text(json.dumps({"firings": [
        {"agent": "main", "schedule_id": "s1", "cron": "", "prompt": "p",
         "one_shot": True, "skipped": True, "kind": "heartbeat",
         "fired_at": now.isoformat()},
        {"agent": "main", "schedule_id": "s2", "cron": "", "prompt": "p",
         "one_shot": True, "skipped": False, "kind": "heartbeat",
         "fired_at": (now - timedelta(hours=30)).isoformat()},
    ]}))
    h = FiringHistory(path)
    assert h.count_recent_kind("main", "heartbeat", hours=24) == 0


def test_recent_for_agent_filters_agent_kind_skipped(tmp_path) -> None:
    h = FiringHistory(tmp_path / "h.json")
    h.record("main", "a1", "0 9 * * *", "p", one_shot=True)
    h.record("main", "a2", "0 9 * * *", "p", one_shot=False, skipped=True)
    h.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    h.record("other", "b1", "0 9 * * *", "p", one_shot=True)
    entries = h.recent_for_agent("main", days=7)
    assert [e["schedule_id"] for e in entries] == ["a1"]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_firing_history.py -v`
Expected: new tests FAIL (`TypeError: record() got an unexpected keyword argument 'kind'`, `AttributeError` for the new methods).

- [ ] **Step 3: Implement**

In `bot/src/claude_assistant/firing_history.py`, change `record` to accept and store `kind`, and add the two query methods:

```python
    def record(
        self,
        agent: str,
        schedule_id: str,
        cron: str,
        prompt: str,
        one_shot: bool,
        skipped: bool = False,
        kind: str = "schedule",
    ) -> None:
        """Append a firing entry and prune entries older than retention_days."""
        entry = {
            "agent": agent,
            "schedule_id": schedule_id,
            "cron": cron,
            "prompt": prompt,
            "one_shot": one_shot,
            "skipped": skipped,
            "kind": kind,
            "fired_at": datetime.now().isoformat(),
        }
        self._data["firings"].append(entry)
        self._prune()
        self._save()

    def count_recent_kind(self, agent: str, kind: str, hours: int) -> int:
        """Non-skipped firings of *kind* for *agent* within the last *hours*."""
        cutoff = datetime.now() - timedelta(hours=hours)
        return sum(
            1
            for e in self._data["firings"]
            if e["agent"] == agent
            and e.get("kind", "schedule") == kind
            and not e.get("skipped")
            and datetime.fromisoformat(e["fired_at"]) >= cutoff
        )

    def recent_for_agent(
        self, agent: str, days: int = 7, kind: str = "schedule"
    ) -> list[dict]:
        """Non-skipped firings of *kind* for *agent* from the last N days."""
        cutoff = datetime.now() - timedelta(days=days)
        return [
            e
            for e in self._data["firings"]
            if e["agent"] == agent
            and e.get("kind", "schedule") == kind
            and not e.get("skipped")
            and datetime.fromisoformat(e["fired_at"]) >= cutoff
        ]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_firing_history.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/firing_history.py bot/tests/test_firing_history.py && git commit -m "feat: firing history kind field + per-agent/kind queries

Claude-Session: <private-session-url>"
```

---

### Task 4: Two-layer density check (per-agent + global backstop)

Replace the single global pool (8/day, 40/week) with per-agent limits (6/day, 30/week) checked first, then a global backstop (20/day, 100/week). The sliding-window core is extracted once and run per layer. Heartbeat-kind history entries are excluded from density math (heartbeats are exempt by design).

**Files:**
- Modify: `bot/src/claude_assistant/mcp_server.py` (constants block lines ~36–42, `check_schedule_density` lines ~75–179, its call in `_create_schedule` line ~221)
- Test: `bot/tests/test_density.py` (rewrite affected tests)

**Interfaces:**
- Consumes: `FiringHistory.recent(days)` (existing), entry `kind` convention from Task 3.
- Produces: `check_schedule_density(store, history, agent: str, new_cron: str, one_shot: bool, ...) -> str | None` — **new `agent` positional parameter after `history`**. Constants `MAX_FIRINGS_PER_AGENT_PER_DAY = 6`, `MAX_FIRINGS_PER_AGENT_PER_WEEK = 30`, `MAX_FIRINGS_PER_DAY = 20`, `MAX_FIRINGS_PER_WEEK = 100`. Task 12 documents these; nothing else consumes them programmatically.

- [ ] **Step 1: Update the tests**

`bot/tests/test_density.py` currently pins the old constants and calls `check_schedule_density(store, history, cron, one_shot=...)`. Rewrite it: keep every existing scenario but update the call signature (insert the agent name) and thresholds. Replace `test_constants` and add layer-specific cases:

```python
from claude_assistant.mcp_server import (
    MAX_FIRINGS_PER_AGENT_PER_DAY,
    MAX_FIRINGS_PER_AGENT_PER_WEEK,
    MAX_FIRINGS_PER_DAY,
    MAX_FIRINGS_PER_WEEK,
    check_nighttime_hours,
    check_schedule_density,
)


def test_constants() -> None:
    assert MAX_FIRINGS_PER_AGENT_PER_DAY == 6
    assert MAX_FIRINGS_PER_AGENT_PER_WEEK == 30
    assert MAX_FIRINGS_PER_DAY == 20
    assert MAX_FIRINGS_PER_WEEK == 100


def test_per_agent_daily_limit_rejects_seventh(store, history) -> None:
    # 6 one-shots for main today at distinct hours fills main's daily budget.
    for hour in (8, 9, 10, 11, 12, 13):
        store.create("main", cron=f"0 {hour} 28 12 *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "main", "0 14 28 12 *", one_shot=True)
    assert err is not None and "your schedules" in err


def test_other_agent_unaffected_by_full_agent(store, history) -> None:
    # main is at its per-agent cap, but journalist's creation must succeed
    # (global total is 7 < 20).
    for hour in (8, 9, 10, 11, 12, 13):
        store.create("main", cron=f"0 {hour} 28 12 *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "journalist", "0 14 28 12 *", one_shot=True)
    assert err is None


def test_global_backstop_rejects(store, history) -> None:
    # 20 fires already exist across 4 agents on one day (5 each, under the
    # per-agent cap of 6); the 21st anywhere trips the global layer.
    hours = [6, 7, 8, 9, 10]
    for i, agent in enumerate(("a", "b", "c", "d")):
        for j, hour in enumerate(hours):
            store.create(agent, cron=f"{i * 10} {hour} 28 12 *", prompt="x", one_shot=True)
    err = check_schedule_density(store, history, "e", "0 14 28 12 *", one_shot=True)
    assert err is not None and "global" in err


def test_heartbeat_history_excluded(store, history) -> None:
    # A day of heartbeat escalations must not consume schedule budget.
    for _ in range(10):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    err = check_schedule_density(store, history, "main", "0 9 28 12 *", one_shot=True)
    assert err is None


def test_own_history_counts_against_agent(store, history) -> None:
    # 6 schedule firings today in history fill main's rolling daily window.
    for _ in range(6):
        history.record("main", "s", "0 9 * * *", "p", one_shot=True)
    err = check_schedule_density(store, history, "main", "0 23 28 12 *", one_shot=True)
    assert err is not None and "your schedules" in err
```

For every *pre-existing* test in the file: add the agent argument (use the agent name the test already stores schedules under, or `"main"` where none) and re-derive expected pass/fail against the new thresholds — e.g. a test that filled 8/day globally to force rejection now needs either 7 fires for one agent (per-agent trip) or 21 spread wide (global trip). A test that asserted 5 fires pass still passes. Delete none; adapt all.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_density.py -v`
Expected: FAIL — signature mismatch and old constants.

- [ ] **Step 3: Implement the two-layer check**

In `bot/src/claude_assistant/mcp_server.py`, replace the constants block and `check_schedule_density`:

```python
MAX_FIRINGS_PER_AGENT_PER_DAY = 6
MAX_FIRINGS_PER_AGENT_PER_WEEK = 30
MAX_FIRINGS_PER_DAY = 20
MAX_FIRINGS_PER_WEEK = 100
DENSITY_HORIZON_DAYS = 120
```

```python
def _find_window_violation(
    existing_fires: list[datetime],
    new_fires: list[datetime],
    max_per_day: int,
    max_per_week: int,
) -> tuple[str, int, datetime, int] | None:
    """Sliding-window scan. Returns (window_kind, count, window_start, limit)
    for the first violated window containing at least one new fire, else None.
    window_kind is "24h" or "7 days".
    """
    tagged = [(t, False) for t in existing_fires] + [(t, True) for t in new_fires]
    tagged.sort(key=lambda x: x[0])
    fire_times = [t for t, _ in tagged]
    is_new = [flag for _, flag in tagged]
    n = len(fire_times)

    day_delta = timedelta(hours=24)
    week_delta = timedelta(days=7)
    day_end = week_end = 0
    new_in_day = new_in_week = 0

    for i in range(n):
        t = fire_times[i]
        while day_end < n and fire_times[day_end] < t + day_delta:
            if is_new[day_end]:
                new_in_day += 1
            day_end += 1
        if day_end - i > max_per_day and new_in_day > 0:
            return ("24h", day_end - i, t, max_per_day)
        while week_end < n and fire_times[week_end] < t + week_delta:
            if is_new[week_end]:
                new_in_week += 1
            week_end += 1
        if week_end - i > max_per_week and new_in_week > 0:
            return ("7 days", week_end - i, t, max_per_week)
        if is_new[i]:
            new_in_day -= 1
            new_in_week -= 1
    return None


def check_schedule_density(
    store: ScheduleStore,
    history: FiringHistory,
    agent: str,
    new_cron: str,
    one_shot: bool,
    horizon_days: int = DENSITY_HORIZON_DAYS,
) -> str | None:
    """Two-layer density check: per-agent budget first, then global backstop.

    Combines projected future fire times (existing schedules + the proposed
    one) with the last 7 days of non-skipped, non-heartbeat firing history.
    Only windows containing the *new* schedule's fires can reject it.
    """
    now = _now()
    horizon = now + timedelta(days=horizon_days)

    def _project(cron_expr: str, is_one_shot: bool) -> list[datetime]:
        times: list[datetime] = []
        it = croniter(cron_expr, now)
        if is_one_shot:
            nxt = it.get_next(datetime)
            if nxt < horizon:
                times.append(nxt)
        else:
            while True:
                nxt = it.get_next(datetime)
                if nxt >= horizon:
                    break
                times.append(nxt)
        return times

    agent_fires: list[datetime] = []
    global_fires: list[datetime] = []
    for agent_name, agent_entries in store.all().items():
        for e in agent_entries:
            fires = _project(e["cron"], e["one_shot"])
            global_fires.extend(fires)
            if agent_name == agent:
                agent_fires.extend(fires)
    for firing in history.recent(days=7):
        if firing.get("skipped") or firing.get("kind", "schedule") != "schedule":
            continue
        fired_at = datetime.fromisoformat(firing["fired_at"])
        global_fires.append(fired_at)
        if firing["agent"] == agent:
            agent_fires.append(fired_at)

    new_fires = _project(new_cron, one_shot)

    hit = _find_window_violation(
        agent_fires, new_fires, MAX_FIRINGS_PER_AGENT_PER_DAY, MAX_FIRINGS_PER_AGENT_PER_WEEK
    )
    if hit:
        kind, count, start, limit = hit
        return (
            f"Error: adding this schedule would cause {count} of your firings "
            f"within {kind} of {start.strftime('%Y-%m-%d %H:%M')} "
            f"(your per-agent max is {limit}). This counts only your schedules "
            f"and recent firings — spread your schedules further apart or "
            f"delete existing ones first."
        )

    hit = _find_window_violation(
        global_fires, new_fires, MAX_FIRINGS_PER_DAY, MAX_FIRINGS_PER_WEEK
    )
    if hit:
        kind, count, start, limit = hit
        return (
            f"Error: adding this schedule would cause {count} firings "
            f"within {kind} of {start.strftime('%Y-%m-%d %H:%M')} across ALL "
            f"agents (global backstop max {limit}). This is a system-wide "
            f"safety limit — ask the project owner to review scheduling load rather than "
            f"working around it."
        )
    return None
```

Update the call in `_create_schedule` (currently `check_schedule_density(store, history, cron, one_shot)`) to `check_schedule_density(store, history, agent, cron, one_shot)`.

- [ ] **Step 4: Run the full suite**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py`
Expected: all PASS. `tests/test_mcp_server.py` may call `check_schedule_density` or `_create_schedule` — fix any signature fallout there the same way.

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/mcp_server.py bot/tests/test_density.py bot/tests/test_mcp_server.py && git commit -m "feat: per-agent density budgets (6/30) with global backstop (20/100)

Claude-Session: <private-session-url>"
```

---

### Task 5: Heartbeat configuration parsing

Global `heartbeat:` defaults in `agents.yaml`, per-agent partial overrides, merged by `resolve_heartbeat`.

**Files:**
- Modify: `bot/src/claude_assistant/config.py`
- Test: `bot/tests/test_config.py` (append)

**Interfaces:**
- Consumes: nothing new.
- Produces: `HeartbeatConfig` frozen dataclass with `enabled: bool = True`, `median_minutes: int = 90`; `AssistantConfig.heartbeat: dict` and `AgentConfig.heartbeat: dict` (raw partial dicts); `resolve_heartbeat(config: AssistantConfig, name: str) -> HeartbeatConfig` (defaults ← global dict ← agent dict, later wins per-key). Raises `ValueError` at load time for non-bool `enabled`, or `median_minutes` outside 5–720. Task 11 consumes `resolve_heartbeat`.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_config.py` (it writes YAML to `tmp_path` and calls `load_config` — follow the file's existing helper if one exists):

```python
def test_heartbeat_defaults(tmp_path) -> None:
    from claude_assistant.config import load_config, resolve_heartbeat
    p = tmp_path / "agents.yaml"
    p.write_text("agents:\n  main:\n    channel_id: '1'\n")
    cfg = load_config(p)
    hb = resolve_heartbeat(cfg, "main")
    assert hb.enabled is True
    assert hb.median_minutes == 90


def test_heartbeat_global_override(tmp_path) -> None:
    from claude_assistant.config import load_config, resolve_heartbeat
    p = tmp_path / "agents.yaml"
    p.write_text(
        "heartbeat:\n  median_minutes: 120\n"
        "agents:\n  main:\n    channel_id: '1'\n"
    )
    hb = resolve_heartbeat(load_config(p), "main")
    assert hb.median_minutes == 120
    assert hb.enabled is True


def test_heartbeat_agent_overrides_global(tmp_path) -> None:
    from claude_assistant.config import load_config, resolve_heartbeat
    p = tmp_path / "agents.yaml"
    p.write_text(
        "heartbeat:\n  median_minutes: 120\n"
        "agents:\n"
        "  main:\n    channel_id: '1'\n"
        "  analyst:\n"
        "    channel_id: '2'\n"
        "    heartbeat:\n      median_minutes: 45\n"
        "  gaming:\n"
        "    channel_id: '3'\n"
        "    heartbeat:\n      enabled: false\n"
    )
    cfg = load_config(p)
    assert resolve_heartbeat(cfg, "analyst").median_minutes == 45
    assert resolve_heartbeat(cfg, "analyst").enabled is True
    assert resolve_heartbeat(cfg, "gaming").enabled is False
    assert resolve_heartbeat(cfg, "gaming").median_minutes == 120
    assert resolve_heartbeat(cfg, "main").median_minutes == 120


def test_heartbeat_invalid_median_rejected(tmp_path) -> None:
    import pytest
    from claude_assistant.config import load_config
    p = tmp_path / "agents.yaml"
    p.write_text(
        "agents:\n  main:\n    channel_id: '1'\n"
        "    heartbeat:\n      median_minutes: 2\n"
    )
    with pytest.raises(ValueError):
        load_config(p)


def test_heartbeat_invalid_enabled_rejected(tmp_path) -> None:
    import pytest
    from claude_assistant.config import load_config
    p = tmp_path / "agents.yaml"
    p.write_text(
        "heartbeat:\n  enabled: sometimes\n"
        "agents:\n  main:\n    channel_id: '1'\n"
    )
    with pytest.raises(ValueError):
        load_config(p)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_config.py -v`
Expected: new tests FAIL (`ImportError: cannot import name 'resolve_heartbeat'`).

- [ ] **Step 3: Implement in `config.py`**

Add after `_validate_compact_pct`:

```python
def _validate_heartbeat(raw: dict | None, context: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{context}: heartbeat must be a mapping, got {raw!r}")
    out: dict = {}
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ValueError(f"{context}: heartbeat.enabled must be a boolean")
        out["enabled"] = raw["enabled"]
    if "median_minutes" in raw:
        mm = raw["median_minutes"]
        if not isinstance(mm, int) or isinstance(mm, bool) or not (5 <= mm <= 720):
            raise ValueError(
                f"{context}: heartbeat.median_minutes must be an integer "
                f"between 5 and 720, got {mm!r}"
            )
        out["median_minutes"] = mm
    unknown = set(raw) - {"enabled", "median_minutes"}
    if unknown:
        raise ValueError(f"{context}: unknown heartbeat keys {sorted(unknown)}")
    return out


@dataclass(frozen=True)
class HeartbeatConfig:
    enabled: bool = True
    median_minutes: int = 90
```

Add `heartbeat: dict = field(default_factory=dict)` to both `AgentConfig` and `AssistantConfig`. In `load_config`, parse per-agent (`heartbeat=_validate_heartbeat((agent_raw or {}).get("heartbeat"), f"agents.{name}")` in the `AgentConfig(...)` construction) and top-level (`heartbeat=_validate_heartbeat(raw.get("heartbeat"), "top-level")` in the `AssistantConfig(...)` construction).

Add the resolver:

```python
def resolve_heartbeat(config: AssistantConfig, name: str) -> HeartbeatConfig:
    """Effective heartbeat config: defaults ← global ← per-agent, per key."""
    merged: dict = {}
    merged.update(config.heartbeat)
    agent_cfg = config.agents.get(name)
    if agent_cfg:
        merged.update(agent_cfg.heartbeat)
    return HeartbeatConfig(**merged)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_config.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/config.py bot/tests/test_config.py && git commit -m "feat: heartbeat config parsing (global defaults + per-agent overrides)

Claude-Session: <private-session-url>"
```

---

### Task 6: `heartbeat.py` — interval drawing and quiet hours

The randomized-cadence core: lognormal interval draw clamped to [30 min, 3 h], and quiet-window displacement past 6 AM. Pure functions with an injectable `rng` for deterministic tests (same pattern as `scheduler.py`'s jitter functions).

**Files:**
- Create: `bot/src/claude_assistant/heartbeat.py`
- Test: `bot/tests/test_heartbeat.py` (new)

**Interfaces:**
- Consumes: nothing project-internal.
- Produces: module constants `HEARTBEAT_MIN_INTERVAL_S = 1800`, `HEARTBEAT_MAX_INTERVAL_S = 10800`, `HEARTBEAT_SIGMA = 0.5`, `HEARTBEAT_SKIP_PROB = 0.20`, `MAX_HEARTBEAT_ESCALATIONS_PER_DAY = 4`, `TRIAGE_TIMEOUT_S = 60.0`, `DEFAULT_TRIAGE_MODEL = "claude-haiku-4-5-20251001"`; `draw_interval_s(median_minutes: int, rng=random) -> float`; `apply_quiet_hours(when: datetime, rng=random) -> datetime`. Tasks 7–9 build in this same file.

- [ ] **Step 1: Write the failing tests**

```python
# bot/tests/test_heartbeat.py
import random
from datetime import datetime

from claude_assistant.heartbeat import (
    HEARTBEAT_MAX_INTERVAL_S,
    HEARTBEAT_MIN_INTERVAL_S,
    apply_quiet_hours,
    draw_interval_s,
)


def test_interval_within_clamps() -> None:
    rng = random.Random(42)
    for _ in range(500):
        s = draw_interval_s(90, rng=rng)
        assert HEARTBEAT_MIN_INTERVAL_S <= s <= HEARTBEAT_MAX_INTERVAL_S


def test_interval_varies() -> None:
    rng = random.Random(42)
    draws = {round(draw_interval_s(90, rng=rng)) for _ in range(50)}
    assert len(draws) > 40  # essentially all distinct — no fixed cadence


def test_interval_scales_with_median() -> None:
    rng = random.Random(42)
    small = sorted(draw_interval_s(45, rng=rng) for _ in range(500))[250]
    rng = random.Random(42)
    large = sorted(draw_interval_s(180, rng=rng) for _ in range(500))[250]
    assert small < large


def test_quiet_hours_untouched_outside_window() -> None:
    rng = random.Random(1)
    t = datetime(2026, 8, 14, 14, 30)
    assert apply_quiet_hours(t, rng=rng) == t
    edge_1am = datetime(2026, 8, 14, 1, 30)
    assert apply_quiet_hours(edge_1am, rng=rng) == edge_1am  # 1 AM hour allowed


def test_quiet_hours_pushes_past_six() -> None:
    rng = random.Random(1)
    for hour in (2, 3, 4, 5):
        t = datetime(2026, 8, 14, hour, 15)
        out = apply_quiet_hours(t, rng=rng)
        assert out.date() == t.date()
        assert out.hour >= 6
        assert out.hour < 8  # 6 AM + up to ~1h jitter


def test_quiet_hours_result_is_jittered() -> None:
    rng = random.Random(7)
    t = datetime(2026, 8, 14, 3, 0)
    outs = {apply_quiet_hours(t, rng=rng) for _ in range(20)}
    assert len(outs) > 15  # not a fixed 6:00 landing
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: FAIL — module doesn't exist.

- [ ] **Step 3: Implement**

```python
# bot/src/claude_assistant/heartbeat.py
"""Randomized per-agent heartbeat lane.

Design: docs/superpowers/specs/2026-08-13-scheduling-v2-design.md.

No cron expressions here by design — every next-beat time is drawn fresh from
a lognormal distribution, a skip roll makes streaks impossible, and the quiet
window (hours 2-5, matching the schedule lane's nighttime rule) displaces
draws past 6 AM with fresh jitter. Next-beat times are held in memory only;
a restart re-draws rather than resumes.

The interval clamps are env-overridable (CLAUB_HEARTBEAT_MIN_INTERVAL_S /
CLAUB_HEARTBEAT_MAX_INTERVAL_S) so empirical soak tests can compress time;
production leaves them unset.
"""
from __future__ import annotations

import logging
import math
import os
import random
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

HEARTBEAT_MIN_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MIN_INTERVAL_S", 30 * 60))
HEARTBEAT_MAX_INTERVAL_S = int(os.environ.get("CLAUB_HEARTBEAT_MAX_INTERVAL_S", 3 * 3600))
HEARTBEAT_SIGMA = 0.5
HEARTBEAT_SKIP_PROB = 0.20
MAX_HEARTBEAT_ESCALATIONS_PER_DAY = 4
TRIAGE_TIMEOUT_S = 60.0
DEFAULT_TRIAGE_MODEL = "claude-haiku-4-5-20251001"

# Quiet window shared with the schedule lane: hours 2-5 blocked, 1 and 6 allowed.
_QUIET_HOURS = range(2, 6)


def draw_interval_s(median_minutes: int, rng: random.Random = random) -> float:
    """Lognormal interval around *median_minutes*, clamped to [30 min, 3 h]."""
    mu = math.log(median_minutes * 60)
    raw = rng.lognormvariate(mu, HEARTBEAT_SIGMA)
    return min(max(raw, HEARTBEAT_MIN_INTERVAL_S), HEARTBEAT_MAX_INTERVAL_S)


def apply_quiet_hours(when: datetime, rng: random.Random = random) -> datetime:
    """Displace a drawn beat time out of the 2-5 AM window, past 6 AM + jitter."""
    if when.hour not in _QUIET_HOURS:
        return when
    six_am = when.replace(hour=6, minute=0, second=0, microsecond=0)
    return six_am + timedelta(seconds=rng.uniform(0, 3600))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/heartbeat.py bot/tests/test_heartbeat.py && git commit -m "feat: heartbeat interval drawing with clamps, skips constant, quiet hours

Claude-Session: <private-session-url>"
```

---

### Task 7: `heartbeat.py` — checklist reading, state bundle, triage prompt/parse

The pure-data half of Tier 1: detect an effectively-empty `HEARTBEAT.md` (no model call), render the injected state bundle, build the triage prompt, and parse triage output with the fail-silent contract.

**Files:**
- Modify: `bot/src/claude_assistant/heartbeat.py`
- Test: `bot/tests/test_heartbeat.py` (append)

**Interfaces:**
- Consumes: constants from Task 6.
- Produces: `read_checklist(workspace: Path) -> str | None` (None when missing or only headings/comments/fence markers); `render_state_bundle(now: datetime, pending: list[dict], last_fired: str | None) -> str`; `build_triage_prompt(agent: str, checklist: str, state_bundle: str) -> str`; `parse_triage_output(text: str) -> tuple[bool, str]` (`(True, reason)` only for a well-formed `WAKE: reason`; anything else `(False, "")`, logging a warning when non-empty output was malformed). Task 9 consumes all four.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_heartbeat.py`:

```python
from datetime import datetime
from pathlib import Path

from claude_assistant.heartbeat import (
    build_triage_prompt,
    parse_triage_output,
    read_checklist,
    render_state_bundle,
)


def test_read_checklist_missing(tmp_path: Path) -> None:
    assert read_checklist(tmp_path) is None


def test_read_checklist_empty_and_structural_only(tmp_path: Path) -> None:
    (tmp_path / "HEARTBEAT.md").write_text("")
    assert read_checklist(tmp_path) is None
    (tmp_path / "HEARTBEAT.md").write_text("# Checklist\n\n## Section\n```\n```\n<!-- note -->\n")
    assert read_checklist(tmp_path) is None


def test_read_checklist_with_content(tmp_path: Path) -> None:
    (tmp_path / "HEARTBEAT.md").write_text("# Checklist\n- Thursday: check Epic free games\n")
    content = read_checklist(tmp_path)
    assert content is not None and "Epic" in content


def test_render_state_bundle_includes_schedules_and_times() -> None:
    now = datetime(2026, 8, 14, 15, 0)
    pending = [{"id": "a1", "cron": "0 9 20 8 *", "prompt": "do the thing " * 20, "one_shot": True}]
    out = render_state_bundle(now, pending, last_fired="2026-08-13T14:05:00")
    assert "0 9 20 8 *" in out
    assert "2026-08-13" in out
    assert "Thursday" in out or "2026-08-14" in out
    # prompts are truncated so the bundle stays slim
    assert "do the thing do the thing do the thing do the thing do the thing do the thing do the thing" not in out


def test_render_state_bundle_no_schedules() -> None:
    out = render_state_bundle(datetime(2026, 8, 14, 15, 0), [], last_fired=None)
    assert "none" in out.lower()


def test_build_triage_prompt_contains_contract() -> None:
    prompt = build_triage_prompt("analyst", "- check X", "state here")
    assert "OK" in prompt and "WAKE:" in prompt
    assert "- check X" in prompt and "state here" in prompt
    assert "analyst" in prompt


def test_parse_triage_ok() -> None:
    assert parse_triage_output("OK") == (False, "")
    assert parse_triage_output("  OK\n") == (False, "")


def test_parse_triage_wake() -> None:
    wake, reason = parse_triage_output("WAKE: chain is dead, rebuild it")
    assert wake is True and reason == "chain is dead, rebuild it"


def test_parse_triage_malformed_is_silent_ok(caplog) -> None:
    import logging
    with caplog.at_level(logging.WARNING):
        assert parse_triage_output("I think everything is fine!") == (False, "")
    assert any("triage" in r.message.lower() for r in caplog.records)


def test_parse_triage_empty_wake_reason_is_ok() -> None:
    assert parse_triage_output("WAKE:") == (False, "")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: new tests FAIL with ImportError.

- [ ] **Step 3: Implement**

Append to `bot/src/claude_assistant/heartbeat.py` (add `from pathlib import Path` to imports):

```python
def read_checklist(workspace: Path) -> str | None:
    """Return HEARTBEAT.md content, or None if missing or effectively empty.

    Effectively empty = only blank lines, headings, fence markers, or HTML
    comments — an empty checklist must cost zero model calls.
    """
    path = workspace / "HEARTBEAT.md"
    try:
        text = path.read_text()
    except (FileNotFoundError, OSError):
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "```", "<!--", "-->")):
            continue
        return text
    return None


def render_state_bundle(
    now: datetime, pending: list[dict], last_fired: str | None
) -> str:
    """Render the injected state the triage model sees (kept deliberately slim)."""
    lines = [f"Current time: {now.strftime('%A, %B %d, %Y at %I:%M %p')}"]
    if pending:
        lines.append("Pending schedules:")
        for e in pending:
            prompt_head = " ".join(e["prompt"].split())[:80]
            shot = "one-shot" if e.get("one_shot") else "recurring"
            lines.append(f"- [{shot}] `{e['cron']}` — {prompt_head}")
    else:
        lines.append("Pending schedules: none")
    lines.append(f"Last scheduled firing: {last_fired or 'none on record'}")
    return "\n".join(lines)


def build_triage_prompt(agent: str, checklist: str, state_bundle: str) -> str:
    return (
        f"You are a heartbeat triage check for the assistant agent {agent!r}. "
        f"You cannot use tools, browse, or do work — your only job is deciding "
        f"whether the real agent should be woken to look at something now.\n\n"
        f"Current state:\n{state_bundle}\n\n"
        f"The agent's own checklist:\n{checklist}\n\n"
        f"If, given the current time and state, some checklist item warrants "
        f"the agent's attention now, reply with exactly one line:\n"
        f"WAKE: <one-line reason>\n"
        f"Otherwise reply with exactly:\nOK\n"
        f"Reply with nothing else. When unsure, reply OK."
    )


def parse_triage_output(text: str) -> tuple[bool, str]:
    """Parse triage output. Malformed output fails silent (treated as OK)."""
    stripped = text.strip()
    if stripped == "OK":
        return (False, "")
    if stripped.startswith("WAKE:"):
        reason = stripped[len("WAKE:"):].strip().splitlines()[0] if stripped[len("WAKE:"):].strip() else ""
        if reason:
            return (True, reason)
        return (False, "")
    if stripped:
        log.warning("Malformed triage output treated as OK: %r", stripped[:200])
    return (False, "")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/heartbeat.py bot/tests/test_heartbeat.py && git commit -m "feat: heartbeat checklist reading, state bundle, triage prompt/parse

Claude-Session: <private-session-url>"
```

---

### Task 8: `heartbeat.py` — triage subprocess

Run `claude -p <prompt> --model <model>` as a one-shot subprocess with a 60 s timeout, cwd pointed at a neutral directory (NOT the agent workspace — that would pull in the workspace CLAUde.md bootstrap the spec excludes). Returns raw stdout or None on any failure.

**Files:**
- Modify: `bot/src/claude_assistant/heartbeat.py`
- Test: `bot/tests/test_heartbeat.py` (append)

**Interfaces:**
- Consumes: `TRIAGE_TIMEOUT_S` from Task 6.
- Produces: `async run_triage(prompt: str, model: str, timeout_s: float = TRIAGE_TIMEOUT_S, cwd: Path | None = None) -> str | None`. Task 9 consumes it. Tests monkeypatch `asyncio.create_subprocess_exec`, so no real CLI is needed.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_heartbeat.py`:

```python
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from claude_assistant.heartbeat import run_triage


def _fake_proc(stdout: bytes = b"OK\n", returncode: int = 0, hang: bool = False):
    proc = AsyncMock()
    if hang:
        async def _never():
            await asyncio.sleep(3600)
        proc.communicate = AsyncMock(side_effect=_never)
    else:
        proc.communicate = AsyncMock(return_value=(stdout, b""))
    proc.returncode = returncode
    proc.kill = lambda: None
    proc.wait = AsyncMock(return_value=returncode)
    return proc


@pytest.mark.asyncio
async def test_run_triage_returns_stdout() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"WAKE: x\n"))) as spawn:
        out = await run_triage("prompt", model="claude-haiku-4-5-20251001")
    assert out == "WAKE: x\n"
    argv = spawn.call_args.args
    assert argv[0] == "claude" and "-p" in argv and "--model" in argv


@pytest.mark.asyncio
async def test_run_triage_nonzero_exit_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(b"", returncode=1))):
        assert await run_triage("prompt", model="m") is None


@pytest.mark.asyncio
async def test_run_triage_timeout_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=_fake_proc(hang=True))):
        assert await run_triage("prompt", model="m", timeout_s=0.05) is None


@pytest.mark.asyncio
async def test_run_triage_spawn_failure_returns_none() -> None:
    with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("no claude"))):
        assert await run_triage("prompt", model="m") is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: new tests FAIL with ImportError.

- [ ] **Step 3: Implement**

Append to `bot/src/claude_assistant/heartbeat.py` (add `import asyncio` and `import tempfile` to imports):

```python
async def run_triage(
    prompt: str,
    model: str,
    timeout_s: float = TRIAGE_TIMEOUT_S,
    cwd: Path | None = None,
) -> str | None:
    """Run the one-shot triage subprocess. Returns raw stdout, or None on failure.

    cwd defaults to the system temp dir so the CLI picks up no workspace
    CLAUDE.md bootstrap — triage context stays slim by construction.
    """
    workdir = cwd or Path(tempfile.gettempdir())
    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt, "--model", model,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workdir,
        )
    except Exception:
        log.warning("Failed to spawn heartbeat triage process", exc_info=True)
        return None
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        log.warning("Heartbeat triage timed out after %.0fs", timeout_s)
        proc.kill()
        await proc.wait()
        return None
    if proc.returncode != 0:
        log.warning(
            "Heartbeat triage exited %s: %s", proc.returncode, stderr.decode()[:300]
        )
        return None
    return stdout.decode()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/heartbeat.py bot/tests/test_heartbeat.py && git commit -m "feat: heartbeat triage subprocess runner (claude -p, 60s timeout, fail-silent)

Claude-Session: <private-session-url>"
```

---

### Task 9: `heartbeat.py` — `HeartbeatLoop` orchestration

Ties it together: skip roll → Tier 0 (dead chain) → Tier 1 (checklist triage) → escalation with cap. One instance per agent; `beat()` is a single cycle extracted for tests, `run()` loops forever drawing intervals.

**Files:**
- Modify: `bot/src/claude_assistant/heartbeat.py`
- Test: `bot/tests/test_heartbeat.py` (append)

**Interfaces:**
- Consumes: everything from Tasks 6–8; `ScheduleStore.list(agent)`; `FiringHistory.recent_for_agent(agent, days, kind)` and `count_recent_kind(agent, kind, hours)` and `record(..., kind=...)` from Task 3.
- Produces:
  ```python
  class HeartbeatLoop:
      def __init__(
          self,
          agent_name: str,
          median_minutes: int,
          store: ScheduleStore,
          history: FiringHistory,
          workspace: Path,
          escalate: Callable[[str, str], Awaitable[None]],   # (agent, reason)
          is_declined: Callable[[str], bool] = lambda a: False,
          model: str = DEFAULT_TRIAGE_MODEL,
          rng: random.Random = random,
      ) -> None: ...
      async def beat(self) -> None: ...   # one cycle (no skip roll — run() rolls)
      async def run(self) -> None: ...    # forever: sleep drawn interval, roll skip, beat
  ```
  Task 11 constructs these and passes `bot._handle_heartbeat_escalation` as `escalate` and membership in `bot._chain_declined` as `is_declined`.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_heartbeat.py`:

```python
from claude_assistant.firing_history import FiringHistory
from claude_assistant.heartbeat import HeartbeatLoop
from claude_assistant.schedule_store import ScheduleStore


@pytest.fixture
def hb_env(tmp_path: Path):
    store = ScheduleStore(tmp_path / "schedules.json")
    history = FiringHistory(tmp_path / "history.json")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    escalate = AsyncMock()
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=store, history=history,
        workspace=workspace, escalate=escalate,
    )
    return store, history, workspace, escalate, loop


@pytest.mark.asyncio
async def test_beat_dead_chain_escalates(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)  # fired, nothing pending
    await loop.beat()
    escalate.assert_awaited_once()
    agent, reason = escalate.await_args.args
    assert agent == "main" and "chain" in reason.lower()
    # escalation recorded with heartbeat kind
    assert history.count_recent_kind("main", "heartbeat", hours=24) == 1


@pytest.mark.asyncio
async def test_beat_live_chain_no_checklist_is_free(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock()) as triage:
        await loop.beat()
    escalate.assert_not_awaited()
    triage.assert_not_awaited()  # no HEARTBEAT.md -> zero model calls


@pytest.mark.asyncio
async def test_beat_no_history_no_escalation(hb_env) -> None:
    # Agent that has never fired (no chain to be dead) stays quiet.
    store, history, workspace, escalate, loop = hb_env
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_declined_agent_not_poked(hb_env) -> None:
    store, history, workspace, escalate, _ = hb_env
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)
    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=store, history=history,
        workspace=workspace, escalate=escalate, is_declined=lambda a: True,
    )
    await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_checklist_wake_escalates(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- Thursdays: check the thing\n")
    with patch(
        "claude_assistant.heartbeat.run_triage",
        AsyncMock(return_value="WAKE: it is Thursday, check the thing"),
    ):
        await loop.beat()
    escalate.assert_awaited_once()
    assert "Thursday" in escalate.await_args.args[1]


@pytest.mark.asyncio
async def test_beat_checklist_ok_stays_silent(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- something\n")
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock(return_value="OK")):
        await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_beat_triage_failure_abandons_beat(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    (workspace / "HEARTBEAT.md").write_text("- something\n")
    with patch("claude_assistant.heartbeat.run_triage", AsyncMock(return_value=None)):
        await loop.beat()
    escalate.assert_not_awaited()


@pytest.mark.asyncio
async def test_escalation_cap_drops_fifth(hb_env) -> None:
    store, history, workspace, escalate, loop = hb_env
    for _ in range(4):
        history.record("main", "heartbeat", "", "r", one_shot=True, kind="heartbeat")
    history.record("main", "s1", "0 9 * * *", "p", one_shot=True)  # dead chain
    await loop.beat()
    escalate.assert_not_awaited()  # capped
    assert history.count_recent_kind("main", "heartbeat", hours=24) == 4  # not recorded


@pytest.mark.asyncio
async def test_run_skip_roll_skips_beat() -> None:
    # rng.random() < 0.20 -> skip: beat() must not be called for that cycle.
    class FixedRng(random.Random):
        def random(self):
            return 0.0  # always below skip prob

        def lognormvariate(self, mu, sigma):
            return 60.0  # fixed interval; must override — the base class's
                         # implementation would loop forever with random()==0.0

        def uniform(self, a, b):
            return a

    loop = HeartbeatLoop(
        agent_name="main", median_minutes=90, store=MagicMock(), history=MagicMock(),
        workspace=Path("/nonexistent"), escalate=AsyncMock(), rng=FixedRng(),
    )
    loop.beat = AsyncMock()
    with patch("claude_assistant.heartbeat.asyncio.sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])):
        with pytest.raises(asyncio.CancelledError):
            await loop.run()
    loop.beat.assert_not_awaited()
```

Add `from unittest.mock import MagicMock` to the test file's imports if not present.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: new tests FAIL with ImportError.

- [ ] **Step 3: Implement `HeartbeatLoop`**

Append to `bot/src/claude_assistant/heartbeat.py` (add `from collections.abc import Awaitable, Callable`, `from claude_assistant.firing_history import FiringHistory`, `from claude_assistant.schedule_store import ScheduleStore` to imports):

```python
class HeartbeatLoop:
    """One randomized heartbeat loop for one agent.

    run() sleeps a freshly drawn interval each cycle, rolls the skip die, and
    on a non-skip runs beat(): Tier 0 code checks, then Tier 1 checklist
    triage, escalating into the agent's real session via the injected
    callback. Never raises out of run() except CancelledError.
    """

    def __init__(
        self,
        agent_name: str,
        median_minutes: int,
        store: ScheduleStore,
        history: FiringHistory,
        workspace: Path,
        escalate: Callable[[str, str], Awaitable[None]],
        is_declined: Callable[[str], bool] = lambda agent: False,
        model: str = DEFAULT_TRIAGE_MODEL,
        rng: random.Random = random,
    ) -> None:
        self.agent_name = agent_name
        self.median_minutes = median_minutes
        self._store = store
        self._history = history
        self._workspace = workspace
        self._escalate = escalate
        self._is_declined = is_declined
        self._model = model
        self._rng = rng

    async def run(self) -> None:
        while True:
            interval = draw_interval_s(self.median_minutes, rng=self._rng)
            fire_at = apply_quiet_hours(
                datetime.now() + timedelta(seconds=interval), rng=self._rng
            )
            await asyncio.sleep(max((fire_at - datetime.now()).total_seconds(), 0))
            if self._rng.random() < HEARTBEAT_SKIP_PROB:
                log.info("Heartbeat skip for %s", self.agent_name)
                continue
            try:
                await self.beat()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Heartbeat beat failed for %s", self.agent_name)

    async def beat(self) -> None:
        # --- Tier 0: free code checks ---
        pending = self._store.list(self.agent_name)
        recent_schedule_fires = self._history.recent_for_agent(
            self.agent_name, days=7, kind="schedule"
        )
        if (
            recent_schedule_fires
            and not pending
            and not self._is_declined(self.agent_name)
        ):
            last = max(e["fired_at"] for e in recent_schedule_fires)
            await self._try_escalate(
                f"schedule chain is dead — last fired {last}, nothing pending. "
                f"Review your memory and rebuild your check-in schedule if you "
                f"still have ongoing work."
            )
            return

        # --- Tier 1: checklist triage (only if a real checklist exists) ---
        checklist = read_checklist(self._workspace)
        if checklist is None:
            return
        bundle = render_state_bundle(
            datetime.now(),
            pending,
            max((e["fired_at"] for e in recent_schedule_fires), default=None),
        )
        raw = await run_triage(
            build_triage_prompt(self.agent_name, checklist, bundle), self._model
        )
        if raw is None:
            return  # triage failed — abandon the beat, fail silent
        wake, reason = parse_triage_output(raw)
        if wake:
            await self._try_escalate(reason)

    async def _try_escalate(self, reason: str) -> None:
        count = self._history.count_recent_kind(self.agent_name, "heartbeat", hours=24)
        if count >= MAX_HEARTBEAT_ESCALATIONS_PER_DAY:
            log.warning(
                "Heartbeat escalation for %s dropped (cap %d/24h reached): %s",
                self.agent_name, MAX_HEARTBEAT_ESCALATIONS_PER_DAY, reason,
            )
            return
        self._history.record(
            self.agent_name, "heartbeat", "", reason, one_shot=True, kind="heartbeat"
        )
        await self._escalate(self.agent_name, reason)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_heartbeat.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/heartbeat.py bot/tests/test_heartbeat.py && git commit -m "feat: HeartbeatLoop — tier 0/1 orchestration with skip roll and escalation cap

Claude-Session: <private-session-url>"
```

---

### Task 10: Chain guard + heartbeat escalation handler in `discord_bot.py`

Two bot methods: `_handle_heartbeat_escalation` (mirrors `_handle_scheduled` with a `[heartbeat — current time: …]` prefix) and `_chain_guard` (auto-creates a fallback one-shot when a firing leaves an agent with zero pending schedules, with declined-continuation stand-down).

**Files:**
- Modify: `bot/src/claude_assistant/discord_bot.py` (`__init__` state, `_handle_scheduled` lines ~481–512, new methods)
- Test: `bot/tests/test_discord_bot.py` (append)

**Interfaces:**
- Consumes: `ScheduleStore.list/create`, `Scheduler.add_job`, `FiringHistory` (existing), `_notify_channel`, `_send_with_restart`, `_deliver_result` (existing bot internals).
- Produces: `async AssistantBot._handle_heartbeat_escalation(agent_name: str, reason: str) -> None` (Task 11 passes it to `HeartbeatLoop`); `async AssistantBot._chain_guard(agent_name: str, fired_prompt: str) -> None`; `AssistantBot._chain_declined: set[str]` (Task 11's `is_declined` closure reads it). Chain-guard prompts start with the literal marker `[chain-guard]`.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_discord_bot.py` (the `bot` fixture already exists; give it a scheduler + history via direct attribute setup as below):

```python
def _wire_schedule_state(bot: AssistantBot, tmp_path: Path) -> None:
    from claude_assistant.firing_history import FiringHistory
    from claude_assistant.scheduler import Scheduler
    bot.firing_history = FiringHistory(tmp_path / "history.json")
    bot._scheduler = Scheduler(bot.schedule_store, AsyncMock(), history=bot.firing_history)


@pytest.mark.asyncio
async def test_chain_guard_creates_fallback_one_shot(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._notify_channel = AsyncMock()
    await bot._chain_guard("main", "[scheduled — current time: x] normal task")
    entries = bot.schedule_store.list("main")
    assert len(entries) == 1
    assert entries[0]["one_shot"] is True
    assert entries[0]["prompt"].startswith("[chain-guard]")
    bot._notify_channel.assert_awaited_once()


@pytest.mark.asyncio
async def test_chain_guard_fallback_time_is_bounded_and_outside_quiet(bot: AssistantBot, tmp_path: Path) -> None:
    from datetime import datetime, timedelta
    from croniter import croniter
    _wire_schedule_state(bot, tmp_path)
    bot._notify_channel = AsyncMock()
    for i in range(30):
        bot.schedule_store._data.clear()
        await bot._chain_guard("main", "[scheduled] t")
        cron = bot.schedule_store.list("main")[0]["cron"]
        fire = croniter(cron, datetime.now()).get_next(datetime)
        assert fire <= datetime.now() + timedelta(days=367)  # parses to a real future time
        assert not (2 <= fire.hour <= 5)


@pytest.mark.asyncio
async def test_chain_guard_noop_when_schedules_exist(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._notify_channel = AsyncMock()
    bot.schedule_store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    await bot._chain_guard("main", "[scheduled] t")
    assert len(bot.schedule_store.list("main")) == 1
    bot._notify_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_chain_guard_declined_after_guard_firing_produces_nothing(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._notify_channel = AsyncMock()
    # A chain-guard firing just completed and the agent created no successor:
    await bot._chain_guard("main", "[scheduled — current time: x] [chain-guard] Your schedule chain ended")
    assert bot.schedule_store.list("main") == []
    assert "main" in bot._chain_declined
    # Subsequent ordinary guard calls stay stood down:
    await bot._chain_guard("main", "[scheduled] whatever")
    assert bot.schedule_store.list("main") == []


@pytest.mark.asyncio
async def test_chain_guard_declined_clears_when_agent_reschedules(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._notify_channel = AsyncMock()
    bot._chain_declined.add("main")
    bot.schedule_store.create("main", cron="0 9 20 12 *", prompt="next", one_shot=True)
    await bot._chain_guard("main", "[scheduled] t")
    assert "main" not in bot._chain_declined


@pytest.mark.asyncio
async def test_handle_scheduled_runs_chain_guard(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._chain_guard = AsyncMock()
    bot._send_with_restart = AsyncMock(return_value="[NO_POST] done")
    channel = MagicMock()
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=__import__("discord").TextChannel)
    await bot._handle_scheduled("main", "[scheduled] prompt")
    bot._chain_guard.assert_awaited_once_with("main", "[scheduled] prompt")


@pytest.mark.asyncio
async def test_heartbeat_escalation_prefixes_and_delivers(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._chain_guard = AsyncMock()
    bot._deliver_result = AsyncMock()
    bot._send_with_restart = AsyncMock(return_value="on it")
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=__import__("discord").TextChannel)
    await bot._handle_heartbeat_escalation("main", "chain is dead")
    sent = bot._send_with_restart.await_args.args[1]
    assert sent.startswith("[heartbeat — current time:")
    assert "chain is dead" in sent
    bot._deliver_result.assert_awaited_once()
    bot._chain_guard.assert_awaited_once()


@pytest.mark.asyncio
async def test_heartbeat_escalation_respects_no_post(bot: AssistantBot, tmp_path: Path) -> None:
    _wire_schedule_state(bot, tmp_path)
    bot._chain_guard = AsyncMock()
    bot._deliver_result = AsyncMock()
    bot._send_with_restart = AsyncMock(return_value="[NO_POST] nothing to say")
    bot._client = MagicMock()
    bot._client.get_channel.return_value = MagicMock(spec=__import__("discord").TextChannel)
    await bot._handle_heartbeat_escalation("main", "reason")
    bot._deliver_result.assert_not_awaited()
```

Note for the implementer: the `spec=discord.TextChannel` MagicMock satisfies the `isinstance(channel, discord.TextChannel)` guard. Import `discord` at the top of the test file normally if `__import__` reads awkwardly.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_discord_bot.py -v`
Expected: new tests FAIL (`AttributeError: _chain_guard` / `_chain_declined` / `_handle_heartbeat_escalation`).

- [ ] **Step 3: Implement in `discord_bot.py`**

In `__init__`, next to `self._reaped`: add

```python
        self._chain_declined: set[str] = set()  # agents that opted out of chain continuation
```

Add the constant near the top of the class (after `DELIVER_TIMEOUT_S`):

```python
    CHAIN_GUARD_MARKER = "[chain-guard]"
```

In `_handle_scheduled`, add chain-guard calls: after the `except RuntimeError` branch's `channel.send`, add `await self._chain_guard(agent_name, prompt)` before `return`; and after the try/except block succeeds (right before the `[NO_POST]` check), add `await self._chain_guard(agent_name, prompt)`. The auth-error branch does *not* chain-guard (system-wide failure).

Add the new methods after `_handle_scheduled`:

```python
    async def _chain_guard(self, agent_name: str, fired_prompt: str) -> None:
        """Keep one-shot chains alive: if a firing left the agent with zero
        pending schedules, auto-create a randomized fallback one-shot.

        Stand-down: if the firing that just completed *was* a chain-guard
        firing and the agent still created no successor, the agent has
        declined continuation — the guard stays quiet until the agent next
        creates a schedule by itself.
        """
        if self.schedule_store.list(agent_name):
            self._chain_declined.discard(agent_name)
            return
        if agent_name in self._chain_declined:
            return
        if self.CHAIN_GUARD_MARKER in fired_prompt:
            log.info("Agent %s declined chain continuation — guard standing down", agent_name)
            self._chain_declined.add(agent_name)
            return

        fire_at = self._draw_chain_guard_time()
        cron = f"{fire_at.minute} {fire_at.hour} {fire_at.day} {fire_at.month} *"
        prompt = (
            f"{self.CHAIN_GUARD_MARKER} Your schedule chain ended without a "
            f"successor. Review your memory and decide your own next check-in "
            f"cadence: create the one-shot(s) you actually need, or reply "
            f"[NO_POST] without creating any if you genuinely have no ongoing work."
        )
        async with self.schedule_store.lock:
            entry = self.schedule_store.create(
                agent_name, cron=cron, prompt=prompt, one_shot=True
            )
            self._scheduler.add_job(agent_name, entry["id"], cron, prompt, one_shot=True)
        log.info(
            "Chain guard for %s: scheduled fallback %s at %s",
            agent_name, entry["id"], fire_at.strftime("%Y-%m-%d %H:%M"),
        )
        await self._notify_channel(
            agent_name,
            f"Chain guard: no next check-in was scheduled — added a fallback "
            f"one-shot for {fire_at.strftime('%A %b %d, %I:%M %p')}.",
        )

    def _draw_chain_guard_time(self):
        """Random fallback time 4-20h ahead, redrawn out of the quiet window."""
        from datetime import datetime, timedelta

        from claude_assistant.heartbeat import apply_quiet_hours

        when = datetime.now() + timedelta(hours=random.uniform(4, 20))
        return apply_quiet_hours(when)

    async def _handle_heartbeat_escalation(self, agent_name: str, reason: str) -> None:
        """Inject a heartbeat WAKE into the agent's normal session."""
        agent_config = self.config.agents.get(agent_name)
        if not agent_config:
            return
        channel = self._client.get_channel(int(agent_config.channel_id))
        if not channel or not isinstance(channel, discord.TextChannel):
            log.error("Channel not found for agent %s", agent_name)
            return

        now = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")
        prompt = f"[heartbeat — current time: {now}] {reason}"
        try:
            result = await self._send_with_restart(agent_name, prompt)
        except AuthenticationError:
            log.error("Claude authentication failed for heartbeat on %s", agent_name)
            return
        except RuntimeError:
            log.exception("Heartbeat escalation failed for %s", agent_name)
            return

        process = self._processes.get(agent_name)
        if process and process.session_id:
            self.sessions.set(agent_name, process.session_id)

        await self._chain_guard(agent_name, prompt)

        if "[NO_POST]" in result:
            log.info("Agent %s opted out of posting (heartbeat)", agent_name)
            return
        await self._deliver_result(channel, agent_name, result)
```

Add `from datetime import datetime` to `discord_bot.py`'s imports (top of file) if not already present.

- [ ] **Step 4: Run the full suite**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/discord_bot.py bot/tests/test_discord_bot.py && git commit -m "feat: chain guard + heartbeat escalation handler in AssistantBot

Claude-Session: <private-session-url>"
```

---

### Task 11: Wire heartbeat loops into bot lifecycle

Start one `HeartbeatLoop` task per heartbeat-enabled agent in `setup_hook`; cancel them in `shutdown`. Model comes from `CLAUB_HEARTBEAT_MODEL` env or the default.

**Files:**
- Modify: `bot/src/claude_assistant/discord_bot.py` (`__init__`, `setup_hook` in `_setup_events` lines ~185–196, `shutdown` lines ~801–820)
- Test: `bot/tests/test_discord_bot.py` (append)

**Interfaces:**
- Consumes: `HeartbeatLoop` (Task 9), `resolve_heartbeat` (Task 5), `_handle_heartbeat_escalation` + `_chain_declined` (Task 10).
- Produces: `AssistantBot._heartbeat_tasks: dict[str, asyncio.Task]`.

- [ ] **Step 1: Write the failing tests**

Append to `bot/tests/test_discord_bot.py`:

```python
@pytest.mark.asyncio
async def test_setup_hook_starts_heartbeat_tasks(bot: AssistantBot) -> None:
    with patch.object(bot, "_start_mcp_server", new=AsyncMock()):
        await bot._client.setup_hook()
    try:
        assert set(bot._heartbeat_tasks) == {"main", "journalist"}
        for task in bot._heartbeat_tasks.values():
            assert not task.done()
    finally:
        await bot.shutdown()
    assert all(t.cancelled() or t.done() for t in bot._heartbeat_tasks.values())


@pytest.mark.asyncio
async def test_heartbeat_disabled_agent_gets_no_task(config, tmp_path: Path) -> None:
    from dataclasses import replace
    from claude_assistant.schedule_store import ScheduleStore
    cfg = AssistantConfig(
        agents={
            "main": AgentConfig(channel_id="100"),
            "journalist": AgentConfig(channel_id="200", heartbeat={"enabled": False}),
        },
    )
    bot = AssistantBot(
        config=cfg,
        workspaces_dir=tmp_path / "workspaces",
        session_store=MagicMock(),
        schedule_store=ScheduleStore(tmp_path / "schedules.json"),
    )
    with patch.object(bot, "_start_mcp_server", new=AsyncMock()):
        await bot._client.setup_hook()
    try:
        assert set(bot._heartbeat_tasks) == {"main"}
    finally:
        await bot.shutdown()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/test_discord_bot.py -v`
Expected: new tests FAIL (`AttributeError: _heartbeat_tasks`).

- [ ] **Step 3: Implement**

In `discord_bot.py` imports, add:

```python
from claude_assistant.config import AssistantConfig, parse_agent_file, resolve_heartbeat
from claude_assistant.heartbeat import DEFAULT_TRIAGE_MODEL, HeartbeatLoop
```

In `__init__`, next to the other task attributes: `self._heartbeat_tasks: dict[str, asyncio.Task] = {}`.

In `setup_hook` (inside `_setup_events`), after `self._mcp_server_task = asyncio.create_task(...)`:

```python
            triage_model = os.environ.get("CLAUB_HEARTBEAT_MODEL", DEFAULT_TRIAGE_MODEL)
            for name in self.config.agents:
                hb = resolve_heartbeat(self.config, name)
                if not hb.enabled:
                    continue
                workspace = self.workspaces_dir / name
                workspace.mkdir(parents=True, exist_ok=True)
                loop_ = HeartbeatLoop(
                    agent_name=name,
                    median_minutes=hb.median_minutes,
                    store=self.schedule_store,
                    history=self.firing_history or FiringHistory(
                        self.workspaces_dir.parent / "data" / "firing_history.json"
                    ),
                    workspace=workspace,
                    escalate=self._handle_heartbeat_escalation,
                    is_declined=self._chain_declined.__contains__,
                    model=triage_model,
                )
                self._heartbeat_tasks[name] = asyncio.create_task(loop_.run())
            log.info("Started %d heartbeat loop(s)", len(self._heartbeat_tasks))
```

(If `self.firing_history` is None the bot was constructed without history — the fallback constructs one beside the workspaces dir so heartbeats still function in tests; `main.py` always passes a real one.)

In `shutdown`, next to the other cancels:

```python
        for task in self._heartbeat_tasks.values():
            task.cancel()
```

- [ ] **Step 4: Run the full suite**

Run: `cd /Users/example/Claude/bot && uv run --extra dev pytest tests/ -v --ignore=tests/test_integration.py`
Expected: all PASS. Watch for `test_on_ready_does_not_duplicate_init` — heartbeat tasks are created in `setup_hook`, so reconnects must not duplicate them (they won't; that's why they're in `setup_hook`).

- [ ] **Step 5: Commit**

```bash
cd /Users/example/Claude && git add bot/src/claude_assistant/discord_bot.py bot/tests/test_discord_bot.py && git commit -m "feat: start per-agent heartbeat loops in bot lifecycle

Claude-Session: <private-session-url>"
```

---

### Task 12: Documentation sync

Update the two stale docs (they say 5/30; code was 8/40 and is now the v2 scheme) and describe the new lanes.

**Files:**
- Modify: `CLAUDE.md` (the "### Schedules" section)
- Modify: `.claude/skills/claub-schedules/SKILL.md`

**Interfaces:** none — prose only.

- [ ] **Step 1: Update `CLAUDE.md`'s Schedules section**

Replace the existing "### Schedules" paragraph with:

```markdown
### Schedules

Managed dynamically at runtime via the embedded MCP server (`mcp__schedules__*`), persisted to `/claub/data/schedules.json`, synced to APScheduler immediately on mutation. Density limits are **per-agent** (6 firings/24h, 30/7d) with a **global backstop** (20/24h, 100/7d). A **chain guard** auto-creates a randomized fallback one-shot whenever a firing leaves an agent with no pending schedules, so one-shot chains cannot silently die. A separate randomized **heartbeat lane** (median ~90 min, drawn intervals + skips, never cron) runs cheap awareness checks per agent — code-level dead-chain detection plus optional Haiku triage of a workspace `HEARTBEAT.md` checklist — escalating into the agent's session at most 4×/day. Anti-rigidity invariant: every time-driven activation has randomized timing, a skip mechanism, and quiet hours (no firing 2–5 AM). See the `claub-schedules` skill.
```

- [ ] **Step 2: Update the skill**

In `.claude/skills/claub-schedules/SKILL.md`: replace the Density Limits table with the per-agent/global two-layer table (6/30 per agent, 20/100 global), note that heartbeat escalations are exempt and tagged `"kind": "heartbeat"` in `firing_history.json`, add a short "Heartbeat lane" section (two tiers, `HEARTBEAT.md`, escalation cap 4/day, `CLAUB_HEARTBEAT_MODEL`), a "Chain guard" section (`[chain-guard]` fallback one-shots, declined-continuation stand-down), and update the Diagnosing table: add rows for "Heartbeat never escalates" (empty checklist / cap reached / `Heartbeat skip` log lines) and "Chain guard fired unexpectedly" (agent finished a run without scheduling a successor). Also update the Design Intent section: the DOW bug is fixed (numeric day-of-week now uses standard cron semantics end-to-end), so day-of-month pinning workarounds are no longer needed.

- [ ] **Step 3: Verify consistency**

Run: `grep -rn "5 firings\|30/7d\|8/day\|40/week\|MAX_FIRINGS" /Users/example/Claude/CLAUDE.md /Users/example/Claude/.claude/skills/claub-schedules/SKILL.md`
Expected: no stale numbers remain (only the new 6/30/20/100 scheme).

- [ ] **Step 4: Commit**

```bash
cd /Users/example/Claude && git add CLAUDE.md .claude/skills/claub-schedules/SKILL.md && git commit -m "docs: sync scheduling docs to v2 (per-agent budgets, heartbeat, chain guard)

Claude-Session: <private-session-url>"
```

---

### Task 13: Empirical verification on the live instance

the project owner has explicitly authorized restarting/rebuilding and testing on the main docker instance (`~/docker/claub/`, container `claude-claub-1`) — he won't be using it during the test window. This task is executed by the **orchestrator session, not a subagent** (it spans hours and touches live infrastructure). Reliability is the acceptance bar: every mechanism that can be observed empirically must be, not just unit-tested.

**Protocol:**

- [ ] **Step 1: Deploy the branch to the live instance.** `cd ~/docker/claub && source .envrc && docker compose up -d --build` (compose builds from the repo checkout; verify with `docker compose logs --tail 20` that the bot boots and `Started N heartbeat loop(s)` appears with N = number of enabled agents).

- [ ] **Step 2: Create a dummy agent `hbtest`.** Create a dedicated Discord text channel using the bot's own token (REST `POST /guilds/{guild_id}/channels` from inside the container — the bot's invite grants Manage Channels; if it turns out not to, ask the project owner for a channel ID instead). Add to `~/docker/claub/config/agents.yaml`: `hbtest` with the new channel ID and `heartbeat: {median_minutes: 5}`. Create `~/docker/claub/config/agents/hbtest.md` (minimal test-agent prompt: "you are a scheduling test agent; keep replies to one line; obey [NO_POST] discipline"). Set compressed clamps in the compose environment for the test: `CLAUB_HEARTBEAT_MIN_INTERVAL_S=120`, `CLAUB_HEARTBEAT_MAX_INTERVAL_S=600` (beats every 2–10 min). Restart.

- [ ] **Step 3: Empirically verify each mechanism** (observe via `docker compose logs -f` captured to a file, plus `/claub/data/*.json` inspection):
  1. **Randomized cadence:** collect ≥20 beat timestamps for `hbtest`; assert no two consecutive intervals equal, intervals span the clamp range, and `Heartbeat skip` lines appear (~20% of beats).
  2. **Tier 0 free path:** with no `HEARTBEAT.md`, confirm beats produce **no** `claude -p` subprocess (no triage log lines) and no escalation.
  3. **Dead-chain detection + escalation:** seed `firing_history.json` with a recent `hbtest` schedule firing while it has no pending schedules; confirm a `[heartbeat]` escalation reaches the agent, the agent's reply lands in the test channel, and the escalation is recorded with `"kind": "heartbeat"`.
  4. **Chain guard:** create a one-shot for `hbtest` a minute out whose prompt does NOT schedule a successor; confirm the guard auto-creates a `[chain-guard]` fallback (visible in channel notification + `schedules.json`) at a randomized time 4–20h ahead, outside 2–5 AM. Then let the fallback... (cannot wait 4–20h — instead directly fire a `[chain-guard]`-marked prompt by editing the created entry's cron to fire in 1 min) ...fire with the agent instructed to decline: confirm `declined` stand-down (no second fallback created).
  5. **Triage WAKE and OK:** write a `HEARTBEAT.md` for `hbtest` with one condition that is currently true ("if the current time is after <now>, WAKE — say TEST-WAKE-1") and later one that is false; confirm a WAKE escalation for the true case and silent OK for the false case; confirm triage runs on the configured Haiku model (log the model in the triage spawn line for observability).
  6. **Escalation cap:** with a checklist that always WAKEs, confirm exactly 4 escalations then `dropped (cap 4/24h reached)` log lines.
  7. **DOW fix live:** create a schedule for `hbtest` with today's standard-cron numeric DOW and a time a few minutes out; confirm it actually fires today (the pre-fix behavior would slip it a day).
  8. **Per-agent budgets:** as `hbtest`, create schedules to the 7th-in-a-day and confirm the per-agent rejection message; confirm a different agent can still create (global under 20).
  9. **Restart resilience:** `docker compose restart` mid-soak; confirm heartbeat loops restart, re-draw (different beat times), no duplicate escalations, and schedules survive.
  10. **Regression sweep:** send a normal message to `main`'s channel and confirm ordinary routing/response still works on the rebuilt image.

  The multi-hour soak (points 1, 9, plus general stability) runs with logs captured in the background; check in periodically rather than blocking. Record all findings in `docs/superpowers/plans/2026-08-14-scheduling-v2-verification.md` as a checklist with observed evidence (timestamps, log excerpts).

- [ ] **Step 4: Clean up.** Remove `hbtest` from `agents.yaml`, delete its agent file, workspace, schedules, and the test channel; remove the compressed-clamp env vars; restart. Leave the branch build running as an extended soak for the real agents (the project owner can redeploy `main` later if he prefers).

- [ ] **Step 5: Commit** the verification report:

```bash
cd /Users/example/Claude && git add -f docs/superpowers/plans/2026-08-14-scheduling-v2-verification.md && git commit -m "test: empirical verification report for scheduling v2

Claude-Session: <private-session-url>"
```

---

## Post-implementation (after merge)

Deployment steps recorded here so they aren't lost:

1. Message live agents to retire "CREATE THE NEXT ONE-SHOT FIRST" boilerplate from their schedule prompts and the analyst's DOW-workaround journal lore.
2. Add `HEARTBEAT.md` guidance to the instance `/claub/config/CLAUDE.md` (what triage sees, condition-style checklist items).
3. Optionally set `CLAUB_HEARTBEAT_MODEL` in `.envrc` / compose environment.
