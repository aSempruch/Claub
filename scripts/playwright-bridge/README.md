# Playwright Bridge

The host-side front door to the agents' browsers. One bridge serves every Claub
instance on the host: it authenticates each request with the instance's secret,
spawns a per-agent browser server on demand with its own `--user-data-dir` (so
cookies and logins survive bot and host restarts), and forwards tool calls to it
as plain HTTP+JSON. No MCP crosses the network: the MCP server agents talk to
(`playwright`, `mcps/browser` in the image) runs in their container and calls the
bridge.

The browser server is `sleight-mcp` from **sleight** (private repo
[`aSempruch/sleight`](https://github.com/aSempruch/sleight)), installed by the thin
uv project in [`sleight-mcp/`](sleight-mcp/README.md): a Python server on
[Patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright), the Playwright
fork that removes automation leaks at the protocol level, whose input looks like a
person's. The pointer glides on curved, Fitts's-law paths, keys and buttons are
held, scrolling is wheel flicks, and actions are paced. Its tools keep the
Playwright MCP's names and parameters (`browser_navigate`, `browser_snapshot`,
`browser_click`, ...). Why each rule exists is in sleight's `docs/01-lessons.md`;
how Claub uses it is in [Claub's use of sleight](#claubs-use-of-sleight). The
sleight tag is pinned in `sleight-mcp/pyproject.toml` and everything else in
`sleight-mcp/uv.lock`; bump them deliberately.

`bridge.py` uses only the Python standard library, so the launchd job needs no
virtualenv.

## HTTP API

Every request carries `X-Bridge-Secret: <secret>`. The secret selects the
instance: a caller can reach, stop and list only its own instance's browsers.
A missing or unknown secret is `401 {"error":"unauthorized"}`, on every path.
`{agent}` must match `^[A-Za-z0-9_-]+$`, else `404`.

Before the secret is looked at, a connection from an address outside
`allowed_clients` gets `403 {"error":"forbidden"}`. A request must arrive
within 30 s (a stalled client is dropped; a call being forwarded holds its
connection as long as the call runs). At most 64 connections are served at
once; more get `503 {"error":"too many connections"}`. A `/call` body with a
malformed or negative `Content-Length` is `400`, one over 128 MiB `413`, both
answered without reading the body.

| Method and path | What it does |
| --- | --- |
| `GET /tools/{agent}` | `200 {"tools": [{"name", "description", "inputSchema"}]}` from the agent's browser server. |
| `POST /call/{agent}` | Body `{"name": str, "arguments": {...}}`. `200 {"content": [{"type":"text","text"} \| {"type":"image","data":<base64>,"mimeType"}], "isError": bool}`. A tool that fails is `200` with `isError: true`; an unknown tool `404`; a malformed body `400`. Up to 600 s per call. Under the lease (below): `423` when another conversation held it for `lease_wait_s`. |
| `POST /release/{agent}` | The conversation in `X-Claub-Conversation` gives up the profile's lease. `200 {"status": "released" \| "pending" \| "not-held"}`: `pending` while its calls still run at the browser (a stopped turn's long wait); the lease frees when the last one ends. |
| `POST /stop/{agent}` | SIGTERM, 5 s, then SIGKILL; drops the lease. `200 {"status": "stopped" \| "not-running" \| "already-exited"}`. Skipped, `200 {"status": "skipped", "reason": …}`, while a call is in flight or a conversation other than `legacy` holds the lease: an old config's `stop` hook, run when any one conversation's process stops, must not close the browser another conversation uses. |
| `GET /status` | `200 {agent: {"pid", "alive", "port", "lease"}}` for the caller's instance only; `lease` is the holding conversation or null. |

**The lease.** Two conversations of one agent must not drive one Chrome at
once. A `/call` names its conversation in `X-Claub-Conversation`; a caller
without the header (an image from before leases) is one holder, `legacy`. The
first caller holds the profile's lease; its calls run as before, several at
once if it sends them. The lease ends when the holder calls `/release` (the
core does at the end of each turn and when a process stops) or after
`lease_idle_s` (default 120) with no call from it, so a crashed holder frees it.
Another conversation's call waits up to `lease_wait_s` (default 60), then gets
`423 {"error": "the browser is in use by another conversation; try again
shortly"}`, which reaches the agent as a tool error.

**Idle close.** A browser nobody holds is stopped after `idle_close_s`
(default 1800) without calls; its profile stays on disk, so its logins
survive, and the next call starts it again.

`/tools` and `/call` start the agent's browser server first if it is not
running (it opens Chrome only on the first tool that needs the page). A new
server is ready when `GET /tools` with its own token answers `200`; it has 15 s
for that (`504` otherwise; `502` if it exits, or if another process answers on
its port). An instance may have at most `max_browsers_per_instance` servers
running or starting; a request that would start one more is `429` (stop one
first). A server that died is replaced on the next request. A call that
reached a server is never resent: if the server dies during it, that call is a
`502` and the next call gets a new server.

## How a browser server is started

```
SLEIGHT_TOKEN=<fresh random> <sleight_mcp_command...> \
  --http json --files inline --exit-on-stdin-eof \
  --host 127.0.0.1 --port <free port> --user-data-dir <profiles_root>/<instance>/<agent>
```

The port is picked free at spawn time and stays on loopback. The token is new
for every spawn and only in the child's environment; the bridge sends it as
`X-Child-Token`, and the server refuses requests without it, or with a `Host`
other than `127.0.0.1:<port>` / `localhost:<port>`, so a web page in some local
browser cannot drive it. Agents are not listed in the config: any valid agent
name of a known instance gets a profile directory, created on first use.

`--http json` is the plain HTTP+JSON front (not MCP), `--files inline` keeps
the agent's files in its container (below), and the child's stdin is a pipe that
only the bridge holds: with `--exit-on-stdin-eof`, `sleight-mcp` exits when its
stdin reaches end of file, closing Chrome the way it does
on SIGTERM, so if the bridge dies, even by SIGKILL, its servers go with it
instead of keeping the profiles locked. (Run `sleight-mcp --port` by hand with
stdin open, from a terminal, not `</dev/null`.)

**Orphans.** At startup, after binding its port (so a second bridge on the
same port exits before touching anything), the bridge looks for processes
whose command line contains `--user-data-dir=<profiles_root>/` or
`--user-data-dir <profiles_root>/`: browser servers and Chrome left by an
earlier bridge. It sends them SIGTERM, waits 3 s, SIGKILLs what is left and
logs each one (`startup: reaping stale browser process pid=...`). Only
processes under the configured `profiles_root` match.

## Install

0. Install the pinned server and copy its browser config:
   ```
   (cd scripts/playwright-bridge/sleight-mcp && uv sync --frozen --no-dev)
   cp scripts/playwright-bridge/sleight-mcp-config.example.json \
     ~/Library/Application\ Support/claub-playwright-bridge/sleight-mcp-config.json
   ```
   It drives the installed Google Chrome (`channel: chrome`), headed, in a real
   window (`viewport: null`, `window_size`) on the host's own locale and time
   zone, and blocks private origins (see [Security](#security)). No browser
   download is needed. To check it on this host:
   ```
   cd scripts/playwright-bridge/sleight-mcp
   uv sync --frozen                                   # with the dev group (pytest)
   uv run pytest tests -k offline                     # no browser
   SLEIGHT_CHANNEL=chrome uv run python tests/smoke_recorder.py
   SLEIGHT_CHANNEL=chrome uv run python tests/smoke_mcp.py
   SLEIGHT_CHANNEL=chrome uv run python tests/smoke_http.py   # the bridge's mode
   ```

1. Copy `config.example.json` somewhere host-local (e.g.
   `~/Library/Application Support/claub-playwright-bridge/config.json`, mode 600)
   and fill it in:
   - `listen_host`, `listen_port`: where the bridge listens (default
     `127.0.0.1:9500`). Use the host's LAN address only when instances on
     another host must reach it (see [Exposure](#exposure)); that needs TLS.
   - `tls_cert`, `tls_key` (both or neither; required when `listen_host` is not
     loopback): absolute paths of a PEM certificate and its key (mode 600). Make
     a self-signed pair for the name the relay checks:
     `openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650
     -subj /CN=mac-link -addext subjectAltName=DNS:mac-link,IP:127.0.0.1
     -keyout tls-key.pem -out tls-cert.pem`. The relay on the instances' host
     gets a copy of the certificate (never the key) and trusts only that one.
   - `allowed_clients` (optional, default `["127.0.0.1", "::1"]`): the source
     addresses (IP addresses or CIDR networks such as `192.168.0.0/24`) that may
     connect; others get `403` before the secret is checked. Containers on this
     Mac reach the bridge through Colima's host gateway, and the bridge sees them
     as `127.0.0.1` (measured 2026-11-13: `host-gateway` resolves to
     `192.168.5.2` inside the container, but the connection arrives from host
     loopback), so the default admits them. With a LAN `listen_host`, list only
     the address the remote side's traffic arrives from (the tunnel or the
     remote host), not the whole LAN.
   - `max_browsers_per_instance` (optional, default 32): live browser servers
     per instance; one more is `429`.
   - `lease_idle_s`, `lease_wait_s`, `idle_close_s` (optional, defaults 120, 60
     and 1800 seconds): the lease and the idle close (see the HTTP API).
   - `profiles_root`: absolute; profiles live at `<profiles_root>/<instance>/<agent>`.
   - `sleight_mcp_command`: the server and its `--config`; the bridge appends the
     mode, host, port and profile flags.
   - `instances`: one entry per Claub instance, `{"secret": "..."}`, a distinct
     random secret each (`openssl rand -hex 32`). The instance gives the same
     value to its container as `BROWSER_BRIDGE_SECRET`.

   The bridge exits with status 2, naming the problem but never a secret, on an
   unknown key, no instances, an invalid instance name, an empty or duplicate
   secret, a relative `profiles_root`, an `allowed_clients` entry that is not an
   IP address or network (or an empty list), a `max_browsers_per_instance`
   that is not a positive integer, or a lease or idle time that is not a
   positive number.

2. Copy `com.asempruch.playwright-bridge.plist.template` to
   `~/Library/LaunchAgents/com.asempruch.playwright-bridge.plist` and replace the
   `/ABSOLUTE/PATH/TO/...` placeholders plus `YOURNAME`.

3. Create the log directory and load:
   ```
   mkdir -p ~/Library/Logs/claub-playwright-bridge
   launchctl load ~/Library/LaunchAgents/com.asempruch.playwright-bridge.plist
   curl -H "X-Bridge-Secret: $SECRET" http://127.0.0.1:9500/status   # expect {}
   ```
   With TLS: `--cacert tls-cert.pem` and `https://127.0.0.1:9500/status`.

## Wire into the bot

Each instance's container runs the `playwright` MCP server (`mcps/browser`) with
`CLAUB_BROWSER_BRIDGE_URL`, `BROWSER_BRIDGE_SECRET` and `CLAUB_CONVERSATION_ID`
(the process's conversation, sent as `X-Claub-Conversation`); it calls `/tools`
and `/call`. The core calls `/release` with the same secret when a turn ends
and when a conversation's process stops. The server entry is defined once, in
the shared base ([`example-claub/shared/base.yaml`](../../example-claub/shared/base.yaml)); the
instance's deploy environment supplies the two bridge values, which compose
passes with no defaults. A container on this Mac reaches the bridge through the host
gateway (`extra_hosts: ["mac-link:host-gateway"]` in the compose override,
`CLAUB_BROWSER_BRIDGE_URL=http://mac-link:9500`). See the `claub-playwright`
skill.

## Security

The bridge and the browser server run on the host as the operator.

- **Access.** Only the bridge listens beyond loopback, and only for
  `allowed_clients` with a valid instance secret, compared in constant time.
  Secrets and headers are never logged; the log names instance, route and
  status. Browser servers bind `127.0.0.1` and need the per-spawn token plus a
  loopback `Host`.
- **Files.** The browser server reads and writes no agent files. Output tools
  called with `filename` return the complete result, which the container-side
  MCP server writes inside the container; uploads arrive as bytes.
- **Navigation.** `browser_navigate` accepts only http(s) and `about:blank`; with
  `block_private_networks` it refuses internal names (`localhost`, `*.local`,
  `host.docker.internal`, Claub's `mac-link`, `exec-bridge`, `*.claub` ...) and
  hosts that resolve to loopback, private, link-local or CGNAT addresses
  (sleight's `sleight/mcp/guard.py`; Claub's names come from `blocked_hostnames`
  in the browser config).
- `blocked_origins` in the browser config aborts requests to those hosts
  (`ERR_BLOCKED_BY_CLIENT`, reported to the agent as "Blocked"), and
  `service_workers: block` keeps workers from going around it. Entries become
  route globs (`*://host/**`), so write bare hosts, with and without `:*`, not
  `http://10.*`. The example config carries the full list (`localhost`, `127.*`,
  `[::1]`, `10.*`, `172.16-31.*`, `192.168.*`, `169.254.*`, CGNAT, `*.local`,
  `mac-link`, `exec-bridge`, `*.claub` ...).
- There is no tool that runs code in the server or reads host files
  (`browser_run_code_unsafe`, `browser_drop`), and `browser_evaluate` runs in the
  page's isolated world.

The navigation check sees the URL the agent passed, not redirects or in-page
requests, and `blocked_origins` matches the hostname string, so DNS rebinding and
WebSockets are not covered; it is defense in depth, not an SSRF-proof boundary. A
browser config shared by several instances applies to all of them.

### Exposure

With the default `listen_host` the bridge is reachable only from this host
(and its containers, through the host gateway). When `listen_host` is a LAN
address, the bridge speaks only TLS there (it refuses to start without a
certificate): the secret, typed passwords, page snapshots and uploaded files
cross that network encrypted. The instances still speak plain HTTP, to a relay
on their own host that wraps it in TLS, for example nginx's `stream` module:

```
server {
  listen 9500 so_keepalive=on;
  proxy_pass <bridge host>:9500;
  proxy_ssl on;
  proxy_ssl_protocols TLSv1.2 TLSv1.3;
  proxy_ssl_verify on;
  proxy_ssl_session_reuse off;
  proxy_ssl_name mac-link;
  proxy_ssl_trusted_certificate /etc/nginx/bridge-cert.pem;
}
```

The other controls are `allowed_clients`, set to the one address that traffic arrives
from (the tunnel endpoint or the remote host), and the per-instance secret,
which still applies to every request.

## Ops

- Logs: `~/Library/Logs/claub-playwright-bridge/stderr.log` (browser servers'
  own errors land there too)
- Live status: `curl -H "X-Bridge-Secret: $SECRET" http://127.0.0.1:9500/status`
- Restart: `launchctl kickstart -k gui/$(id -u)/com.asempruch.playwright-bridge`
- Stop everything: `launchctl unload ~/Library/LaunchAgents/com.asempruch.playwright-bridge.plist`
  (children get SIGTERM; each quits its Chrome cleanly before exiting)
- Tests: `cd bot && uv run pytest tests/test_playwright_bridge.py
  tests/test_browser_path_integration.py` (the second runs this bridge, the real
  `sleight-mcp` and the container's browser MCP together, without opening a page;
  it skips when `sleight-mcp/.venv` is missing). sleight's own test levels are in
  its repo (`uv run python tests/run_all.py`).

## What agents notice

- **Actions take human time.** Each click glides and settles (about 1–3 s with
  the pre-action pause), and typing runs at about five characters a second.
- **Action results are short.** `action_snapshots: false` makes actions return
  what happened plus the URL and title; agents take `browser_snapshot` (to a file)
  when they need refs.
- **Typing replaces a field's text** (select all, Backspace, then type) unless the
  agent passes `clear: false`.
- **Uploads go through the page's file chooser.** The agent clicks the upload
  control; the result says a chooser opened; `browser_file_upload` then picks
  the files.
- **Dialogs are answered and reported.** Alerts and `beforeunload` are accepted,
  confirms and prompts dismissed, and the next result says so;
  `browser_handle_dialog` sets the answer for the next one.
- **`browser_evaluate` runs in an isolated world.** It sees the DOM but not page
  JavaScript globals, so pages cannot detect it. Read state from the DOM instead.
- **New tools:** `browser_scroll` (wheel flicks, or a ref to bring into view).
  **Absent:** `browser_fill_form` (batch filling is a bot pattern), `browser_drag`,
  `browser_console_messages` (Patchright never enables the Console domain),
  `browser_resize`.
- **No stealth `--init-script` and no fixed viewport.** Patchright plus real Chrome
  already presents genuine values; hand-written navigator overrides are themselves
  detectable, and an emulated viewport would have to be kept consistent with the
  window and screen.

To compare, point a test instance at `https://bot-detector.rebrowser.net/`
and read the result with `browser_evaluate(() => document.body.innerText)`.

## Claub's use of sleight

`sleight-mcp/` holds no code: a uv project (`package = false`) whose only
dependency is `sleight[mcp]` at a git tag (HTTPS; the Mac's GitHub credential
fetches the private repo), plus an exact `patchright` pin. `uv sync --frozen
--no-dev` there puts sleight's `sleight-mcp` script in `.venv/bin`, the path
`sleight_mcp_command` names. To take a new sleight release: bump the tag in
`sleight-mcp/pyproject.toml`, `uv lock`, run the bridge tests above, commit, then on
the Mac `uv sync --frozen --no-dev` and restart the bridge once it is idle.
Changes to the server itself (motor model, tools, guards, the JSON front) go to
sleight, never here; it must not name Claub, so Claub's own service names live in
this folder's `sleight-mcp-config.example.json` (`blocked_hostnames`). Open items
(scroll calibration, fingerprint runs, reading-time pacing) are in sleight's
`docs/04-roadmap.md`.
