"""Subagents: background conversations an agent starts on any model Claub runs, handed back when they finish.

Design: ``docs/superpowers/specs/2026-12-16-subagents-design.md``. An agent's ``start_subagent`` tool
(``subagents_server``) makes a hidden conversation (origin ``subagent``, ``parent_id`` the caller's) in the
caller's topic and runs the prompt there as its first turn, on the model asked for (default the topic's): the
same ``AgentRuntime`` turn, process pool, instructions, grants and backends as any conversation, so Gemini
(``agy``), Codex and Claude subagents work alike. It always runs in the background; the tool returns at once.

When one of its turns ends, the result goes back to the parent as a ``<subagent-notification>`` (``handback``):
steered into the parent's running turn when there is one, else run as a parent turn of kind ``subagent``
(``ScheduledTurns.turn_in_conversation``), after a passing ``wake`` notice. Results that come in while the parent
is busy are batched into one turn.

What the apps see: the parent's ``subagent`` notice, whose card (``Message.subagent``) follows the subagent's
status, and while it runs an entry ``{id, description, kind: "subagent", started_at, detail}`` among the parent's
background tasks, so the parent counts as running (no "done" push, no reaping, no expiry). A restart cuts off a
running subagent: the parent's restart wake lists it (``continuations.restart_wake_prompt``) and its card says
``interrupted``; ``message_subagent`` resumes it in its kept session.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from claude_assistant.agent_runtime import Cleared
from claude_assistant.call_transcript import RECAP_HEADING, RECAP_INTRO, call_transcript
from claude_assistant.claude_process import AuthenticationError
from claude_assistant.connector import Notice
from claude_assistant.providers import authentication_message, refusal
from claude_assistant.steps import KEEP, Steps
from claude_assistant.store.topics import BadSetting, check_setting

if TYPE_CHECKING:
    from claude_assistant.claub_core import ClaubCore

log = logging.getLogger(__name__)

# At most this many subagents of one conversation run at once.
MAX_RUNNING = 4
# A result longer than this is cut in the handback (the whole is in the subagent's transcript).
RESULT_CAP = 20_000
# A card's ``summary``: the result's first line, at most this long.
SUMMARY_CAP = 200
# How much of the prompt a background entry's ``detail`` carries (protocol ``BackgroundTask.detail``).
DETAIL_CAP = 4000
STATUSES = ("running", "completed", "failed", "stopped", "interrupted")
BACKGROUND_KIND = "subagent"


class SubagentError(Exception):
    """A subagent tool call that cannot be done; its text is said to the agent."""


@dataclass(eq=False)
class _Live:
    """A subagent with turns running or waiting in this process (``Subagents._live``)."""

    id: str
    parent: str
    agent: str
    turns: set[asyncio.Task] = field(default_factory=set)
    # ``stop`` asked: the turn it ends hands back ``stopped``.
    stopping: bool = False
    # What its running turn did so far, for who watches it.
    steps: Steps = field(default_factory=Steps)


def summary_of(text: str) -> str | None:
    """The first non-empty line of *text*, cut at ``SUMMARY_CAP``; None for no text."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if not line:
        return None
    return line if len(line) <= SUMMARY_CAP else line[:SUMMARY_CAP - 1] + "…"


def notification(card: dict, status: str, result: str, *, duration_s: float) -> str:
    """The ``<subagent-notification>`` a finished turn hands back, the result cut at ``RESULT_CAP``."""
    if len(result) > RESULT_CAP:
        result = (result[:RESULT_CAP] + f"\n[… cut at {RESULT_CAP} characters; the subagent's whole reply is in its "
                  "transcript, which the user can open from its card]")
    return ("<subagent-notification>\n"
            f"<subagent-id>{card['id']}</subagent-id>\n"
            f"<description>{card['description']}</description>\n"
            f"<model>{card.get('model') or 'default'}</model>\n"
            f"<status>{status}</status>\n"
            f"<result>{result}</result>\n"
            f"<usage>duration {round(duration_s)} s</usage>\n"
            "</subagent-notification>")


