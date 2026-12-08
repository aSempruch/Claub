---
name: claub-playwright
description: Use when working on Claub's browser stack — per-agent browser profiles, the host-side browser bridge, the container's playwright MCP (mcps/browser), the sleight-mcp server (human-like input on Patchright), bot detection, "Browser unavailable" or "No file chooser" errors, saving snapshots to /tmp/playwright, browser_file_upload paths, page zoom, or hCaptcha misalignment
---

# Claub Playwright Stack

Each agent gets its **own** persistent browser profile (cookies, localStorage, logins) that survives bot and host restarts, so agents can log into a site once and stay logged in. Other agents on the same site stay cleanly isolated.

**The bot itself is browser-agnostic.** It runs an ordinary stdio MCP server; all browser wiring is config, apart from the one `/release` call the core makes when a conversation's turn ends or its process stops.

## The Path

```
agent ── stdio ──► playwright MCP (mcps/browser, in the container)
                     │ files: writes `filename` output, reads uploads (container paths)
                     ▼ HTTP+JSON, X-Bridge-Secret
                   browser bridge (host, scripts/playwright-bridge/bridge.py)
                     ▼ loopback, per-spawn token
                   sleight-mcp per agent ──► Chrome on profiles/<instance>/<agent>
```

**1. The container's `playwright` MCP** (`mcps/browser/server.py`). Each agent process starts it over stdio, like `mcps/sandbox`. It forwards every tool call to the bridge (`GET /tools/{agent}`, `POST /call/{agent}`) with the instance's `BROWSER_BRIDGE_SECRET` and its process's conversation (`CLAUB_CONVERSATION_ID`, sent as `X-Claub-Conversation`). No MCP crosses the network. Its tool list comes from a cache (`/claub/data/browser-tools.json`), so starting it makes no network call; with no cache it asks the bridge (5 s) and, if the bridge is down, keeps asking in the background (5 s doubling to 5 min) and sends `tools/list_changed` once it answers. The first successful call of a process refreshes the cache and sends `tools/list_changed` when the list differs from the one this process served. A call while the bridge is unreachable returns `Browser unavailable: <reason>`; the next call after the bridge is back works without restarting anything. A 401 says `BROWSER_BRIDGE_SECRET` does not match the bridge config.

**2. The browser bridge** (`scripts/playwright-bridge/bridge.py`, launchd `com.asempruch.playwright-bridge`). Stdlib-only. The secret selects the instance, so an instance can reach, stop and list only its own agents' browsers. It spawns the agent's `sleight-mcp` on the first `/tools` or `/call` on a free loopback port with a fresh token, and replaces one that died on the next request. Agents are not listed in its config: any valid agent name of a known instance gets `profiles/<instance>/<agent>`. Chrome itself starts on the first tool that needs a page. Each child holds a stdin pipe from the bridge and exits when it closes, and at startup the bridge reaps processes still using its `profiles_root`, so a crashed bridge leaves no locked profiles. Limits: `allowed_clients` (source addresses, default loopback; Colima containers arrive as `127.0.0.1`), `max_browsers_per_instance` (default 32, then `429`), 64 connections. API and config: `scripts/playwright-bridge/README.md`.

**The lease.** Two conversations of one agent run at once, but one Chrome must not be driven by both. The bridge leases each profile to one conversation: the first caller holds it until it calls `POST /release/{agent}` (the core does at each turn's end and when a process stops; a release during the holder's own call takes effect when that call ends) or makes no call for 120 s (a crashed holder). `POST /stop/{agent}` is skipped while a conversation holds the lease or a call runs. Another conversation's call waits up to 60 s, then gets `423` ("the browser is in use by another conversation; try again shortly"), which the agent sees as a tool error. A caller without the header is one holder, `legacy` (images from before leases). `GET /status` shows each browser's `lease`. A browser nobody holds closes after 30 min without calls; its profile and logins stay.

**3. Shared-base config** (`example-claub/shared/base.yaml`):

```yaml
mcp_servers:
  playwright:
    transport: stdio
    command: uv
    args: [--directory, /app/mcps/browser, run, server.py]
    env:
      CLAUB_AGENT_NAME: ${CLAUB_AGENT_NAME}
      CLAUB_BROWSER_PROFILE: ${CLAUB_BROWSER_PROFILE}
      CLAUB_CONVERSATION_ID: ${CLAUB_CONVERSATION_ID}
      CLAUB_BROWSER_BRIDGE_URL: ${CLAUB_BROWSER_BRIDGE_URL}
      BROWSER_BRIDGE_SECRET: ${BROWSER_BRIDGE_SECRET}
```

