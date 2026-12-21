"""The real server as a target of the protocol v2 conformance suite (``protocol/v2/conformance``).

    uv run --project bot python -m claude_assistant.conformance_server --port 9431 --token dev-token --data /tmp/c

It runs the real app connector, core, runtime and store on a data
directory of its own, with ``ScriptedProcess`` in place of the Claude CLI
and ``RecordingPush`` in place of FCM, with the bearer token as its auth
(``AppAuth`` mode ``token``) on loopback, and serves ``/_test/*`` (no auth) on the same port. A normal
start never has any of this: ``/_test`` exists only in this module.

``POST /_test/reset`` builds a fresh instance (a new database under
``--data``) with the seeded tree: the root, the top-level topics Main,
Research and Investing, and Investing's child Roth IRA; no conversations; the embed ``sample`` in Main.
``GET /_test/features`` lists what this server implements; a case needing
anything else is skipped (``tests/test_conformance.py`` pins the set).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from claude_assistant import app_connector as app_module
from claude_assistant import app_voice, dictation
from claude_assistant import voice_calls
from claude_assistant.access import AppAuth, TokenAuth
from claude_assistant.agent_runtime import AgentRuntime
from claude_assistant.app_connector import AppConnector
from claude_assistant.app_voice import LOST_GRACE_S as DEFAULT_LOST_GRACE_S
from claude_assistant.app_wire import error
from claude_assistant.claub_core import ClaubCore
from claude_assistant.features import default_features
from claude_assistant.config import AssistantConfig
from claude_assistant.app_connector import ORIGINS
from claude_assistant.layout import Layout
from claude_assistant.reach import ReachStore
from claude_assistant.scripted import (
    RecordingPush, RecordingWebPush, ScriptedProcess, ScriptedRouter, ScriptedVoiceServer, ScriptedVoiceSession, Scripts,
)
from claude_assistant.store import Store
from claude_assistant.store.messages import NOTICES

log = logging.getLogger("claude_assistant.conformance_server")

HOST = "127.0.0.1"
# What this server implements, by the suite's feature names (plan step 4: each server task adds its own).
FEATURES = (
    "sync", "topics.read", "conversations.list", "messages.page", "send", "send.dispositions", "uploads",
    "changes", "events", "run", "interrupt", "send_now", "auth", "client_version", "clock", "restart", "admin", "read_marks",
    "attention", "pins", "activity", "reply_delta", "route", "schedules.summary",
    "topics.create", "topics.patch", "topics.log", "idempotency",
    "topics.move", "topics.close", "topics.reopen",
    "conversations.patch", "conversations.move", "conversations.promote", "conversations.trash", "conversations.clear", "conversations.compact",
    "top_level", "instructions",
    "devices", "presence", "pushes",
    "search", "schedules", "reminders", "calls", "ask", "speech", "dictate", "dictate_resume", "prepare",
    "embeds",
)
# The test clock: added to the real time everywhere in this process (POST /_test/clock).
_CLOCK = [0.0]
_real_time = time.time


def _test_time() -> float:
    return _real_time() + _CLOCK[0]
TOP_LEVEL = ("Main", "Research", "Investing")
CHILDREN = (("investing", "Roth IRA"),)
MIN_CLIENTS = {"conformance": 1}
# The embed every reset holds (2.40): name -> the label of its topic; no context or replies endpoint.
EMBEDS = {"sample": "main"}


class Instance:
    """One fresh Claub: store, runtime, core and app connector on a database of its own."""

    def __init__(self, data: Path, token: str, process_slots: int, scripts: Scripts,
                 router: ScriptedRouter | None = None, pushes: list[dict] | None = None) -> None:
        self.data, self.token, self.process_slots = data, token, process_slots
        data.mkdir(parents=True, exist_ok=True)
        self.store = Store.open(data / "claub.sqlite3")
        layout = Layout.open(data, self.store)  # the root, which the topics go under
        for title in TOP_LEVEL:
            if self.store.topics.by_agent(title.lower()) is None:
                self.store.topics.create_top_level(title, actor="seed")
        for agent, title in CHILDREN:
            if not any(t.title == title for t in self.store.topics.children(self.store.topics.id_of(agent))):
                self.store.topics.create_child(self.store.topics.id_of(agent), title, actor="seed")
        self.config = AssistantConfig(
            app_enabled=True, app_min_clients=dict(MIN_CLIENTS), max_processes=process_slots,
            embeds={name: {"topic": self.store.topics.id_of(label), "context": None, "replies": None}
                    for name, label in EMBEDS.items()},
        )
        runtime = AgentRuntime(
            config=self.config, layout=layout, store=self.store, config_dir=None,
            mcp_config=None, all_skills=[],
            process_factory=lambda agent, conv, **_: ScriptedProcess(agent, conv, scripts),
        )
        self.reach = ReachStore(self.store)
        self.core = ClaubCore(config=self.config, runtime=runtime, reach=self.reach,
                              features=default_features(self.config))
        self.push, self.webpush = RecordingPush(), RecordingWebPush()
        # Every push the notification service sends, as GET /_test/pushes lists them.
        self.pushes = pushes if pushes is not None else []
        self.app = AppConnector(
            self.core, port=0, reach=self.reach, push=self.push, files_dir=data / "app-files",
            avatars_dir=data / "avatars",
            v2_auth=AppAuth("token", token=TokenAuth(token)), min_clients=self.config.app_min_clients,
            host=HOST, router=router or ScriptedRouter(), webpush=self.webpush,
        )
        self.app.notifications.on_sent = lambda device, data, ttl_s, result: self.pushes.append(
            {"device_id": device.device_id, "kind": device.kind, "payload": dict(data), "ttl_s": int(ttl_s),
             "at": time.time()})
        self.core.attach(self.app)
        # As ClaubCore.run at a start: turns and run states from before did not survive.
        self.store.turns.interrupt_open(time.time())
        self.store.conversations.reset_states()

    async def close(self) -> None:
        for task in list(self.core.reach_engine._app_calls):  # a reminder's call still ringing
            task.cancel()
        call = self.app.current_call()
        if call is not None:
            await call.end("error")
        await self.core.voice.shutdown()
        self.app.v2.events.close_all()
        await asyncio.sleep(0.05)
        await self.core.runtime.stop_all()
        await self.app.close()
        self.store.close()


async def _no_title(source: str, model: Any, providers: Any) -> None:
    """Titles stay the provisional ones: no model is asked."""
    return None


class ConformanceServer:
    def __init__(self, data: Path, token: str) -> None:
        self.data, self.token = data, token
        self.scripts = Scripts()
        self.router = ScriptedRouter()
        self.resets = 0
        self.pushes: list[dict] = []
        # The speech server calls and quick questions talk to (started with the server), and how they behave.
        self.voice = ScriptedVoiceServer()
        self.voice_state: dict[str, Any] = {}
        self._voice_defaults()
        self.instance = self._new(8)
        self.test_app = Starlette(routes=[
            Route("/_test/reset", self.reset, methods=["POST"]),
            Route("/_test/script", self.script, methods=["POST"]),
            Route("/_test/agent_message", self.agent_message, methods=["POST"]),
            Route("/_test/features", self.features, methods=["GET"]),
            Route("/_test/clock", self.clock, methods=["POST"]),
            Route("/_test/route", self.route, methods=["POST"]),
            Route("/_test/restart", self.restart, methods=["POST"]),
            Route("/_test/admin", self.admin, methods=["POST"]),
            Route("/_test/reminder", self.reminder, methods=["POST"]),
            Route("/_test/reminder/{id}/step", self.reminder_step, methods=["POST"]),
            Route("/_test/schedule", self.schedule, methods=["POST"]),
            Route("/_test/pushes", self.sent_pushes, methods=["GET"]),
            Route("/_test/voice", self.voice_settings, methods=["POST"]),
            Route("/_test/call", self.call, methods=["POST"]),
            Route("/_test/{rest:path}", self.not_here, methods=["GET", "POST"]),
        ])

    def _new(self, process_slots: int) -> Instance:
        self.resets += 1
        return Instance(self.data / f"run-{self.resets}", self.token, process_slots, self.scripts, self.router,
                        self.pushes)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await self.voice.start()
                    os.environ["CLAUB_VOICE_SERVER_URL"] = self.voice.url
                    os.environ[dictation.STT_ENV] = self.voice.stt_url
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await self.instance.close()
                    await self.voice.stop()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["path"].startswith("/_test/"):
            await self.test_app(scope, receive, send)
        else:
            await self.instance.app.app(scope, receive, send)

    # --- /_test ---

    @staticmethod
    async def _body(request: Request) -> dict:
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {}

    async def reset(self, request: Request) -> Response:
        body = await self._body(request)
        slots = body.get("process_slots", 8)
        slots = slots if isinstance(slots, int) and not isinstance(slots, bool) and slots > 0 else 8
        old = self.instance
        self.scripts.clear()
        self.router.decisions.clear()
        self.pushes.clear()
        self._voice_defaults()
        _CLOCK[0] = 0.0  # a fresh instance on a fresh database: its clock is the real one again
        self.instance = self._new(slots)
        await old.close()
        shutil.rmtree(old.data, ignore_errors=True)
        return JSONResponse({"ok": True})

    async def script(self, request: Request) -> Response:
        body = await self._body(request)
        turns = body.get("turns")
        if not isinstance(turns, list) or not all(
                isinstance(t, dict) and t.get("outcome") in ("reply", "fail", "silent") for t in turns):
            return error(400, "bad_request", "each turn has outcome reply, fail or silent")
        cid = body.get("conversation_id")
        if cid is not None and not isinstance(cid, str):
            return error(400, "bad_request", "conversation_id is a string or null")
        self.scripts.set(cid, turns)
        return JSONResponse({"ok": True})

    async def agent_message(self, request: Request) -> Response:
        """Output the agent sends unasked: in a conversation, or a new one in a topic (first top-level by default)."""
        inst = self.instance
        store, app = inst.store, inst.app
        body = await self._body(request)
        text = body.get("text")
        role = body.get("role", "agent")
        count = body.get("count", 1)
        notice = body.get("kind", "note") if role == "notice" else None
        if not isinstance(text, str) or role not in ("agent", "notice") or not isinstance(count, int) \
                or not 1 <= count <= 5000 or (notice is not None and notice not in NOTICES):
            return error(400, "bad_request", "text is required; role is agent or notice (kind: a notice's); "
                                             "count 1 to 5000")
        if "conversation_id" in body:
            conversation = store.conversations.shown(str(body["conversation_id"]))
            if conversation is None:
                return error(404, "unknown_conversation", "no such conversation")
            conversation_id = conversation.id
        else:
            topic_id = body.get("topic_id") or store.topics.children(store.topics.root().id)[0].id
            topic = store.topics.get(topic_id)
            if topic is None:
                return error(404, "unknown_topic", "no such topic")
            if topic.parent_id is None:
                return error(400, "bad_request", "the root takes no conversations")
            agent = store.topics.agent_of(topic_id)
            origin = body.get("origin", "chat")
            conversation_id = app._new_conversation(agent, origin if origin in ORIGINS else "chat", text,
                                                    topic_id=topic_id, title=text[:60])
        last = None
        for i in range(1, count + 1):
            shown = text if count == 1 else f"{text} {i}"
            last = app._store(conversation_id, role, shown, said=shown if role == "agent" else None, notice=notice,
                              summary=body.get("summary") if role == "agent" else None)
            await app._push_message(last)  # as a reply or a schedule's output is: whoever the rules say is pushed
        message = store.messages.get(last.id)
        return JSONResponse({"conversation": app.v2.conversation_json(conversation_id),
                             "message": app.v2.wire.message_json(message)}, status_code=201)

    async def route(self, request: Request) -> Response:
        """The next routing decision (topic null: nothing fits; fail: the router fails)."""
        body = await self._body(request)
        self.router.decisions.append({"topic_id": body.get("topic_id"), "conversation_id": body.get("conversation_id"),
                                      "reason": body.get("reason"), "fail": bool(body.get("fail"))})
        return JSONResponse({"ok": True})

    async def clock(self, request: Request) -> Response:
        """Move this process's clock forward (it never goes back), then run the sweep (slice 2)."""
        body = await self._body(request)
        advance = body.get("advance_s")
        if isinstance(advance, bool) or not isinstance(advance, (int, float)) or advance < 0:
            return error(400, "bad_request", "advance_s is a number, at least 0")
        # The real sweep runs every 10 minutes: once at the old time (as it would have meanwhile), once after.
        self.instance.store.conversations.settle(time.time())
        _CLOCK[0] += float(advance)
        self.instance.store.conversations.settle(time.time())
        self.instance.app.notifications.wake()  # a message held for an active device looks at the clock again
        await asyncio.sleep(0.05)
        return JSONResponse({"now": time.time()})

    async def restart(self, request: Request) -> Response:
        """As a restart of Claub: turns stop, sockets close (1012), what is stored stays (the same database)."""
        old = self.instance
        await old.close()
        self.instance = Instance(old.data, old.token, old.process_slots, self.scripts, self.router, self.pushes)
        return JSONResponse({"ok": True})

    async def admin(self, request: Request) -> Response:
        """The topics admin command, run as its own process on the live database: an outside writer."""
        body = await self._body(request)
        argv = body.get("argv")
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            return error(400, "bad_request", "argv is a list of strings")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "claude_assistant.topics", str(self.instance.data), *argv,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        return JSONResponse({"exit": proc.returncode, "stdout": out.decode(), "stderr": err.decode()})

    def _conversation_for(self, body: dict, origin: str) -> tuple[str, str] | Response:
        """(conversation id, agent) of the body's conversation, or of a new one in its topic (the first top-level one)."""
        store, app = self.instance.store, self.instance.app
        if "conversation_id" in body:
            conversation = store.conversations.shown(str(body["conversation_id"]))
            if conversation is None:
                return error(404, "unknown_conversation", "no such conversation")
            return conversation.id, store.topics.agent_of(conversation.topic_id)
        topic_id = body.get("topic_id") or store.topics.children(store.topics.root().id)[0].id
        if store.topics.get(topic_id) is None:
            return error(404, "unknown_topic", "no such topic")
        agent = store.topics.agent_of(topic_id)
        text = str(body.get("text", ""))
        return app._new_conversation(agent, origin, text or origin, topic_id=topic_id, title=text[:60] or origin), agent

    async def reminder(self, request: Request) -> Response:
        """A reminder (or a one-off, ``reminder: false``) and the agent message that carries it, delivered."""
        from claude_assistant.reach import Step  # noqa: PLC0415

        inst = self.instance
        body = await self._body(request)
        text = body.get("text")
        try:
            step, top = Step.parse(body.get("step", "bubble")), Step.parse(body.get("top_step", "nag"))
        except ValueError:
            return error(400, "bad_request", "step and top_step are steps")
        if not isinstance(text, str) or not text or top < step:
            return error(400, "bad_request", "text is required; top_step is at least step")
        found = self._conversation_for(body, "reminder")
        if isinstance(found, Response):
            return found
        core_id, agent = found
        rid = inst.reach.new_id()
        inst.app._store(core_id, "agent", text, reminder_id=rid)
        # As ``ReachEngine.reach_user``: first shown no louder than the conversation's topic allows now.
        first = min(step, inst.core.reach_engine._ceiling(inst.reach.settings(), core_id, agent, time.time()))
        r = inst.reach.create(agent, core_id, text, first, top, bool(body.get("reminder", True)), reminder_id=rid)
        await inst.app.deliver_reach(agent, r)
        return JSONResponse(inst.app.v2.wire.reminder_json(inst.reach.get(rid)), status_code=201)

    async def reminder_step(self, request: Request) -> Response:
        from claude_assistant.reach import Step  # noqa: PLC0415

        inst = self.instance
        r = inst.reach.get(request.path_params["id"])
        if r is None:
            return error(404, "not_found", "no such reminder")
        body = await self._body(request)
        try:
            r.step = Step.parse(body.get("step"))
        except ValueError:
            return error(400, "bad_request", "step is a step")
        if r.state == "snoozed":
            r.state, r.snoozed_until = "open", None
        inst.reach.update(r)
        await inst.app.deliver_reach(r.agent, r)
        return JSONResponse(inst.app.v2.wire.reminder_json(inst.reach.get(r.id)))

    async def schedule(self, request: Request) -> Response:
        """A schedule, as an agent would make it (it is not run: the scheduler is not started here)."""
        from claude_assistant.cron_compat import next_fire_ts  # noqa: PLC0415

        inst = self.instance
        body = await self._body(request)
        kind, prompt = body.get("kind"), body.get("prompt")
        topic = inst.store.topics.get(str(body.get("topic_id")))
        if topic is None:
            return error(404, "unknown_topic", "no such topic")
        if kind not in ("once", "cron") or not isinstance(prompt, str):
            return error(400, "bad_request", "kind is once or cron; prompt is required")
        cron, fire_at = body.get("cron"), body.get("fire_at")
        try:
            next_at = float(fire_at) if kind == "once" else next_fire_ts(str(cron), time.time())
        except (TypeError, ValueError):
            return error(400, "bad_request", "a cron schedule needs cron, a once schedule fire_at")
        conversation_id = body.get("conversation_id")
        if conversation_id is not None and inst.store.conversations.shown(conversation_id) is None:
            return error(404, "unknown_conversation", "no such conversation")
        s = inst.store.schedules.create(
            topic.id, kind=kind, prompt=prompt, cron=cron if kind == "cron" else None,
            fire_at=next_at, next_fire_at=next_at, skip_chance=float(body.get("skip_chance", 0)),
            conversation_id=conversation_id, created_by="conformance")
        return JSONResponse(inst.app.v2.wire.schedules_json([s])[0], status_code=201)

    def _voice_defaults(self) -> None:
        self.voice_state = {"connect_delay_s": 0.0, "fail_calls": False, "recognition": "ok", "max_speech_s": 90.0,
                            "transcript": "hello there", "lost_grace_s": DEFAULT_LOST_GRACE_S}
        self._apply_voice()

    def _apply_voice(self) -> None:
        state = self.voice_state
        ScriptedVoiceSession.connect_delay_s = float(state["connect_delay_s"])
        app_voice.LOST_GRACE_S = float(state["lost_grace_s"])  # for the calls made from now on
        dictation.RETRY_SECONDS = 0  # a scripted recognition error is not worth two minutes of retries
        self.voice.transcript, self.voice.recognition = state["transcript"], state["recognition"]
        if self.voice.url:  # a call that cannot start is a deployment that names no voice server
            if state["fail_calls"]:
                os.environ.pop("CLAUB_VOICE_SERVER_URL", None)
            else:
                os.environ["CLAUB_VOICE_SERVER_URL"] = self.voice.url

    async def voice_settings(self, request: Request) -> Response:
        """How calls and quick questions behave: the opening's delay, calls that cannot start, what is heard."""
        body = await self._body(request)
        for key, kind in (("connect_delay_s", (int, float)), ("max_speech_s", (int, float)), ("fail_calls", bool),
                          ("transcript", str), ("lost_grace_s", (int, float))):
            if key in body:
                if not isinstance(body[key], kind) or (kind is not bool and isinstance(body[key], bool)):
                    return error(400, "bad_request", f"{key} has the wrong type")
                self.voice_state[key] = body[key]
        if "recognition" in body:
            if body["recognition"] not in ("ok", "error"):
                return error(400, "bad_request", "recognition is ok or error")
            self.voice_state["recognition"] = body["recognition"]
        self._apply_voice()
        return JSONResponse({**self.voice_state, **{k: float(self.voice_state[k]) for k in (
            "connect_delay_s", "max_speech_s", "lost_grace_s")}})

    async def call(self, request: Request) -> Response:
        """An incoming call: a reminder's (through the reach engine), or the agent's in a conversation or topic."""
        inst = self.instance
        core, app = inst.core, inst.app
        body = await self._body(request)
        if core.voice.voice_busy:
            current = app.current_call()
            return error(409, "call_in_progress", "a call is already running",
                         {"call": current.to_json()} if current is not None else None)
        rid = body.get("reminder_id")
        ringing: asyncio.Future = asyncio.get_running_loop().create_future()

        def rang() -> None:
            if not ringing.done():
                ringing.set_result(None)

        if rid is not None:
            reminder = inst.reach.get(str(rid))
            if reminder is None:
                return error(404, "not_found", f"no reminder {rid}")
            task = asyncio.create_task(core.reach_engine.start_app_call(reminder.agent, reminder, on_ringing=rang))
        else:
            found = self._conversation_for({**body, "text": "Call"}, "voice")
            if isinstance(found, Response):
                return found
            conversation_id, agent = found

            async def ring(prepared: Any) -> None:
                await prepared.ring()
                rang()

            async def place() -> None:
                try:
                    await core.voice.join_voice(agent, "[You are calling the user]", via=app, on_prepared=ring,
                                                conversation_id=conversation_id)
                except Exception as exc:  # not answered, declined
                    log.info("the scripted call ended before it connected: %s", type(exc).__name__)

            task = asyncio.create_task(place())
        core.reach_engine._app_calls.add(task)
        task.add_done_callback(core.reach_engine._app_calls.discard)
        await asyncio.wait({ringing, task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        current = app.current_call()
        if not ringing.done() or current is None:
            return error(503, "unavailable", "the call could not ring")
        return JSONResponse({"call": current.to_json()}, status_code=201)

    async def sent_pushes(self, request: Request) -> Response:
        """Every push sent since the last reset, oldest first (after the ones still under way)."""
        app = self.instance.app
        for _ in range(100):
            if not app._pushes:
                break
            await asyncio.sleep(0.02)
        return JSONResponse({"pushes": list(self.pushes)})

    async def features(self, request: Request) -> Response:
        return JSONResponse({"features": list(FEATURES)})

    async def not_here(self, request: Request) -> Response:
        return error(404, "not_found", f"{request.url.path} is not implemented by the server target yet")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=9431)
    parser.add_argument("--token", default="dev-token")
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    app_module.generate_title = _no_title
    voice_calls.VoiceSession = ScriptedVoiceSession
    time.time = _test_time
    server = ConformanceServer(args.data, args.token)
    uvicorn.run(server, host=HOST, port=args.port, log_level="warning", lifespan="on")


if __name__ == "__main__":
    main()