def card_text(card: dict) -> str:
    """A card's plain text (its notice's ``shown``; what Discord and older apps show)."""
    words = {"running": "running", "completed": "finished", "failed": "failed", "stopped": "stopped",
             "interrupted": "was interrupted by a restart"}
    model = f" ({card['model']})" if card.get("model") else ""
    status = card.get("status") or "completed"
    return f"Subagent “{card['description']}”{model} {words.get(status, status)}"


class Subagents:
    """The instance's subagents: started, messaged, stopped and listed by the ``subagents`` tools, handed back
    to their parents. The core owns one, as ``ClaubCore.subagents``."""

    def __init__(self, core: ClaubCore) -> None:
        self._core = core
        # Subagent id -> its turns in this process.
        self._live: dict[str, _Live] = {}
        # Parent -> the handbacks waiting for its next turn, and the task delivering them.
        self._pending: dict[str, list[tuple[str, str]]] = {}
        self._delivering: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        core.runtime.extra_background.append(self.entries)
        core.runtime.extra_views.append(self.view)

    @property
    def _store(self):
        return self._core.runtime.store

    # --- What the tools do ---

    def start(self, agent: str, parent: str, *, description: str = "", prompt: str, subagent: str | None = None,
              model: str | None = None, effort: str | None = None, fork: bool = False) -> dict:
        """Start a subagent of conversation *parent* (its agent's call) and return ``{subagent_id, model}``."""
        runtime = self._core.runtime
        conversation = self._store.conversations.get(parent)
        if conversation is None:
            raise SubagentError("this tool works only from a Claub conversation")
        if conversation.parent_id is not None:
            raise SubagentError("a subagent cannot start subagents of its own")
        defn = None
        if subagent is not None:
            subagent_name = subagent.strip()
            defs = runtime.builder.subagent_defs(agent, parent)
            defn = defs.get(subagent_name)
            if defn is None:
                avail = f"available: {', '.join(sorted(defs))}" if defs else "none defined in this topic chain"
                raise SubagentError(f"subagent: unknown saved subagent {subagent!r} ({avail})")
            if model is None and defn.model is not None:
                model = defn.model
            if effort is None and defn.effort is not None:
                effort = defn.effort
        description = " ".join((description or "").split())
        if not description and defn is not None:
            description = defn.name
        if not description:
            raise SubagentError("description: give the subagent a short label (3-5 words)")
        if not (prompt or "").strip():
            raise SubagentError("prompt: say what the subagent is to do")
        for setting, value in (("model", model), ("effort", effort)):
            if value is not None:
                try:
                    check_setting(setting, value)
                except BadSetting as exc:
                    raise SubagentError(str(exc)) from None
        if model is not None and (problem := refusal(model, self._core.config.providers)):
            raise SubagentError(f"model: {problem}")
        running = self._running_of(parent)
        if len(running) >= MAX_RUNNING:
            raise SubagentError(
                f"{len(running)} subagents of this conversation are running, the most there may be: wait for a "
                "handback, or stop one (stop_subagent), before starting another")
        try:
            start_dir = str(runtime.builder.start_dir(agent, parent))
        except Exception:  # noqa: BLE001 (its own topic's start directory then)
            start_dir = None
        sub = self._store.conversations.create(conversation.topic_id, "subagent", parent_id=parent,
                                               title=description, start_dir=start_dir)
        if model is not None:
            runtime.models.set_conversation_model(sub.id, model)
        if effort is not None:
            runtime.models.set_conversation_effort(sub.id, effort)
        chosen = runtime.models.effective_model(agent, sub.id)
        card = {"id": sub.id, "description": description, "model": chosen, "status": "running",
                "started_at": time.time(), "ended_at": None, "summary": None, "prompt": prompt[:DETAIL_CAP]}
        if defn is not None:
            card["subagent"] = defn.name
        self._store.messages.record(parent, "notice", "subagent", shown=card_text(card), notice="subagent",
                                    subagent=json.dumps(card))
        self._show_elsewhere(agent, parent, card)
        recap = ""
        if fork:
            recap = call_transcript(self._store.messages, parent, agent, heading=RECAP_HEADING, intro=RECAP_INTRO)
        content = "\n\n".join(p for p in (_brief(parent), recap, prompt) if p)
        self._run(agent, parent, sub.id, content, said=prompt)
        log.info("Conversation %s (%s) started subagent %s on %s: %s", parent, agent, sub.id, chosen, description)
        result = {"subagent_id": sub.id, "model": chosen}
        if defn is not None:
            result["subagent"] = defn.name
        return result

    async def message(self, agent: str, parent: str, subagent_id: str, message: str) -> str:
        """Send *message* to a subagent of *parent*: ``steered`` into its running turn, else ``queued`` as its
        next turn."""
        self._own(parent, subagent_id)
        if not (message or "").strip():
            raise SubagentError("message: say something")
        live = self._live.get(subagent_id)
        if live is not None and live.turns and await self._core.runtime.steer(agent, subagent_id, message,
                                                                             kind="subagent"):
            return "steered"
        if live is None or not live.turns:
            running = self._running_of(parent)
            if len(running) >= MAX_RUNNING:
                raise SubagentError(f"{len(running)} subagents of this conversation are running, the most there "
                                    "may be: wait for a handback first")
        self._run(agent, parent, subagent_id, message)
        return "queued"

    async def stop(self, parent: str, subagent_id: str) -> bool:
        """Stop a subagent of *parent*: its turn is interrupted and hands back ``stopped``. False when it was not
        running."""
        self._own(parent, subagent_id)
        live = self._live.get(subagent_id)
        if live is None or not live.turns:
            return False
        live.stopping = True
        await self._core.runtime.stop_conversation(subagent_id)
        return True

    async def stop_all_of(self, parent: str) -> list[str]:
        """Stop every running subagent of *parent* (it was put in the trash); returns them."""
        stopped = []
        for live in [lv for lv in self._live.values() if lv.parent == parent and lv.turns]:
            live.stopping = True
            await self._core.runtime.stop_conversation(live.id)
            stopped.append(live.id)
        return stopped

    def list(self, parent: str) -> list[dict]:
        """*parent*'s subagents' cards, oldest first."""
        return [card for m in self._store.messages.subagent_cards(parent) if (card := _card(m)) is not None]

    def card(self, parent: str, subagent_id: str) -> dict | None:
        message = self._store.messages.subagent_card(parent, subagent_id)
        return _card(message) if message is not None else None

    # --- At start ---

    def interrupted_by_restart(self) -> list[str]:
        """Cards still ``running`` from before this start say ``interrupted``: the restart ended their turns (the
        parents' restart wakes say so). Returns the subagents."""
        done = []
        for message in self._store.messages.subagent_cards(status="running"):
            card = _card(message)
            if card is None:
                continue
            card.update(status="interrupted", ended_at=time.time())
            self._store.messages.set_subagent(message.id, json.dumps(card), card_text(card))
            done.append(card["id"])
        return done

    # --- Background entries ---

    def entries(self, conv: str) -> list[dict]:
        """*conv*'s running subagents as its background entries (``AgentRuntime.extra_background``)."""
        out = []
        for live in self._live.values():
            if live.parent != conv or not live.turns:
                continue
            card = self.card(conv, live.id) or {"description": "subagent", "started_at": time.time()}
            out.append({"id": live.id, "description": card.get("description") or "subagent",
                        "kind": BACKGROUND_KIND, "started_at": float(card.get("started_at") or time.time()),
                        "detail": card.get("prompt")})
        return out

    def view(self, conv: str, subagent_id: str) -> dict | None:
        """What running subagent *subagent_id* of *conv* did in its turn so far (``AgentRuntime.extra_views``)."""
        live = self._live.get(subagent_id)
        if live is None or live.parent != conv or not live.turns:
            return None
        return {"items": live.steps.items[-KEEP:], "running": live.steps.running}

    def _running_of(self, parent: str) -> list[str]:
        return [lv.id for lv in self._live.values() if lv.parent == parent and lv.turns]

    # --- Turns ---

    def _own(self, parent: str, subagent_id: str) -> None:
        sub = self._store.conversations.get(subagent_id) if isinstance(subagent_id, str) else None
        if sub is None or sub.parent_id != parent:
            raise SubagentError(f"{subagent_id!r} is not a subagent of this conversation (list_subagents lists them)")

    def _run(self, agent: str, parent: str, subagent_id: str, content: str, *, said: str | None = None) -> None:
        live = self._live.setdefault(subagent_id, _Live(subagent_id, parent, agent))
        was_running = bool(live.turns)
        task = asyncio.create_task(self._turn(live, content, said))
        live.turns.add(task)
        if not was_running:
            self._set_status(parent, subagent_id, "running")
            self._core.runtime.refresh_background(parent)

    async def _turn(self, live: _Live, content: str, said: str | None) -> None:
        """Run one turn of subagent *live* and hand its result back."""
        runtime = self._core.runtime
        started = time.monotonic()
        status, text = "completed", ""
        steps = Steps(runtime.layout.folder_path(self._store.conversations.get(live.id).topic_id))

        def on_start() -> None:
            live.steps = steps  # once it runs: until then the turn before it is what there is to see

        try:
            result = await runtime.run_turn(live.agent, content, conv=live.id, kind="subagent", said=said,
                                            priority="chat", on_start=on_start, on_event=steps.show)
            text = result.reply or result.text
            if live.stopping:
                status = "stopped"
            elif result.limited:
                status = "failed"
        except Cleared:
            status = "stopped"
        except AuthenticationError as exc:
            status, text = "failed", authentication_message(exc.backend)
        except asyncio.CancelledError:
            if runtime.stopping:
                return
            status = "stopped"
        except Exception as exc:  # noqa: BLE001 (any failure is the parent's to hear about)
            if runtime.stopping:
                return
            log.warning("Subagent %s of %s failed: %s: %s", live.id, live.parent, type(exc).__name__, exc)
            status, text = "failed", f"{type(exc).__name__}: {exc}"
        finally:
            live.turns.discard(asyncio.current_task())
        if runtime.stopping:
            return  # the stored entry and card tell the next start (``interrupted_by_restart``)
        if not live.turns:
            live.stopping = False
            self._live.pop(live.id, None)
            runtime.refresh_background(live.parent)
        card = self._set_status(live.parent, live.id, status if not live.turns else "running",
                                summary=summary_of(text), ended=not live.turns)
        if card is None:
            return
        if not text.strip() and status == "completed":
            text = "(it said nothing)"
        await self.hand_back(live.agent, live.parent, card, status,
                             notification(card, status, text, duration_s=time.monotonic() - started))

    def _set_status(self, parent: str, subagent_id: str, status: str, *, summary: str | None = None,
                    ended: bool = False) -> dict | None:
        message = self._store.messages.subagent_card(parent, subagent_id)
        card = _card(message) if message is not None else None
        if card is None:
            return None
        card["status"] = status
        card["ended_at"] = time.time() if ended else None
        if summary is not None:
            card["summary"] = summary
        try:
            self._store.messages.set_subagent(message.id, json.dumps(card), card_text(card))
        except Exception:
            log.exception("Could not update the card of subagent %s", subagent_id)
        return card

    def turn_ran_on_its_own(self, agent: str, conv: str, text: str) -> bool:
        """A subagent's process ran a turn on its own (its own background task's notification): hand its reply
        back like any of its turns. False when *conv* is no subagent (the caller posts the reply as usual)."""
        sub = self._store.conversations.get(conv)
        if sub is None or sub.parent_id is None:
            return False
        if "[NO_POST]" in text or not text.strip():
            return True
        running = conv in self._live
        card = self._set_status(sub.parent_id, conv, "running" if running else "completed",
                                summary=summary_of(text), ended=not running)
        if card is not None:
            task = asyncio.create_task(self.hand_back(agent, sub.parent_id, card, "completed",
                                                      notification(card, "completed", text, duration_s=0)))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return True

    # --- Handback ---

    async def hand_back(self, agent: str, parent: str, card: dict, status: str, text: str) -> None:
        """Give *parent* a subagent's *text* (``notification``): into its running turn, else in a turn of its own,
        batched with the others waiting."""
        log.info("Subagent %s hands back %s to %s", card["id"], status, parent)
        await self.deliver(agent, parent, card_text(card), text)

    async def deliver(self, agent: str, parent: str, label: str, text: str) -> None:
        """Give *parent* the *text* of something it left running (a subagent, a phone call): into its running turn,
        else in a turn of its own after a ``wake`` notice saying *label*, batched with the others waiting."""
        try:
            if await self._core.runtime.steer(agent, parent, text, kind="subagent"):
                return
        except Exception:
            log.exception("Could not steer a handback into %s", parent)
        self._pending.setdefault(parent, []).append((label, text))
        if parent not in self._delivering:
            task = asyncio.create_task(self._deliver(agent, parent))
            self._delivering[parent] = task

    async def _deliver(self, agent: str, parent: str) -> None:
        """Run *parent*'s waiting handbacks as turns, all that wait at each one's start, until none wait."""
        runtime = self._core.runtime
        try:
            while self._pending.get(parent):
                # Batch what finishes while the parent is busy into its next turn.
                while runtime.is_running(parent) or runtime.is_queued(parent):
                    await asyncio.sleep(0.2)
                batch = self._pending.pop(parent, [])
                if not batch:
                    break
                wake = batch[0][0] if len(batch) == 1 else f"{len(batch)} background results came back"
                try:
                    outcome = await self._core.scheduled_turns.turn_in_conversation(
                        parent, "\n\n".join(text for _, text in batch), what="Background handback",
                        title_source=wake, wake=wake, kind="subagent")
                except Exception as exc:  # noqa: BLE001 (noted in the conversation by turn_in_conversation)
                    log.warning("A handback turn in %s failed: %s: %s", parent, type(exc).__name__, exc)
                else:
                    if outcome not in ("replied", "no_post"):
                        log.warning("A handback to %s was not run: %s", parent, outcome)
        finally:
            self._delivering.pop(parent, None)

    def _show_elsewhere(self, agent: str, parent: str, card: dict) -> None:
        """A parent that is not the app's (Discord's thread) is told in its own way; the app reads the card."""
        try:
            connector = self._core.owner(parent)
        except KeyError:
            return
        if connector.name == "app":
            return
        task = asyncio.create_task(connector.note(agent, parent, Notice("note", card_text(card), passing=True)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        for task in [*self._delivering.values(), *self._tasks]:
            task.cancel()


def _brief(parent: str) -> str:
    return (f"[Claub subagent: you are a subagent of conversation {parent}, started by its agent. Your final "
            "message goes back to it verbatim; nobody else reads it, and you cannot ask the user anything.]")


def _card(message) -> dict | None:
    try:
        card = json.loads(message.subagent or "")
    except ValueError:
        return None
    return card if isinstance(card, dict) and isinstance(card.get("id"), str) else None


def card_json(card: dict) -> dict:
    """A card as the protocol's ``Subagent`` (2.35)."""
    status = card.get("status")
    return {"id": card["id"], "description": str(card.get("description") or ""),
            "model": card.get("model") if isinstance(card.get("model"), str) else None,
            "status": status if status in STATUSES else "completed",
            "started_at": float(card.get("started_at") or 0),
            "ended_at": float(card["ended_at"]) if isinstance(card.get("ended_at"), (int, float)) else None,
            "summary": card.get("summary") if isinstance(card.get("summary"), str) else None}
