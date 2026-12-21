# Features: one startup that picks what an instance runs

2026-12-21. Status: approved, being built.

## Why

What an instance runs is decided in many places. `main.py` wires every object by hand, `ClaubCore` owns 37
collaborators, and about 33 checks across 11 files ask the config whether a part is on
(`schedules_enabled`, `app_enabled and schedules_enabled`, `pages is not None`, `titles_enabled`,
`router_enabled`…). The harness MCP servers are a fixed tuple plus one keyword argument and one boolean each
(`HARNESS_SERVERS`, `combine_mcp_apps(reach_app=, pages_app=, …)`, `harness_mcp_config(reach=, pages=, …)`).
Adding or removing a part means touching all of those.

After this change an instance is assembled once, at startup, from a list of **features**. Each feature
owns its own wiring: the harness MCP servers it mounts, the app routes it serves, the loops it runs and what
it stops. The config is read once to choose the list; nothing after startup asks the config whether a part
is on: a part that is off is simply not there.

Not in scope: UI actions the server describes for the apps (no protocol change), and moving the providers'
registry (it is already one module per CLI with `PROVIDERS`; `providers.register` below is the only addition).

## Design

### The instance entry point (`instance.py`)

`instance.py` holds what `main.py` does today, as functions a different entry point can call:

- `Instance` (a small class): `config`, `config_dir`, `home`, `store`, `layout`, `runtime`, `core`,
  `features`, and the connectors' inputs (Discord token, app port, auth).
- `build(features: Callable[[AssistantConfig], list[Feature]] = default_features) -> Instance`: the
  environment and config reading, lock, integrity check, store, runtime and core, in today's order and with
  today's exits and log lines.
- `run(instance)`: attaches the connectors and runs the core (today's `_run_with_app` / `core.run`).
- `main()` = `run(build())`. `main.py` keeps only the process-level parts (logging setup, `.envrc`,
  `use_claub_tmpdir`, snapshot cleanup) and calls `instance.main()`; the console script is unchanged.

A fork's entry point is then:

```python
from claude_assistant import instance
from claude_assistant.features import default_features

def main():
    instance.run(instance.build(lambda config: [*default_features(config), MyFeature()]))
```

### The feature interface (`features.py`)

```python
class Feature:
    name: str                                   # unique; a harness server's name when it mounts one

    def harness_servers(self, core) -> list[HarnessServer]: return []
    def app_routes(self, connector) -> list[BaseRoute]: return []   # given only with the app
    async def start(self, core) -> None: ...    # after the core's own start, before connectors run
    async def stop(self) -> None: ...           # in reverse order, before the runtime stops

@dataclass(frozen=True)
class HarnessServer:
    name: str                 # the MCP server name agents see (``schedules``, ``reach``…)
    path: str                 # mount path on the embedded server (``/reach``; schedules keeps ``/``)
    app: Starlette            # the FastMCP http_app
    subagents: bool           # whether a subagent's process gets it too
```

`ClaubCore.features` is the ordered list, set at construction; `core.feature(Type)` returns the instance
of that type or None. A feature reaches the rest only through `core` (and, for routes, the connector) — the
shared runtime: store, layout, runtime, health, config, connectors.

The embedded MCP server mounts every feature's harness servers (`combine_mcp_apps` takes a list of
`HarnessServer`; `/healthz`, `/status`, `/secret`, `/llm` stay the core's own). `harness_mcp_config` takes
the list of (name, path) for the process: all of them, or those with `subagents=True` for a subagent. The
builder gets the list from the core once the MCP app is built. `HARNESS_SERVERS` stays as the built-in names
claub.yaml may not reuse; the instance also refuses (at startup, with a clear error) a feature server whose
name clashes with a configured `mcp_servers` entry or another feature's.

The app connector serves `AppV2.routes()` plus every feature's `app_routes(connector)` (each wrapped in v2's
authorization the same way), then the web files last, as today.

### Built-in features and how config chooses them

`default_features(config)` is the one place the switches are read:

| Feature | Owns | Chosen when |
|---|---|---|
| `Memory`, `Voice`, `Topics` | their harness servers | always |
| `Subagents` | `subagents` server (not for subagents), `Subagents` object | always |
| `Schedules` | `Scheduler`, `ContinuationLane`, the `schedules` server, `runtime.on_limited`, the app's `/schedules` routes and its schedules in `/sync` | `schedules.enabled` |
| `Reach` | `reach` server (not for subagents), reminder escalation loop | `app.enabled` and `schedules.enabled` |
| `Pages` | `PageHost`, `pages` server, the pages routes | `app.enabled` and `app.url` |
| `Heartbeat` | the per-topic heartbeat loops and their follower | always (each topic's `heartbeat.enabled` stays per topic); its loops get the `Schedules` feature or None |
| `Titles` | provisional → generated titles (app and Discord) | `titles.enabled` |
| `Router` | the message router (`message_router`) | `router.enabled`; otherwise the connector uses `NoRouter` |

The code that today tests a switch asks for the feature instead (`core.feature(Schedules)`), or is moved into
the feature. Behaviour, protocol, logs, `/status` and config keys stay exactly as they are: every existing
test keeps passing unchanged except where it builds the objects by hand (it then passes features).

### Providers

`providers.register(provider)` adds a `Provider` before `PROVIDERS`' fallback (Claude Code stays last), for an
entry point to call before `build`. Nothing else in the providers changes.

## Order of work

1. `features.py` (`Feature`, `HarnessServer`), `combine_mcp_apps` and `harness_mcp_config` over the list,
   `ClaubCore(features=…)`, start/stop calls; the always-on servers (Memory, Voice, Topics, Subagents) as the
   first features. Tests: a test feature's server is mounted and given to processes, a subagent-only filter,
   name clash refused, start/stop order.
2. `instance.py` and the slim `main.py`; `default_features`.
3. `Schedules`, `Reach`, `Pages` moved into features, with their app routes and loops; remove their switches.
4. `Heartbeat`, `Titles`, `Router`.
5. `providers.register`; AGENTS.md architecture section and this spec's status.

Each step leaves the full suite passing and is its own commit.
