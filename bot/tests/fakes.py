"""Stand-ins for agent processes and connectors, shared by the unit tests.

Kept in one module so no test file imports another's helpers, and so no
unit test ever starts a real CLI.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from claude_assistant.features import default_features
from claude_assistant.turn_events import TurnResult


class FakePush:
    """A PushSender that records sends; ``results`` maps a token to its outcome."""

    def __init__(self, results: dict[str, str] | None = None) -> None:
        self.results = results or {}
        self.sent: list[tuple[str, dict[str, str], int]] = []

    async def send(self, token: str, data: dict[str, str], *, ttl_s: int) -> str:
        self.sent.append((token, data, ttl_s))
        return self.results.get(token, "ok")


class FakeWebPush(FakePush):
    """A Web Push sender that records sends; its target is the stored subscription JSON."""

    public_key = "B" + "A" * 86


def linked(store, agent: str, connector: str, external_id: str, origin: str = "chat") -> str:
    """A conversation of *agent* that *connector* calls *external_id* (so that connector owns it)."""
    return store.conversations.create(store.topics.id_of(agent), origin, link=(connector, str(external_id))).id


# What the core asks a connector it can do (``connector.Connector``), besides ``show_secret``.
CAPABILITIES = ("serves_as_home", "has_voice_channel", "rings_user", "keeps_reminders")


class FakeConnector:
    """A connector that records what the core asks of it.

    Like a real connector it owns the conversations linked to its *name* in
    the store (see ``linked``). Once a test gives it the ``store``, its
    ``post_new_conversation`` links the conversation as ``<name>-<n>`` and
    returns it, as a connector that opened a thread would. It is ready for
    outreach only when a test sets ``ready``. Given *like* (``DiscordConnector``,
    ``AppConnector``) it takes that connector's name and answers the core's
    capability questions (``CAPABILITIES``) as it does; otherwise it has none.
    """

    def __init__(self, agents, *, name: str = "fake", store=None, like: type | None = None) -> None:
        self.name = like.name if like is not None else name
        for capability in CAPABILITIES:
            setattr(self, capability, getattr(like, capability) if like is not None else False)
        self.show_secret = None
        self.store = store
        self.ready = False
        self.reachable_agents: set[str] = set(agents)
        self.opened = 0
        self.run_request = AsyncMock()
        self.post_new_conversation = AsyncMock(side_effect=self._open)
        self.post = AsyncMock()
        self.note = AsyncMock()
        self.shown_turns: list[tuple] = []  # (agent, conversation, turn id) of each turn shown with ``showing_turn``
        self.turn_events: list = []
        self.has_conversation = AsyncMock()
        self.notify = AsyncMock()
        self.alert = AsyncMock()
        self.prepare_voice_call = AsyncMock()
        self.deliver_reach = AsyncMock()
        self.wait_until_connected = AsyncMock()
        self.run = AsyncMock()
        self.close = AsyncMock()

    @contextlib.asynccontextmanager
    async def showing_turn(self, agent: str, conversation_id: str, turn_id: int | None):
        self.shown_turns.append((agent, conversation_id, turn_id))
        yield self.turn_events.append

    async def _open(self, agent: str, conversation_id: str, text: str, **kwargs: Any) -> str | None:
        if self.store is None:
            return None
        self.opened += 1
        self.store.conversations.link(conversation_id, self.name, f"{self.name}-{self.opened}")
        return conversation_id

    def reachable(self, agent: str) -> bool:
        return agent in self.reachable_agents

    def outreach_ready(self) -> bool:
        return self.ready


def _live_process(model: str | None = None, busy: bool = False) -> MagicMock:
    p = MagicMock()
    p.stop = AsyncMock()
    p.wait_until_idle = AsyncMock()
    p.is_alive = True
    p.busy = busy
    p.model = model
    p.reap_threshold = 3600.0
    p.background = []
    return p


def place(runtime, conv: str, process, agent: str = "main", *, running: str | None = None):
    """Put *process* in *runtime*'s pool as conversation *conv*'s process; returns its slot.

    *running* marks a turn holding it (its priority), as while a turn runs.
    """
    import time

    from claude_assistant.agent_runtime import _Slot
    slot = _Slot(conv, agent, process, running=running, last_activity=time.monotonic())
    runtime._slots[conv] = slot
    runtime._activity[conv] = (agent, slot.last_activity)
    return slot


class _FakeProcess:
    """Stands in for AgentProcess: records starts and stops, echoes messages."""

    def __init__(self, model: str | None = None, cwd: Path | None = None) -> None:
        self.model = model
        # Where it would run (``build_process`` passes its starting directory); the temp dir when built by hand.
        self.cwd = cwd or Path(tempfile.gettempdir())
        self.is_alive = False
        self.busy = False
        self.session_id: str | None = None
        self.context_pct = None
        self.turn_model: str | None = None
        self.starts: list[tuple[str | None, bool]] = []
        self.stops: list[bool] = []
        self.release: asyncio.Event | None = None
        self.reap_threshold = 3600.0
        self.background: list = []
        self.on_background = None
        self.on_steers = None
        self.steers_waiting = 0
        self.prepared = 0

    async def start(self, session_id: str | None = None, run_hooks: bool = True) -> None:
        self.is_alive = True
        self.starts.append((session_id, run_hooks))
        self.session_id = session_id or f"session-{len(_FakeProcess.made)}"

    async def stop(self, run_hooks: bool = True) -> None:
        self.is_alive = False
        self.stops.append(run_hooks)

    async def prepare(self) -> None:
        self.prepared += 1

    async def wait_until_idle(self) -> None:
        pass

    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        if self.release is not None:
            await self.release.wait()
        return TurnResult(f"reply to {content}")

    made: list["_FakeProcess"] = []


def _fake_build(**kwargs: Any) -> _FakeProcess:
    process = _FakeProcess(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


class _CompactingProcess(_FakeProcess):
    """A fake whose turns leave the context at ``turn_pct`` and whose /compact shrinks it."""

    turn_pct = 50.0
    # What the CLI answers to /compact; anything but "" means it did not compact.
    compact_reply = ""

    def __init__(self, model: str | None = None, cwd: Path | None = None) -> None:
        super().__init__(model, cwd)
        self.sent: list[tuple[str, dict]] = []

    async def send_message(self, content: str, **kwargs: Any) -> TurnResult:
        self.sent.append((content, kwargs))
        if content == "/compact":
            if not self.compact_reply:
                self.context_pct = 3.0
            return TurnResult(self.compact_reply)
        self.context_pct = self.turn_pct
        self.turn_model = "claude-opus-5-5"
        return TurnResult(f"reply to {content}")


def _compacting_build(**kwargs: Any) -> _CompactingProcess:
    process = _CompactingProcess(kwargs.get("model_override"), kwargs.get("cwd"))
    _FakeProcess.made.append(process)
    return process


def _ticks(n: int) -> Any:
    """Stand-in for asyncio.sleep: returns *n* times, then cancels the loop sleeping."""
    calls = 0

    async def sleep(delay: float) -> None:
        nonlocal calls
        calls += 1
        if calls > n:
            raise asyncio.CancelledError

    return sleep


class Said:
    """Records what was said in labelled conversations of one agent, as turns record it.

    A label of digits is a conversation in that Discord thread; ``ids``
    maps each label to its conversation.
    """

    def __init__(self, store, agent: str = "main") -> None:
        self.store, self.agent, self.ids = store, agent, {}

    def conversation(self, label: str, kind: str = "chat") -> str:
        if label not in self.ids:
            link = ("discord", label) if label.isdigit() else None
            self.ids[label] = self.store.conversations.create(
                self.store.topics.id_of(self.agent), kind, link=link,
            ).id
        return self.ids[label]

    def record(self, label: str, kind: str, role: str, text: str, at: float | None = None) -> None:
        conversation = self.conversation(label, kind)
        self.store.messages.record(conversation, "agent" if role == "assistant" else role, kind, said=text, at=at)

    def set_title(self, label: str, title: str) -> None:
        self.store.conversations.set_title(self.conversation(label), title)


def damage_archive(path: Path) -> None:
    """A SQLite file with rows, two of its pages then scribbled over: it opens, but fails quick_check."""
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, text TEXT)")
    db.executemany("INSERT INTO messages (text) VALUES (?)", [(f"message {i} " * 30,) for i in range(300)])
    db.commit()
    db.close()
    data = bytearray(path.read_bytes())
    middle = len(data) // 4096 // 2
    for page in (middle, middle + 1):
        for offset in range(page * 4096 + 200, page * 4096 + 1500):
            data[offset] = 0xAB
    path.write_bytes(bytes(data))


# Agent names the schedule tests use; each gets a topic.
SCHEDULE_TEST_AGENTS = (
    "main", "journalist", "other", "t", "deleted_agent", "bookworm", "analyst", "coach",
    "a", "b", "c", "d", "e", "a1", "a2", "a3", "a4", "p", "q", "r", "s",
)


def make_topics(store, home: Path, labels=("main",), *, titles: dict[str, str] | None = None,
                channels: dict[str, str] | None = None, caps: str | None = None):
    """The instance at *home* for a test: its workspace, the root and a top-level topic per label; its ``Layout``.

    A topic's folder is ``<label>-00000N`` (made), its title ``titles[label]`` or the label, its Discord
    channel ``channels[label]``; settings are empty (it inherits everything). Labels already there are kept.
    """
    import time

    from claude_assistant.layout import CAPS_KEY, Layout
    from claude_assistant.store.ids import new_id

    layout = Layout.open(home, store)
    root = store.topics.root().id
    for label in labels:
        if store.topics.by_agent(label) is not None:
            continue
        n = store.db.one("SELECT count(*) FROM topics WHERE parent_id=?", (root,))[0]
        now = time.time()
        store.db.execute(
            "INSERT INTO topics(id, parent_id, agent, title, position, folder, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_id("t", now), root, label, (titles or {}).get(label, label), n, f"{label}-{n:06d}", now, now))
        layout.agent_dir(label).mkdir(parents=True, exist_ok=True)
        if (channels or {}).get(label):
            store.topics.link(store.topics.id_of(label), "discord", channels[label], actor="test")
    if caps:
        store.set_meta(CAPS_KEY, caps)
        layout = Layout.of(home, store)
    return layout


def schedule_state(path: Path, agents=SCHEDULE_TEST_AGENTS):
    """A store at *path* with topics for *agents*, and its ScheduleStore and FiringHistory."""
    from claude_assistant.firing_history import FiringHistory
    from claude_assistant.schedule_store import ScheduleStore
    from claude_assistant.store import Store

    store = Store.open(path)
    make_topics(store, path.parent.parent, agents)
    return ScheduleStore(store), FiringHistory(store)


# --- Protocol v2: Cloudflare Access with keys made here, and a connector on a scripted runtime ---

ACCESS_TEAM = "alan.cloudflareaccess.com"
ACCESS_AUD = "4714c1358e65fe4b408ad6d432a5f878f08194bdb4752441fd56faefa9b2b6f2"
ACCESS_PHONE = "e3674c29d2a7f6c48e25b6c1f0b5c3b4.access"


class AccessKeys:
    """One signing key of a fake Access team, its certs endpoint (``certs``), and tokens it signs."""

    def __init__(self) -> None:
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.fetches = 0

    def certs(self, url: str) -> dict:
        import json

        import jwt

        self.fetches += 1
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.private.public_key()))
        return {"keys": [{**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}]}

    def token(self, **claims: Any) -> str:
        import time

        import jwt

        now = int(time.time())
        payload = {"aud": [ACCESS_AUD], "iss": f"https://{ACCESS_TEAM}", "iat": now, "exp": now + 3600, "type": "app",
                   **claims}
        return jwt.encode(payload, self.private, algorithm="RS256", headers={"kid": "k1"})


class V2Harness:
    """The app connector with protocol v2 behind fake Access, on the real core, runtime and store.

    Turns run in ``ScriptedProcess`` (``scripts`` sets them); push is a
    ``FakePush``; titles are a fixed string. ``headers`` signs Alan in from
    the web; ``api`` prefixes ``/app/v2``. ``discord`` is a stand-in for the
    Discord connector, attached beside the app.
    """

    TOKEN = "app-secret"
    URL = "https://claub.example.com"  # app.url: the web app's origin

    def __init__(self, tmp_path: Path, monkeypatch, *, max_processes: int = 4,
                 web_root: Path | None = None, webpush: bool = False, config: dict[str, Any] | None = None) -> None:
        """*config* sets further ``AssistantConfig`` fields (``schedules_enabled=False``, ...)."""
        from starlette.testclient import TestClient

        from claude_assistant import app_connector as app_module
        from claude_assistant.access import AccessConfig, build_app_auth
        from claude_assistant.agent_runtime import AgentRuntime
        from claude_assistant.app_connector import AppConnector
        from claude_assistant.claub_core import ClaubCore
        from claude_assistant.config import AssistantConfig
        from claude_assistant.discord.connector import DiscordConnector
        from claude_assistant.reach import ReachStore
        from claude_assistant.scripted import ScriptedProcess, ScriptedRouter, Scripts
        from claude_assistant.store import Store

        self.keys = AccessKeys()
        self.config = AssistantConfig(
            app_enabled=True, max_processes=max_processes,
            app_access=AccessConfig(ACCESS_TEAM, ACCESS_AUD, ("alan@example.com",), {ACCESS_PHONE: "pixel-9"}),
            app_min_clients={"web": 3}, app_web_root=str(web_root) if web_root else None,
            app_url=self.URL, **(config or {}),
        )
        self.scripts = Scripts()
        self.router = ScriptedRouter()
        # Top-level topics main (titled Main, Discord channel 100) and research.
        store = Store.open(tmp_path / "data" / "claub.sqlite3")
        layout = make_topics(store, tmp_path, ("main", "research"), titles={"main": "Main"}, channels={"main": "100"})
        self.store = store
        runtime = AgentRuntime(
            config=self.config, layout=layout, store=store, config_dir=None, mcp_config=None, all_skills=[],
            process_factory=lambda agent, conv, **_: ScriptedProcess(agent, conv, self.scripts),
        )
        self.reach = ReachStore(store)
        self.core = ClaubCore(config=self.config, runtime=runtime, features=default_features(self.config), reach=self.reach)
        self.discord = FakeConnector(("main", "research"), like=DiscordConnector)
        self.core.attach(self.discord)
        self.push = FakePush()
        self.webpush = FakeWebPush() if webpush else None
        auth = build_app_auth(self.config, fetch=self.keys.certs)
        self.app = AppConnector(
            self.core, port=0, reach=self.reach, push=self.push, files_dir=tmp_path / "data" / "app-files",
            avatars_dir=tmp_path / "avatars", v2_auth=auth,
            min_clients=self.config.app_min_clients, webpush=self.webpush,
            # The scripted router, unless the instance turns routing off (then the app's own choice).
            router=self.router if self.config.router_enabled else None,
        )
        self.core.attach(self.app)

        async def title(source, model, providers):
            return "Drill pick"

        monkeypatch.setattr(app_module, "generate_title", title)
        self.client = TestClient(self.app.app)
        self.client.__enter__()
        self.headers = {"Cf-Access-Jwt-Assertion": self.keys.token(email="alan@example.com", sub="u1"),
                        "X-Claub-Client": "web/5"}

    def topic(self, agent: str = "main") -> str:
        return self.store.topics.id_of(agent)

    def get(self, path: str, **kw: Any):
        return self.client.get("/app/v2" + path, headers={**self.headers, **kw.pop("headers", {})}, **kw)

    def post(self, path: str, body: Any = None, **kw: Any):
        return self.client.post("/app/v2" + path, json=body, headers={**self.headers, **kw.pop("headers", {})}, **kw)

    def run(self, fn, *args: Any, **kwargs: Any):
        from functools import partial

        return self.client.portal.call(partial(fn, *args, **kwargs))

    def close(self) -> None:
        self.run(self.app.close)
        self.client.__exit__(None, None, None)
        self.store.close()


def _load_sealing():
    """The conformance suite's client side of sealed secrets (``protocol/v2/conformance/sealing.py``)."""
    path = Path(__file__).resolve().parents[2] / "protocol" / "v2" / "conformance" / "sealing.py"
    spec = importlib.util.spec_from_file_location("conformance_sealing", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sealing = _load_sealing()


def sealed(request: dict, value: str | None) -> dict:
    """The body that answers secret *request* with *value* as a client seals it; None skips."""
    return {"value": None} if value is None else {"value": None, "sealed": sealing.seal(request, value)}


def v2_valid(name: str, value: Any) -> None:
    """Assert *value* is a valid *name* of protocol/v2/schema.json (integers must be JSON integers)."""
    import json

    import jsonschema

    schema = json.loads((Path(__file__).resolve().parents[2] / "protocol" / "v2" / "schema.json").read_text())
    checker = jsonschema.Draft202012Validator.TYPE_CHECKER.redefine(
        "integer", lambda _c, v: isinstance(v, int) and not isinstance(v, bool))
    validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, type_checker=checker)(
        {"$ref": f"#/$defs/{name}", "$defs": schema["$defs"]})
    errors = sorted(validator.iter_errors(value), key=lambda e: len(list(e.absolute_path)))
    assert not errors, f"not a valid {name}: {errors[0].message} at {list(errors[0].absolute_path)}"


# A fixed instance key for unit tests of the harness servers (``embedded_mcp.HarnessAuth``).
HARNESS_KEY = "ab" * 32


def harness_auth():
    from claude_assistant.embedded_mcp import HarnessAuth
    return HarnessAuth(HARNESS_KEY)


def harness_request(agent: str, conversation: str = "c_calling") -> MagicMock:
    """A harness tool call's request from *agent*'s process in *conversation*, with its token."""
    request = MagicMock()
    request.headers = {key.lower(): value for key, value in harness_auth().headers(agent, conversation).items()}
    return request
