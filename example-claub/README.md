# Claub configuration

Copy `config/` to a new instance, fill in its user IDs, and select that
instance through `CLAUB_DATA_PATH`.

The config is `config/claub.yaml`, `config/INSTRUCTIONS.md` (every agent's
instructions) and optional `config/skills/<name>/SKILL.md` directories. The
agents themselves are top-level topics in the instance's database, made after
the first start (see [Agents](#agents)); each one's instructions are its
`TOPIC.md`.

At startup Claub validates the entire document and generates private temporary
adapter files. It does not modify the source config or the workspace during
compilation. The temporary files disappear when the process exits. The normal
bot and debug CLI use the same compilation path.

## Version 1 fields

| Field | Meaning |
| --- | --- |
| `version` | Must be integer `1` |
| `base` | Optional YAML file, relative to config, holding settings shared by several instances (see [Shared base](#shared-base)) |
| `model`, `effort`, `compact_pct` | Model, reasoning effort, automatic compaction threshold |
| `allowed_user_ids` | List of Discord user ID strings (Discord only): only these users' messages, slash commands and voice reach the bot. Empty or missing allows nobody (Claub logs an error at startup when Discord is on) |
| `voice_channel_id` | One Discord voice channel agents may join; omit to disable Discord voice (Discord only) |
| `voice_models.claude` | Optional model for voice calls; defaults to the agent's model |
| `voice_name` | Optional override of the voice server's default TTS voice; a topic's `voice.name` overrides it |
| `dictation_words` | Optional (instance only): words the app's dictation should expect, such as names and jargon (`[Homelab, Komodo, adb]`); Whisper is prompted with them, then the open topics' titles (Claub `AGENTS.md`, `/dictate`) |
| `machines` | Optional (instance only): computers whose topic trees run over SSH, `{<name>: {host, title}}`; `host` is an alias in the instance's `remote/ssh_config`, `title` (default the name) the machine's top-level topic. Their folders are `machines/<name>/topics/`, read-only to agents (Claub `AGENTS.md`, Machines) |
| `embeds` | Optional (instance only): embedding apps, other apps of yours whose objects each get a conversation in one topic, `{<name>: {topic, context, replies}}`. `<name>` is lower-case letters, digits and `-` (not `app` or `discord`) and names the conversations' links; `topic` is a topic id. `context` and `replies` (each optional) are `{url, headers, timeout}`: `context.url` is asked before every turn in such a conversation (its answer may carry files, such as photos, which the agent gets as attachments) and `replies.url` told of every reply (Claub `AGENTS.md`, Embeds); `headers` values may hold `${VAR}` references, filled from the container's environment at each request like `mcp_servers` headers, so secrets stay in the instance's env; `timeout` is seconds, 1 to 120, default 20 |
| `instructions` | Markdown path relative to config; default `INSTRUCTIONS.md` |
| `skills` | Names of permitted global skills in `config/skills/` |
| `files.read`, `files.write` | Enable file capabilities; both default true; write requires read |
| `files.deny` | Workspace-root-relative patterns, e.g. `private/**` or `notes.txt` |
| `files.additional_directories` | Extra absolute file directories |
| `tools.web_search` | Enable native web search; default false |
| `tools.web_fetch` | Enable native page fetch; default false |
| `tools.delegation` | Give agents Claude's `Agent` tool to spawn subagents; default false. Subagents get the same tools and permission rules as the agent |
| `tools.mcp.allow`, `tools.mcp.deny` | Server name → list of exact tool names or `"*"`; denies win |
| `mcp_servers` | Named connection definitions, separate from which tools agents may use; a topic reaches one only through its `grants`. The harness servers `schedules`, `memory`, `voice`, `reach`, `topics` and `pages` are built in (each process gets entries naming its conversation); an entry of one of those names is an error |
| `hooks.start`, `hooks.stop` | Host-managed lifecycle command lists, run around each conversation process |
| `runtime` | `max_processes` (default 4): conversation processes alive at once, running or idle; a voice call has a slot of its own. Beyond it turns queue, user messages first. `pass_env`: container variables every process's environment keeps besides the allowlist, for instance MCP servers that read them directly and cannot be given an `env` block |
| `hooks.pre_tool_use` | Tool guards: a `tools` list of exact names (`mcp__server__tool` or a built-in such as `WebFetch`, no patterns) and a `command`. Claude Code runs the command before each matching call with the call as JSON on stdin; exit 2 blocks it. The image carries a working guard for `WebFetch` at `/app/hooks/` (the repo's `hooks/`) |
| `heartbeat` | `enabled` and `median_minutes` |
| `quiet_hours` | Nightly window in which schedules may not fire and heartbeats wait: `start` and `end` hours (0-23; `end` is the first hour after the window and may be below `start` to wrap past midnight; default 2 and 6) and an optional IANA `timezone` whose clock the hours are read on. Without `timezone` they are the container's own time (`TZ`); with one, say `America/New_York` on a Pacific instance, the window is 2-6 AM Eastern while schedules and the agents' clock stay Pacific |
| `app` | `enabled` (default false): run the app connector and give agents the `reach` server (see [App connector](#app-connector)). Only in the instance's own `claub.yaml`, never in a base |
| `schedules` | `enabled` (default true): the scheduler, the agents' `schedules` server, reminder escalation and the `reach` server. Off, nothing fires on a clock and the app's `/schedules` endpoints answer 503. Only in the instance's own `claub.yaml` |
| `providers` | Optional (instance only): the CLIs this instance runs conversations on, a list of `claude`, `codex` and `agy` (default all three; `claude` is required, it runs every other model name and the one-shot calls). One left out is off: its models are not listed, a `model` or `voice_models` entry naming one is an error, any other model setting naming one makes the turn fail saying so, and its usage is not kept or its CLI used for one-shots. Only in the instance's own `claub.yaml` |
| `titles` | `enabled` (default true): name each new conversation with a one-shot `claude -p`. Off, the title is cut from the first message. Only in the instance's own `claub.yaml` |
| `router` | `enabled` (default true): pick the topic for a message sent without one with a one-shot `claude -p`. Off, it goes to the default topic. Only in the instance's own `claub.yaml` |

The model, effort, compaction, heartbeat, skills and voice fields are the
instance's defaults: a topic's own setting of the same name wins. File
policies, web options, MCP denies and hooks apply to every topic.

## Agents

`claub.yaml` names no agents (`agents` is an unknown field). An agent is a
top-level topic in `data/claub.sqlite3`: its title is the name replies carry,
its label (the title in lower case, made unique) the name its processes answer
to, and its folder `workspace/topics/<label>-<id6>/` holds its `TOPIC.md`,
`memory/` and files. The first start of a new instance creates
the database, the root topic and the workspace, but no agents. Make them with
the admin command inside the running container (or from the app, protocol
v2):

```bash
topics() { docker exec <container> /app/bot/.venv/bin/python -m claude_assistant.topics /claub/data "$@"; }
topics create root "Main"                    # a top-level topic, label main
topics link main discord <channel id>        # its Discord channel
topics grant main sandbox '*'                # it starts with no connections: grant each server
topics set main model=sonnet effort=high
topics instructions main /claub/TOPIC.md     # its TOPIC.md, from a file inside the container
```

Put the agent's stable identity in its `TOPIC.md` (personality, role, what it
remembers and for how long), the rules for every agent in `INSTRUCTIONS.md`,
and what changes with the user's focus in the agent's `memory/`. A `TOPIC.md`
is capped at 4 KB. `topics list` shows the tree, `topics show <topic>` a
topic's own and resolved settings; the other commands are in AGENTS.md,
"Topics".

MCP connections use `transport: stdio` with `command` and optional `args` and
`env`, or `transport: http` with `url` and optional `headers`. Environment
references such as `${TOKEN}` and `${PORT:-9400}` keep credentials out of
config; Claub fills them in from the container's environment when it writes a
process's private MCP file, only for the servers the process's topic is
granted. The process environment itself is an allowlist (`PATH`, `HOME`, `TZ`,
the locale, the Claude token, proxies, the `CLAUB_*` identity): a server that
needs a secret or another variable must name it in its `env` block. Give MCP commands and data paths explicit locations meaningful inside
the container.

`always_load: true` on a server is for an agent that must act fast with one server and only sometimes
needs the rest. In a topic granted it, that server's tools are in the model's context from the start and
every other server's (the harness servers' too) load when the agent searches for them. A topic granted no
such server loads all its tools up front. It works on Claude models only; other CLIs load tools their own way.

**Remote topics.** A topic's `remote` setting (`topics set <topic> remote=<alias>`,
inherited like the others; unset runs here) is an SSH host alias: its
conversations' `claude` runs on that machine, through `ssh -F
remote/ssh_config` (in `CLAUB_HOME`; it names the host, user, key and any
`ProxyCommand`, such as `socat - UNIX-CONNECT:<sock>`; Claub manages no key or
socket, and a turn of a remote topic without the file fails naming it). The
remote machine runs its own Claude Code config and login in `auto` mode, with
only Claub's `CLAUB_*` names added; a topic's `start_dir` there is not checked
here. Mount the workspace, `attachments/` and `CLAUB_TMPDIR` (the private
prompt and MCP files) at the same absolute paths on both machines, so
`CLAUB_TMPDIR` must point inside a shared mount. Each process reaches the
harness servers through its own reverse forward (remote ports 19400-19499);
granted http servers are passed, stdio servers are not (their commands are
this machine's). Stopping a process ends the remote `claude`, not programs it
left running there.

Unknown fields, duplicate YAML keys, malformed values, escaping instruction
paths, ambiguous MCP names, and unsupported options are errors. There
is no native-settings passthrough. Model availability still depends on your account and is verified at runtime.
Native shell is disabled in this mode, and native delegation is off unless
`tools.delegation` enables it; connect an MCP when agents need a shell. Lifecycle hooks are administrator commands,
not agent shell access.

Claude uses its native file tools under the generated permission rules. The
configuration layer does not itself create an OS sandbox; container mounts
define the deployment's isolation boundary.

## Shared base

Several instances on one host can keep their common settings, such as tool
guards, standard MCP servers and bridge hooks, in one file. Mount it read-only
inside each instance's config directory and name it with `base`:

```yaml
version: 1
base: shared/base.yaml   # e.g. a read-only mount at /claub/config/shared
allowed_user_ids: ["123456789"]
```

The base may set any top-level field except `version`, `base`, `app`,
`nightly_commit`, `dictation_words`, `schedules`, `titles`, `router`, `machines`, `providers` and `embeds`.
The instance's `claub.yaml` is laid over it: mappings merge key by key, lists
keep the base's items first and add the instance's new ones, and other values
from the instance win. An instance cannot remove a base list item, so keep
per-instance choices out of the base. Paths inside the base, such as
`instructions`, still resolve relative to the config directory.

[`shared/base.yaml`](shared/base.yaml) is a working base: the `WebFetch`
guard, the agents' browser (`playwright`, the image's `mcps/browser`, which
calls the host's browser bridge, with the process's `CLAUB_CONVERSATION_ID` for
the bridge's browser lease), and the sandbox; it sets no lifecycle hooks. Every
address and secret in it comes from the instance's deploy environment, with no
defaults:

| Variable | What it names |
| --- | --- |
| `CLAUB_BROWSER_BRIDGE_URL` | The browser bridge, e.g. `http://mac-link:9500` |
| `BROWSER_BRIDGE_SECRET` | This instance's secret in the browser bridge's config |
| `EXEC_BRIDGE_URL` | The exec bridge, e.g. `http://exec-bridge:9501` |
| `EXEC_BRIDGE_SECRET` | This instance's secret in the exec bridge's config |
| `CLAUB_VOICE_SERVER_URL` | flash-voice-server, e.g. `ws://mac-link:10301` (see [Voice channels](#voice-channels)) |
| `CLAUB_DICTATION_SERVER_URL` | Optional: flash-voice-server's dictation (`/v1/dictate`), e.g. `ws://mac-link:10301` |
| `CLAUB_DICTATION_STT_URL` | Optional: claub-stt, e.g. `http://stt:10302`; dictation's fallback, or its only path without the above |

The repo's compose file refuses to start without the three addresses and
`BROWSER_BRIDGE_SECRET`. Claub fills in each `${VAR}` in a granted server's
entry when it starts a process, with `CLAUB_AGENT_NAME`,
`CLAUB_CONVERSATION_ID`, `CLAUB_TOPIC_ID` and `CLAUB_BROWSER_PROFILE` set for
that process, and writes the result into the process's private 0600 MCP file. On a Mac that runs the bridges and voice server itself,
`docker-compose.override.example.yml` names the host `mac-link` and
`exec-bridge`.

## Voice channels

Configure one `voice_channel_id` and allow the `voice` server's tools (the
server itself is built in: each process gets its entry):

```yaml
tools:
  mcp:
    allow:
      voice: ["*"]
```

An agent calls `mcp__voice__join_voice_channel(initial_prompt)` while an allowed
user is in that channel. Claub joins as a fresh copy of the invoking agent,
using the same identity and workspace but a separate, non-persistent session.
It joins once its opening reply is ready to play, so the call starts with speech.
The voice copy may answer with exactly `[SILENCE]` to say nothing. It can hand
work such as writing a document to the text agent with
`mcp__voice__message_text_self(message)`; the text agent's reply is posted in
its channel like a normal chat reply. When the
last allowed participant leaves, it sends a concise handoff into the invoking
text agent's normal session, also saved as `voice-debriefs/<timestamp>.md` in the
agent's top-level topic folder. The text agent always posts a short response about the
conversation in its Discord channel. Only one voice session runs at a time.
Speech streams to STT as you talk; Claub ends the turn 1.7 seconds after the last
loud microphone audio, so brief thinking pauses remain in the same turn, then
sends the final transcript to the agent and speaks its reply as it is written. The microphone stays active the whole time, including
while Claub speaks, so you can talk over it. Recognized speech stops the current
turn, and the agent is told how much of its reply you heard. Speech that starts
in the last two seconds of a reply does not count as an interruption. Discord's
echo cancellation keeps Claub's own voice out of the microphone.

To share visual context, post a screenshot in the voice channel's chat while the
voice copy is active. Text messages and attachments from allowed participants
join the same input stream as speech and go only to that temporary voice session. You
can attach other file types too. PNG, JPEG, GIF and WebP reach the agent as
image inputs. Other files are available by temporary path for the agent's file
tools. Voice chat allows at most 8
attachments, 20 MiB each and 32 MiB total; files are removed after their turn. A message without a question can
update context silently with `[SILENCE]`. The usual end-of-call handoff may
summarize relevant conversation context to the text agent. Discord does not
provide bot access to the live screen share video, so sending a screenshot is
necessary for visual context.

Set `voice_models.claude` (or a topic's `voice.model`, or in the app a conversation's own
"Voice model") to select a separate voice model; voice otherwise uses the agent's normal model. Speech goes through the Mac Mini's
flash-voice-server WebSocket streams at `CLAUB_VOICE_SERVER_URL` (required, no
default; for example `ws://mac-link:10301`): live microphone audio to `/v1/stt/stream`, and
replies to `/v1/tts/stream` while they are generated;
Without a `voice_name`, replies use the voice server's default voice, so a change of voice there needs no Claub change. Set `voice_name` in `claub.yaml` only to override it, or a topic's `voice.name` (for example, `topics set tutor 'voice={"name": "george"}'`); the name must be one the server offers, or it falls back to the default. A topic's voice overrides the instance's; `CLAUB_VOICE_NAME` remains the fallback when neither is set. `CLAUB_VOICE_SPEED` (for example `1.2`) makes replies faster (or, below 1, slower) on a server that supports the stream's `speed` parameter. The bot needs Discord
Connect/Speak permissions for the channel and voice-state events.

## Discord, the app, or both

An instance runs with Discord, with the app, or with both. The switch for
Discord is its token: with `DISCORD_BOT_TOKEN` set in the deployment
environment the instance connects to Discord, and without it (unset or empty)
there is no Discord at all. `allowed_user_ids`, `voice_channel_id` and the
topics' Discord channel links (`topics link <topic> discord <id>`) matter
only with Discord; without it they are ignored (startup logs a warning when
the first two are set). An instance with neither Discord nor the app does not
start.

Without Discord, everything goes to the app: conversations agents start,
reminders (an in-app reminder, pushed to every device including browsers,
escalating to a call when a phone can ring), health alerts and failure
notices. An agent's `join_voice_channel` rings the phone in the conversation
it is called from instead of joining a Discord voice channel. The bot logs
`App connector ready on <host>:<port>` once the app API serves; with Discord
it also logs `Discord connected as …`.

## App connector

With `app: {enabled: true}`, the instance also serves the Claub web and
Android apps (protocol v2: `protocol/v2/`) and its agents can reach the user on
the phone. Instances without it are Discord-only and get neither the app port nor
the `reach` server.

```yaml
app:
  enabled: true
  url: https://claub.example.com   # required: the public origin; v2 refuses any other Origin, pages build links from it
  web: /app/web   # optional: the web app's built files (web/dist), served at /
  access:         # the login in front of it (below); without it v2 refuses every request
    issuer: https://auth.example.com/application/o/claub/
    aud: <the proxy provider's client ID>
    secret: ${CLAUB_ACCESS_SECRET}
    emails: [you@example.com]               # people allowed (the web app)
    service_accounts:                       # devices allowed, by username
      claub-phone: android
      claub-shop: {device: shop, embed: shop}   # an embedding app's own login: that embed's conversations only
  min_clients: {android: 14}               # optional: the oldest client build served, per client name
```

### The login in front

Claub has no login page: a proxy in front signs people in and hands over a signed token, which Claub checks
again on every request, so a request that got around the proxy is still refused. Publish the port only where
that proxy reaches it (`127.0.0.1:9420:9420` for one on the same host).

**Authentik** (`issuer`): a *proxy provider* in forward-auth (single application) mode for the app's URL, its
application bound to the people and devices allowed, and a reverse proxy that asks the outpost about each
request, drops any `X-Authentik-*` and `Authorization` header the client sent, and copies `X-Authentik-Jwt`
from the answer. A proxy provider signs with its own client secret (HS256, no public key), so give each
instance its own provider and put that secret in the instance's environment, never in `claub.yaml`. A device
(the phone, a script) signs in with `Authorization: Basic` and a service account's app password; leave
"Intercept header authentication" on. In the Android app that is the app token, written `username:password`.

**An embedding app's own login.** A device named by a string can do everything you can. An app that only keeps an
embed's conversations (`embeds`), and carries its password inside itself, should be `{device: <name>, embed: <embed>}`
instead (the same under Cloudflare's `service_tokens`): it can open that embed's conversations, read, send, stop and
answer in them and follow them live, and everything else is refused or looks as if it did not exist. What the agent
in those conversations may do is still its topic's settings: give that topic only the tools it needs.

**Cloudflare Access** (`team_domain`): the Access application's

```yaml
  access:
    team_domain: example.cloudflareaccess.com
    aud: <the application's audience tag>
    emails: [you@example.com]
    service_tokens: {<client id>.access: script}   # by Client ID
```

`app.web` (an absolute path inside the container; unset, nothing is served
at `/`) serves the web app from the same origin and port as `/app/v2`.
`/app/v2` comes first. `/assets/*` is cached for ever; every
other file (`index.html`, `sw.js`, `manifest.webmanifest`) is `no-cache`, and
`sw.js` may control the whole origin. There is no fallback to `index.html`,
and a path outside the directory (`..`, a link) is 404. The files need the same sign-in
as v2.

The deploy environment, never the repo, supplies:

- `CLAUB_APP_PORT`: the port the connector listens on, on all interfaces
  (default 9420). Publish it in the instance's compose override, for example
  `ports: ["9420:9420"]`.
- `CLAUB_FCM_CREDENTIALS`: the path, inside the container, of the Firebase
  service-account JSON used for push to phones. Without it no phone is pushed
  to; with no device that can be pushed to at all, agents' messages stay in
  Discord.

- `CLAUB_PHONE_CREDENTIALS`: the path, inside the container, of the phone line's JSON file. With it agents get the
  `phone` tools and can call US and Canadian numbers for the user; without it there are none. Mount it read-only,
  outside the workspace. Its keys: `openai_api_key` (an API account with billing: GPT-Live talks), `sip_url`
  (`sips:<trunk>.pstn.twilio.com:5061`), `sip_username` and `sip_password` (a Twilio Elastic SIP trunk with secure
  trunking on and a credential list on its termination side), `number` (your Twilio number, `+1…`), `owner` (the name
  it calls for), and optionally `owner_say` (how to say it) and `voice` (a GPT-Live voice). To hand a call to your own
  phone it also needs `owner_number`, `twilio_account_sid`, `twilio_key_sid` and `twilio_key_secret` (an API key of
  that account), call transfer turned on for the trunk, and a voice URL on the number whose TwiML starts with a
  `<Pause length="5"/>`: the moved call waits there until Claub picks it up.

Web Push (notifications in a browser that has the web app) needs no setup: the
instance makes its own key at the first start, in `data/webpush/` (private to
the instance; never copy it into this repository). If you keep your instance
directory in git, start from this folder's `.gitignore`: it leaves out
`data/webpush/` (that key), `data/harness.key` (the key of the harness MCP
tokens and `/status`), `attachments/` and `data/*.sqlite3*` (the store).

Agents reach the user through the `reach` MCP server: `reach_user(message,
step, reminder, top_step)` sends a message or a reminder at a step (`quiet <
bubble < nag < call`), capped by the topic's `ceiling` and the quiet hours set in
the app, and `list_reminders(days)` reports what became of them. Claub gives
every process its entry (it is built in, like `schedules`, `memory`, `voice`
and `topics`, and names the calling conversation); allow it:

```yaml
tools:
  mcp:
    allow:
      reach: ["*"]
```

The server is mounted only when the app is enabled, so keep the grant out of a
shared base that Discord-only instances also use.

### Hosted pages

With the app, agents can publish an HTML page (a slide deck, a report) at a
private link with the `pages` server: `publish_page(path)` (a folder with
`index.html`, or one HTML file), `page_state(page?)` (what the open tab
passed to `claub.state`, and its actions) and `page_action(name, args?, page?)`
(run one of the page's `claub.action`s in the tab the user is looking at, for
example the next slide). The link is `<app.url>/app/pages/<id>`; it opens
Claub's wrapper, which frames the page in a sandbox (no cookies, no storage, no
network beyond its own files and a few CDNs). Publishing follows `files.read`
and `files.deny`, and leaves out hidden files. Allow the tools (the example
base does; the rule is harmless on instances without pages):

```yaml
tools:
  mcp:
    allow:
      pages: ["*"]
```

The page's own files are served under `/app/pages/v/<token>/` for a view
token only the open wrapper holds. A sandboxed page's requests are
cross-site, so that path must not need the login's cookie: let `/app/pages/v/`
through the proxy without it (for Cloudflare Access, a second application on
that path with a Bypass policy). Everything else, the wrapper at `/app/pages/<id>` included, stays
behind the main application. Files are kept in `data/pages/` (not backed up:
the source stays in the workspace).

The wire contract is `protocol/v2/schema.json` (see `protocol/v2/README.md`).

## Startup

`config/claub.yaml` is required. Claub validates it and generates private runtime
settings at startup; an absent or invalid file stops startup.

## Validation

The configuration suite validates compilation and the generated permissions.
Claude's permission rules are absolute paths in the workspace (`files.deny`
patterns apply inside each topic folder), since its relative rules resolve
against a different base directory.
