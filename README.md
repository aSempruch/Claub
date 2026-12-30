# Claub

A Discord bot that gives Claude Code agents persistent channels. Each agent gets its own Discord channel, a long-running streaming process, and optional cron schedules — all running in Docker.

## Architecture

```
Discord User
    │
    ▼
Connectors
  DiscordConnector (discord.py)
    └─ Router ──► channel ID → topic
    │
    ▼
Core: ClaubCore
    │
    ├─ AgentRuntime — a process per active conversation, in a capped pool
    │   └─ Long-running `claude --output-format stream-json`
    │   └─ Communicates via stdin/stdout JSON events
    │   └─ Lazy startup, supervised; turns queue by priority when the pool is full
    │
    ├─ Scheduler (one due-loop over the store's schedules)
    │   └─ Agents manage their own cron schedules via MCP tools
    │
    └─ MCP Server (FastMCP, localhost:9400)
        └─ Schedule management tools exposed to agents
```

## Highlights

- **Persistent streaming** — each active conversation runs in a long-lived `stream-json` process, not one-shot invocations, so two threads of one agent run at once. At most four live at once by default (`runtime.max_processes`); beyond that, turns queue (chat first, then schedules and heartbeats, then tidy-ups) and the least recently used idle process makes room.
- **A thread per conversation** — a message in an agent's channel opens a Discord thread, and that thread is one conversation: reply there to continue it, post in the channel again to start another. Threads are renamed to a 2-4 word title so the thread list stays easy to scan. Scheduled and heartbeat posts open their own threads too.
- **Optional voice channel** — an agent can join one configured Discord voice channel as a fresh copy of itself, talk through the Mac Mini's streaming speech service (speaking replies while they are generated), stay silent when appropriate, and hand off results to its text session when you leave.
- **Lazy startup with supervision** — processes start on first message or scheduled trigger. A supervisor reports dead processes in their conversation; an idle reaper stops each one after a random idle time (median about 40 minutes).
- **Per-agent persistent Playwright sessions** — each agent has its own browser profile (its topic's `browser_profile`: cookies, localStorage, saved logins) that survives bot and host restarts. Log into a site once as one agent and stay logged in; other agents on the same site are cleanly isolated. The browser runs on the host behind one authenticated bridge, which starts an agent's browser on its first tool call; a small MCP server in the container (`playwright`, [`mcps/browser/`](mcps/browser/)) calls it with the instance's secret and keeps every file the agent saves or uploads inside the container. See [`scripts/playwright-bridge/`](scripts/playwright-bridge/README.md).
- **Agents as topics** — each agent is a top-level topic in the instance's database, with child topics below it; settings inherit down the tree, and each topic's `TOPIC.md` adds to the instance's `INSTRUCTIONS.md`. See [`example-claub/`](example-claub/).
- **Agent memory: notes plus a searchable archive** — agents keep curated notes in their topic folders (mandatory startup reads, write-time pruning, bounded growth), and Claub archives every conversation as it happens: what was said, not tool output. A `memory` MCP searches the archive and the notes together (SQLite full-text search, keywords with stemming), and after a busy stretch the heartbeat wakes the agent, unseen, to tidy its notes from what it was told.
- **Human-like scheduling** — agents use one-shot schedules with natural time variation instead of rigid cron. A lognormal jitter model and beta-distributed skip probability make agent check-ins feel organic.
- **Embedded MCP server** — agents manage their own schedules via MCP tools. Density limits prevent runaway schedule creation (per-agent max 6 firings/24h and 30/7d, with a global backstop), and a randomized per-agent heartbeat does Claub's upkeep in code, with no model call: it tells an agent about one-shots missed while the bot was down, asks it once to rebuild a schedule chain that ended, and has it tidy its memory.
- **Agent-authored skills and subagents** — agents write their own skills to `skills/` and saved subagents to `subagents/` in their topic folders, which Claub loads across every backend (Claude, Gemini/`agy`, Codex, OpenCode) without write access to `.claude/` (which would let them escalate permissions).
- **Sandboxed shell for every agent** — a standard `run`/`install` MCP backed by a host-side exec bridge: each call runs in a throwaway container with only the instance's workspace mounted, behind its own LAN-blocking firewall. One bridge serves every Claub instance on the host, and the instance's secret decides which workspace it can reach. See [`scripts/exec-bridge/`](scripts/exec-bridge/README.md).
- **More than Claude** — a conversation's model picks its CLI: Claude Code, Gemini through Antigravity (`agy`), or OpenAI models through Codex's official [ACP](https://agentclientprotocol.com) adapter (`codex-acp`, on machine topics). Every backend but Claude Code speaks the Agent Client Protocol, so another ACP agent is a small subclass.
- **Docker isolation** — container provides filesystem boundaries. No macOS Seatbelt sandbox needed. See [`docs/sandbox-investigation/`](docs/sandbox-investigation/) for the security analysis.

## Included MCP Servers

| Server | Description |
|--------|-------------|
| [`mcps/git/`](mcps/git/) | Workspace-scoped git operations with path containment validation (15 tools); refuses repositories whose own config names a program git would run |
| [`mcps/sandbox/`](mcps/sandbox/) | Standard for every agent: shell commands and package installs in throwaway containers through the host exec bridge, with a persistent working directory and env (3 tools) |
| [`mcps/browser/`](mcps/browser/) | The agent's browser (`playwright`): forwards tool calls to the host's browser bridge, saves `filename` output and reads uploads inside the container |
| [`mcps/file-download/`](mcps/file-download/) | Least-privilege URL → workspace fetch: SSRF-blocked, size-capped, path-validated (1 tool) |

`personal/` is an optional git submodule, the maintainer's private servers for his own instances. Clone without
`--recurse-submodules` (a plain `git clone`): Claub builds, runs and passes its tests with `personal/` empty. When
the submodule is checked out, the image build copies its `personal/mcps/*` into `/app/mcps/` beside these.

## Tech Stack

Python 3.12 · discord.py · Claude Code CLI · FastMCP · SQLite · croniter · Docker

## Quick Start

Claub requires the [versioned configuration](example-claub/README.md) in
`config/claub.yaml`. The agents are topics in the instance's database, made
once it runs.

```bash
# Create a new instance from the current example
mkdir -p ~/claub
cp -R example-claub/config ~/claub/

# Fill in your Discord user ID in ~/claub/config/claub.yaml
# Set your bot token and instance path in your private environment
# Authenticate Claude CLI: a one-year token from `claude setup-token`, set as
# CLAUDE_CODE_OAUTH_TOKEN in the same environment (an API key or a cloud provider
# also works). The bot refuses to start on a refreshable /login or none.
# Build and start from the source repository
docker compose up -d

# The first start creates an empty database. Make the first agent, a top-level topic:
topics() { docker compose exec claub /app/bot/.venv/bin/python -m claude_assistant.topics /claub/data "$@"; }
topics create root "Main"
topics link main discord <channel id>
topics grant main sandbox '*'     # new agents copy Inbox grants (empty by default)
```

The agent answers in that channel at once; give it a `TOPIC.md` with
`topics instructions main <file>` ([`example-claub/README.md`](example-claub/README.md#agents)).

See [`AGENTS.md`](AGENTS.md) for architecture and deployment details.

### Running without Docker

Claub also runs as a plain process on your machine, with the agents on your own Claude Code setup and
the app on loopback. Nothing isolates the agents from the machine then: they have whatever access your
own Claude Code has. You need `uv`, the `claude` CLI on `PATH` with a fixed credential (as above), and
Node only to build the web app.

```bash
(cd web && npm ci && npm run build)          # optional: the web app, served at /
mkdir -p ~/.claub/config && cp example-claub/config/INSTRUCTIONS.md ~/.claub/config/
cat > ~/.claub/config/claub.yaml <<EOF
version: 1
model: sonnet
runtime:
  claude_config: host        # your own Claude Code settings, tools and MCP servers
app:
  enabled: true
  url: http://127.0.0.1:9420
  bind: 127.0.0.1            # loopback only, which app.auth: local requires
  auth: local
  push: false
  web: $PWD/web/dist
EOF
uv run --directory bot claude-assistant      # CLAUB_HOME defaults to ~/.claub
```

Open `http://127.0.0.1:9420`. The admin command is
`uv run --directory bot python -m claude_assistant.topics ~/.claub/data …`. Leave Discord out by not setting
`DISCORD_BOT_TOKEN`, and schedules with `schedules: {enabled: false}`. The sandbox and browser servers
need their host bridges ([`scripts/exec-bridge/`](scripts/exec-bridge/README.md),
[`scripts/playwright-bridge/`](scripts/playwright-bridge/README.md)) and are simply not granted
without them. Instance MCP servers in `~/.claub/mcps/` need `uv sync` in each, which the image's
entrypoint does for you. Test: `bot/tests/test_native_run.py`.

## Channel Commands

These are Discord slash commands; pick them from the `/` menu in an agent's channel
or one of its threads:

| Command | Effect |
|---|---|
| `/clear` | In a thread: clears that conversation's session — the next message there starts fresh. Rarely needed, since a new message in the channel starts a new conversation |
| `/stop` | In a thread: stops that conversation's running turn (it is interrupted; its process and session stay). In the channel: stops every running turn of the agent |
| `/compact` | In a thread: compacts that conversation (summarizes history to free context, same session). Answers with a start notice, then posts a completion notice |
| `/model` | Show the current model: the thread's own, else the channel's default |
| `/model name:{model}` | In a thread, switch that conversation's model; in the channel, set the default for conversations without their own. Persists across `/clear` until reset |
| `/model name:reset` | Drop that override, falling back to the channel default, then the `claub.yaml` / CLI default |

The bot needs the **Create Public Threads** and **Send Messages in Threads**
permissions in agent channels.

`/model` autocompletes from Claude Code's own model list, read at startup from
its `initialize` response, plus Antigravity's (`agy models`) and Codex's (`codex-acp`'s
`session/options`). Any other model ID can still be typed.

Claub registers these as global application commands each time it starts,
replacing whatever else the Discord application had registered. Instances that
share a bot token each answer only in the channels they route. Typing the command
text as an ordinary message just sends it to the agent.

`/clear` and `/stop` take effect immediately on the turn in flight — that's the
point of them: `/clear` stops the thread's process, `/stop` interrupts the turn
(and kills that thread's process only if it has not ended 10 s later). Other
threads are never touched. `/compact` and `/model` never cut into a turn: if the
thread is mid-turn, `/compact` queues behind it (and says so) and `/model` records
the switch, applying it when the turn finishes.

Claub automatically compacts Claude and Codex conversations after 50 minutes
without a turn if at least 40% of the context window is in use. The next message
continues in the same session with a summary. The thread gets a silent note on
success. For Claude the timing targets the one-hour prompt cache. For Codex it
leaves room for the next turn and can use some of your plan allowance.

A message sent while the agent is answering you steers that answer instead of waiting
for it. It joins the running turn after the current tool call, gets a ↪️ reaction, and
the one reply covers both. On Claude Code, if a foreground command or subagent is still
blocking after 3 seconds, Claub asks the CLI to move it to the background so the steer
is read right away while the task keeps running. If the agent had already made its last
tool call, the message is answered right after and appended to that reply. Scheduled and
heartbeat turns can't be steered, so messages sent during them queue as usual.
`/clear` also drops steered messages and messages queued behind the running turn.
Codex turns steer too (the adapter's `_session/steering` extension): Codex takes the message in
at its next step of the same turn. One that arrives as the turn ends queues behind it.
Antigravity turns (`agy acp` 1.5.0+) also steer mid-turn by sending a replacement
`session/prompt` that carries the turn on without cancelling running tools; older versions
queue behind the turn.

In the apps, while a message you sent waits for the running turn (steered and not taken in
yet, or queued behind it), the empty message box keeps Send beside Stop, drawn as a ring:
Send now. It interrupts the running turn (`POST /conversations/{id}/send-now`), so the waiting
message is answered at once; unlike Stop it drops nothing. The Claude CLI keeps a steered
message through the interrupt and answers it in the same turn; a queued turn runs next.

You can watch the
agent work, much like Claude Code's terminal. What it writes before a tool call ("I'll
check your calendar first") and the calls themselves, such as `📖 Read notes.md` or
`🔧 hass.get_state light.desk`, share one activity message that is edited as the
turn goes on. It posts silently, and the reply at the end, which holds only what the
agent wrote after its last tool call, posts as a new message, so a turn notifies you
once, when it is done. The message stays short: once the agent moves on, a step's
calls shrink to one line such as `📖 Read ×6 · ✏️ Edit ×2: app.py`, the step in
progress shows only its last few calls, and on a long turn the oldest steps fold
into one line at the top. A steered message moves later activity below it. Voice
calls show their tool calls in the voice channel's chat (their narration is
spoken). Scheduled and heartbeat turns show nothing.

## Tests

```bash
cd bot
uv run pytest tests/ -v --ignore=tests/test_integration.py
```

The default suite covers process management, scheduling, configuration compilation, MCP tools, routing, and session persistence.

## License

[MIT](LICENSE)