The server is defined once, for every agent; there are no per-agent entries or ports. `CLAUB_BROWSER_BRIDGE_URL` and `BROWSER_BRIDGE_SECRET` come from the instance's deploy environment (compose passes both, with no defaults). Claub fills in the `${...}` references when it writes each process's private MCP file (a topic without the `playwright` grant gets neither the server nor the secret). **The profile is a topic setting**: the server asks the bridge for `CLAUB_BROWSER_PROFILE` (`GET /tools/<profile>`, `POST /call/<profile>`), the topic's `browser_profile`, by default the agent's label; a child topic inherits it unless it sets its own (`python -m claude_assistant.topics /claub/data set <topic> browser_profile=<name>`, a new, logged-out profile). Files stay in the workspace (`CLAUB_WORKSPACE`), and the core releases the lease on the profile.

## Why No Lifecycle Hooks

The bridge starts the browser on the first tool call and closes it after 30 min with no lease and no calls, so no hook starts or stops it. Processes come and go per conversation (idle stops, evictions, idle compaction): a browser tied to a process would relaunch Chrome with each one, and one conversation's process stopping would close the browser another conversation of the agent is using.

## sleight-mcp: Human-Like Input on Patchright

The server is `sleight-mcp` from sleight (private repo `aSempruch/sleight`), installed by the thin uv project `scripts/playwright-bridge/sleight-mcp/` (sleight's git tag in its `pyproject.toml`, the rest in its `uv.lock`; `uv sync --frozen --no-dev`). The bridge runs it as `<sleight_mcp_command> --http json --files inline --exit-on-stdin-eof --host 127.0.0.1 --port {free} --user-data-dir {profile}` with `SLEIGHT_TOKEN` in its environment. It drives the installed Google Chrome, headed, in a real window (no viewport emulation) on the host's own locale and time zone, through Patchright, which patches automation leaks at the protocol level. Every input goes through a motor model measured on real pages: Fitts's-law pointer glides on curved minimum-jerk paths, held keys and buttons, wheel-flick scrolling and paced actions. sleight's docs (`docs/01-lessons.md` first) say why each rule exists.

Tools keep the Playwright MCP's names and parameters, so agent prompts carry over. What agents notice: actions take human time (typing is about five characters a second); actions return a short result, not a snapshot (`action_snapshots: false`); typing replaces a prefilled field; uploads answer the file chooser the agent's click opened; dialogs are answered and reported (`browser_handle_dialog` sets the next answer); `browser_scroll` is new; `browser_evaluate` runs in an isolated world (DOM yes, page JS globals no); `browser_fill_form`, `browser_drag` and `browser_console_messages` do not exist. There is no stealth `--init-script`: hand-written navigator shims made the old stock setup *more* detectable. Details: `scripts/playwright-bridge/README.md`.

To change the server, change sleight (never Claub), run its `tests/run_all.py` (`smoke_http_json.py` drives the bridge's mode end to end), tag a release, then bump the tag here (bridge README, "Claub's use of sleight"). `bot/tests/test_browser_path_integration.py` runs the real bridge, sleight-mcp and browser MCP together without opening a page. Chrome ignores keyboard shortcuts sent over CDP (⌘[, ⌘T), so browser-level actions use Playwright's APIs.

## Files Stay in the Container

sleight-mcp reads and writes no agent files. For the output tools (`browser_snapshot`, `browser_take_screenshot`, `browser_evaluate`, `browser_network_requests`) called with `filename`, it returns the complete result (no 40,000-character cut) and the container's MCP writes it to that path, answering with the usual short confirmation (`Saved the snapshot (N chars) to ...`). A saved file is never truncated.

- **Snapshots and output:** `filename` must be an absolute path whose real path is inside the workspace (`/claub/workspace`) or `/tmp/playwright`. `/tmp/playwright` is an ordinary directory in the instance's container, created by the entrypoint; the agents' file tools may read it. It is shared by all agents of the instance, so when two agents may browse at once, put the agent's name in the file name (`/tmp/playwright/<agent>-snapshot.md`). Instances' instructions tell agents to snapshot to `/tmp/playwright/snapshot.md`, then read that file.
- **Uploads:** an upload takes two calls: the agent clicks the page's upload control (the result says "A file chooser opened"), then calls `browser_file_upload(paths=[...])` with ordinary container paths, e.g. `/claub/workspace/topics/research-1a2b3c/report.pdf` or an attachment under `/claub/attachments/<agent>/`. Each path must be absolute, inside the workspace, `/tmp/playwright` or the agent's attachments, and a regular file; together at most 50 MiB. The MCP reads them and sends bytes. No paths cancels the chooser.

Symlinks and `..` are resolved before the check, paths inside `.git`, `.claude`, `.claude-skills` or `.claude-agents` are refused (the set `mcps/file-download` protects), and a refused path is named in the error before anything reaches the bridge. The write and the upload read then walk the path from the root with directory fds and `O_NOFOLLOW`, so a symlink swapped in while the browser works makes the call fail instead of being followed.

## Guards

- **Navigation** (sleight's `sleight/mcp/guard.py`): http(s) and `about:blank` only; `block_private_networks` refuses internal names (`localhost`, `*.local`, `host.docker.internal`, and Claub's `mac-link`, `exec-bridge`, `*.claub` from `blocked_hostnames` in the browser config ...) and hosts resolving to loopback, private, link-local or CGNAT addresses. `blocked_origins` (with `service_workers: block`) aborts the browser's own requests to those hosts, so pages cannot reach the bridge or the LAN. Entries become route globs (`*://host/**`): write bare hosts, with and without `:*`.
- **Access:** only the bridge listens beyond loopback, and only with a valid instance secret. Browser servers bind `127.0.0.1` and need the per-spawn token and a loopback `Host`.
- **Hook** `webfetch-block-internal.py` on `WebFetch` remains: a built-in tool has no server to put it in (`pre_tool_use` accepts exact built-in names as well as `mcp__server__tool`).

Limits, stated honestly: the navigation check sees the URL the model passed, not redirects or in-page requests, and `blocked_origins` is route-based on the hostname string. A public name that resolves to a private address (DNS rebinding, `localtest.me`) and WebSockets are not covered. These are defense in depth, not an SSRF-proof boundary.

## Page Zoom — Per-Profile, Never init.js

Goal: render at ~80% so more fits in the viewport.

**Do not use `documentElement.style.zoom = '80%'` in init.js.** It breaks hCaptcha: cross-origin iframes (the challenge frame) don't inherit CSS `zoom`, so the captcha lays out smaller than its parent-side iframe element and clicks misalign.

Instead each agent's `Default/Preferences` carries `profile.default_zoom_level` (and `partition.default_zoom_level.x`) — Chromium's **native** zoom (the Cmd+− equivalent), which works in the compositor and propagates to iframes correctly. Pointer coordinates stay consistent with it (the motor model reads the zoomed window's `innerWidth`/`innerHeight`).

For a new agent, run `scripts/playwright-bridge/apply-zoom-prefs.py <instance>/<agent>` before its first browser call; it creates the profile under the bridge config's `profiles_root`. With no arguments it updates every existing profile. Idempotent — but **do not run it while Chrome has the profile open.**

## Common Mistakes

| Symptom | Cause |
|---|---|
| `Browser unavailable: cannot reach the browser bridge` | Bridge down or `CLAUB_BROWSER_BRIDGE_URL` wrong for this host; the next call after it is back works |
| `Browser error: ... (HTTP 401) ... BROWSER_BRIDGE_SECRET` | The instance's secret is missing from, or different in, the bridge config |
| `Browser unavailable: ... HTTP 502/504` | sleight-mcp failed to start: its `.venv` missing (`uv sync --frozen` there) or its browser config invalid (any unknown key exits it, including the old file-roots key) |
| No `playwright` tools at all | No cache yet (`/claub/data/browser-tools.json`) and the bridge did not answer within 5 s when the agent process started; the process keeps retrying and announces the tools once the bridge answers (up to 5 min after it is back) |
| `Browser error: ... HTTP 429 ... max_browsers_per_instance` | The instance already runs that many browser servers; stop idle agents' browsers (`/stop/{agent}`) or raise the key |
| `Browser error: ... HTTP 423 ... in use by another conversation` | Another conversation of the agent holds the browser's lease; it frees at that turn's end, or 120 s after its last call |
| `Browser error: ... HTTP 403` | The container's source address is not in the bridge's `allowed_clients` |
| `filename ... is inside a protected folder` | `filename` or an upload path under `.git` or `.claude*` |
| "No file chooser is open" | Called `browser_file_upload` before clicking the upload control |
| `upload path ... is outside the folders you may upload from` | Path not in the workspace, `/tmp/playwright` or the agent's attachments |
| `Blocked: ...` from a browser tool | sleight-mcp's navigation guard: a non-public URL or scheme |
| Hooks listed in container `settings.json` do nothing | Claub ignores it (`--setting-sources ''`); use `hooks.pre_tool_use` in `claub.yaml` |
| Captcha clicks land wrong | CSS `zoom` in init.js; use per-profile Chromium zoom |
| New agent renders at 100% | Forgot `apply-zoom-prefs.py` after the profile appeared |
| Page globals `undefined` in `browser_evaluate` | Patchright's isolated world; read the DOM instead |
