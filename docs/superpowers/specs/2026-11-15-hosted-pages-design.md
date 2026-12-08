# Hosted pages: design

Date: 2026-11-15. Status: approved by Alan and implemented (branch `pages`; see
"As built" at the end). Inputs: Alan's request
(summarised below) and the decisions he had already made, marked **[Alan]**.
Everything else is Claude's call and can be overturned.

## Why

Alan's agents often make him an HTML slide deck. He clicks through it with the
arrow keys, they get on a call, he reads and asks questions. Today the deck
arrives as a file to download and open, and the agent cannot see where he is.

He wants the agent to publish the page, Claub to host it at a link with a uuid,
and the agent to send the link, which he opens in a new tab. The page and the
agent talk both ways: the agent can see which slide he is on and can flip to the
next one itself. The agent that writes the page decides what data and which
controls it exposes.

## How it works, in one pass

1. The agent writes `deck/index.html` (and its images) in the workspace and calls
   `publish_page("deck")`. Claub copies the folder, gives it a uuid, and returns
   `https://claub.example.com/app/pages/<uuid>`. The agent puts the link in its
   reply.
2. Alan opens it. Claub serves a small wrapper page of its own. The wrapper
   holds the agent's page in a sandboxed iframe and opens a socket back to Claub.
3. In the page, the agent's script calls `claub.state({slide: 3, of: 12})` and
   `claub.action("next", () => deck.next())`. These go by postMessage to the
   wrapper and on to Claub over the socket.
4. During the call the voice copy calls `page_state()` ("he is on slide 3 of 12")
   or `page_action("next")`, which Claub relays to the open tab. The page runs
   its function and replies.

## Decided

### Pull, not push [Alan]

The agent checks the page's state when it wants to. A state change never starts
a turn or adds anything to a conversation. Claub keeps the latest state of each
viewer in memory, and the tools read it.

### Isolation: a wrapper and a sandboxed iframe on the one hostname [Alan, approach Claude's]

The page is untrusted HTML and JS written by an agent, and any agent may have
read a hostile web page. It must not get the web app's authority: the Access
cookie, the API, the web app's storage or its service worker.

- **The wrapper** is Claub's own page at `/app/pages/<uuid>`, behind Access like
  everything else. It is a small static HTML file and script in the bot package,
  not part of the web app's build, so the feature lives in one place. It fills
  the viewport with the iframe, focuses it on load (so the arrow keys go to the
  deck at once), sets the tab title to the page's title, and shows a small dot
  while its socket is connected.
- **The page** is loaded in `<iframe sandbox="allow-scripts allow-popups
  allow-popups-to-escape-sandbox" allow="fullscreen">`, and every page response
  also carries `Content-Security-Policy: sandbox …` with the same flags. That gives
  the page an opaque origin even if its URL is opened directly in a tab: no
  cookies, no storage shared with the app, and same-origin rules treat it as a
  stranger to `claub.example.com`. There is no `allow-same-origin`,
  `allow-forms`, `allow-top-navigation` or `allow-modals`. Popups are allowed so
  that a link in a deck opens. An escaped popup is a normal tab at that URL,
  just as if Alan had clicked the same link in a message, and it gets nothing from
  the page.
- **Why not a separate origin** such as `claub-pages.example.com`: it needs its
  own DNS record, tunnel route and Access hostname for each instance that has
  pages. Worse, a framed page on another hostname has to sign in to Access
  inside an iframe. The Access login page refuses to be framed, and the team
  domain's cookie is third party there, so Safari and Firefox would break. The
  sandbox gives the same isolation on the hostname we already have.
- **Under `/app/`** because the web app's service worker (`web/public/sw.js`)
  ignores `/app/…`. It caches every other navigation it sees as the app shell
  `/`, so a wrapper at `/pages/<uuid>` would overwrite the cached shell.

### Access and view tokens

A sandboxed document has an opaque origin, and browsers treat its subresource
requests (the deck's images, CSS and JS files) as cross-site. Whether the
`CF_Authorization` cookie is sent with them then depends on its `SameSite`
setting and on the browser, so we do not rely on it:

- Opening the wrapper (an Access-verified request) mints a **view token**: 32
  random bytes, bound to that page and kept in memory. The iframe loads
  `/app/pages/v/<token>/index.html`. All of the page's files are under that
  prefix, so relative URLs work.
- A second Cloudflare Access application covers only the path
  `claub.example.com/app/pages/v/` with a **Bypass** policy, so these requests
  reach Claub without the cookie. Claub serves a file only for a live token and
  answers 404 for anything else.
- A token lives while its viewer's socket is open and for 10 minutes after the
  socket closes. A restart forgets every token, and a reconnecting wrapper gets
  a new one (see Restarts).

Access still decides who can view a page. Only an Access-verified request can
open the wrapper and so get a token, and a token is a 256-bit secret that only
that wrapper and the page it frames ever hold. Pages are served with
`Referrer-Policy: no-referrer`, so the token does not leak to a CDN.

### Headers on page responses

- `Content-Security-Policy`:
  `sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox;`
  `default-src 'none';`
  `script-src 'unsafe-inline' 'unsafe-eval' <own> <cdns>;`
  `style-src 'unsafe-inline' <own> <cdns> https://fonts.googleapis.com;`
  `font-src data: <own> <cdns> https://fonts.gstatic.com;`
  `img-src data: blob: <own> <cdns>; media-src data: blob: <own>;`
  `connect-src <own>; frame-src 'none'; form-action 'none'; base-uri 'none';`
  `frame-ancestors https://claub.example.com`.
- `<own>` is the page's own token prefix with its path,
  `https://claub.example.com/app/pages/v/<token>/`, not `'self'` (which
  matches opaque origins inconsistently). A page cannot load or fetch anything
  else on the host, `/app/v2` included. `connect-src` allows the page's own files
  (for example a reveal.js deck that fetches its Markdown) and no other network.
- `<cdns>` is a fixed list: `https://cdn.jsdelivr.net`,
  `https://cdnjs.cloudflare.com` and `https://unpkg.com`. **CDN scripts are
  allowed**, because decks use reveal.js and similar libraries from them. They
  give the page no power it lacks: it already runs whatever script the agent
  wrote, and the agent itself can fetch anything. The tool's description still
  suggests copying libraries into the folder, so the page also works offline and
  with no version drift.
- `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and a
  `Content-Type` from the file's extension.

The wrapper gets its own strict policy: `default-src 'self'` with `frame-src`
set to its token prefix, and `frame-ancestors 'none'`.

### Defence in depth on the API

Protocol v2 (and the page socket) refuse a request that carries an `Origin`
header other than the instance's own origin, `Origin: null` included. The CSP
already keeps the page away from `/app/v2`; this check means a CSP mistake is
not enough on its own to let the page act as Alan. Android sends no `Origin`
and is unaffected. This is a few lines of middleware in the app connector.

### The page-side API [Alan]

Claub adds one inline `<script>` at the start of every HTML file it serves for a
page, so `window.claub` exists before the agent's own scripts run. Agents never
include it themselves and cannot forget it.

```js
claub.state(obj)                     // what the agent can read; latest wins
claub.action(name, fn, description?) // what the agent can trigger; fn(args) may return a value or a Promise
```

- `state` takes any JSON-serialisable object. Calls are coalesced: at most 4
  updates a second reach the wrapper, always the newest.
- `action` registers or replaces a named action. The list of names and
  descriptions is sent along, so `page_state` can tell the agent what it may
  call.
- Before the script answers an action, it flushes any pending state. So
  `page_action("next")` returns the state after the action has run (slide 4,
  not slide 3).

### The bridge

- **Page ↔ wrapper.** When the iframe loads, the wrapper creates a
  `MessageChannel` and posts one port to `iframe.contentWindow` with target
  origin `*` (the only target an opaque origin can have). After that, all
  traffic goes over the port, which no other window holds. The wrapper accepts
  that first handshake only where `event.source === iframe.contentWindow`. The
  in-page script accepts its port only from `window.parent` and with
  `event.origin` equal to Claub's origin, written into the script when it is
  injected.
- **Wrapper ↔ Claub.** A WebSocket, `/app/pages/<uuid>/socket`, checked by Access
  and the origin check like `/app/v2/events`. Its frames are JSON. From the
  wrapper: `state {state}`, `actions {list}`, `active {visible}` and
  `result {call_id, ok, value | error}`. From Claub: `hello {token}`,
  `action {call_id, name, args}` and `reload`.
- **Not part of protocol v2.** The wrapper and the server ship in one image and
  only Claub's own wrapper speaks this socket, so it needs no versioning, schema
  entry or conformance group. It does not ride on `/events` either: the wrapper
  tab is not the web app and has no feed to follow, and a socket per viewer
  makes "is a viewer open, and since when" simply "is a socket open".

### Agent tools: a `pages` harness server [Alan, details Claude's]

Agents' Claub tools are FastMCP servers mounted in the bot's embedded MCP app on
`127.0.0.1:9400` (`embedded_mcp.py`). Each process gets them as `http` entries
naming its agent and conversation (`harness_mcp_config`), and each tool reads
them with `caller()` (as `reach_server.py` does). Pages follow that pattern:
`pages_server.py`, mounted at `/pages/mcp`, `pages` added to `HARNESS_SERVERS`,
and included by `harness_mcp_config` only on instances with the app (like
`reach`). The shared base's `tools.mcp.allow` gets `pages: ["*"]`.

- **`publish_page(path) -> {id, url, updated, viewers}`.** `path` is a file or a
  folder, absolute or relative to the workspace. It is confined like a `[FILE:]`
  marker (`file_sender._confined` over `Layout.agent_file_roots`, so never inside
  `.git` or `.claude*`). A folder must contain `index.html`. A single file
  becomes the page's `index.html`, alone, so a deck with images is published as
  its folder. Symlinks are refused. **The same real path publishes to the same
  page** (unique per agent): republishing replaces the files, keeps the link, and
  sends `reload` to every open viewer.
- **`page_state(page?) -> {id, title, url, viewer, state, state_at, actions}`.**
  `viewer` is `{open, since, viewers, visible, last_active}` when a tab is open,
  else `{open: false, closed_at}` with the last state seen. `page` is an id or the
  link. Leaving it out means the page Alan looked at most recently among those
  with a viewer open (an error if none is), which is the useful default on a
  call ("what slide am I on?").
- **`page_action(name, args?, page?) -> {value, state}`.** It goes to the active
  viewer (below) and waits at most 5 s. It fails clearly when no viewer is open
  ("No one has 'Q3 deck' open; it was closed at 14:02"), for an unknown action
  (naming the ones there are), and on timeout or a thrown error.
- A page belongs to its agent: any conversation of that agent, its voice copy
  included, can read and drive it. Another agent's page id is "no such page".

### Calls [Alan: the voice side must be able to use the tools]

How the voice copy gets its tools today: `AgentRuntime.build_process(voice=True)`
builds it on the one start path, with the same grants and `_identity`. So its
harness MCP config points at the same embedded server, naming the call's
conversation, and its allow rules are the instance's. Its prompt is
`voice.opening_prompt` plus, appended to its system prompt, the conversation as
Alan saw it (`call_transcript.py`). So:

- **Tools: nothing extra.** With `pages` a harness server and allowed in the
  base, the voice copy has `page_state` and `page_action` the way it has
  `message_text_self`.
- **Knowing the page: one addition.** `build_process(voice=True)` appends a short
  "Pages open now" section after the call transcript: each of the agent's pages
  with a viewer open, with its title, id and actions, and the line "Use
  page_state and page_action to see and steer them; Alan sees the page, not your
  words about it." A page opened after the call starts is still found, because
  `page_state()` with no argument picks it and a link in the transcript names it.
- **Speed.** A relay is one socket round trip, well inside a spoken pause. The
  5 s cap keeps a stuck page from stalling the call.

### Multiple tabs

Every open wrapper is a viewer with its own state. The **active viewer** is the
one with the latest of: its socket opening, a key or pointer event inside the
page (the injected script reports these at most once a second), or its tab
becoming visible or focused. `page_state` reports the active viewer's state and
how many viewers there are. `page_action` goes only to the active viewer, so the
deck Alan is looking at flips and a forgotten tab does not.

### Storage and lifecycle

- A `pages` table, added as the next migration in `store/schema.py`: `id` (uuid4),
  `agent` (the top-level topic id), `source` (the real path, unique with
  `agent`), `title` (from `<title>`, else the folder name), `conversation` (the
  one that last published it), `version`, `bytes`, `created_at` and
  `updated_at`. It is not in the change feed, since no client lists pages.
- Files live in `data/pages/<id>/`. A publish copies into a temporary folder
  beside it, then swaps it in with a rename, so a viewer never sees a half-copied
  page. They are not backed up, like `data/app-files/`: the source stays in the
  workspace, which is in the instance's git repo.
- **No expiry.** Pages are small and few, and an old deck's link should keep
  working. Removing pages can come later if the folder grows.
- Viewer state is in memory only (one write per slide flip is not worth storing).

### Restarts

A restart (or deploy) closes every socket. The wrapper reconnects with backoff
(1, 2, 5, 10 s, then every 10 s) and leaves the iframe alone, so the slide Alan
is on stays. On `hello` it resends its last state and action list and keeps the
new token for any later reload. Until a wrapper is back, `page_state` reports no
viewer open. Images loaded lazily under the old token could 404 until a reload,
which is acceptable for a restart. Deploys already wait for voice calls to end.

### Limits

- A page: at most 25 MB and 500 files (checked before copying, with a clear
  error).
- A state: at most 64 KB as JSON. The wrapper drops a larger one with a console
  warning, and `page_state` says the last state was too large.
- Action args: at most 16 KB. An action result: at most 64 KB. At most 50
  actions, with names matching `[A-Za-z0-9_.-]{1,64}`.
- Socket: frames of at most 128 KB, and at most 20 frames a second per viewer
  (else it is closed with 1008 and the wrapper reconnects). At most 20 viewers
  per page.

### How the agent learns the API

From the `publish_page` tool description, which every process sees. In about 15
lines it says: publish a folder with `index.html` (or one self-contained file),
put the link in the reply, `claub.state` and `claub.action` (with an example for
a deck), the CDN list (copying libraries in is better), what the page cannot do
(no network beyond its files and those CDNs, no forms, no storage that lasts),
and that republishing the same path keeps the link. Nothing is added to the
instructions or `INSTRUCTIONS.md`.

### Clients

- **Web first [Alan].** The web app needs no change: its Markdown links already
  open in a new tab (`web/src/ui/markdown.ts`).
- **Android [Alan]** opens the link in the browser. The phone's browser signs in
  to Access once, like any browser.
- **Discord [Alan].** On an instance with both, the link is posted as text and
  works the same way.

### Configuration

Pages need the app connector's HTTP server and Access: `app.enabled` and
`app.access`, plus a new `app.url` (the public origin, for example
`https://claub.example.com`), which the tool needs to build links and the CSP
needs for `<own>` and `frame-ancestors`. Without `app.enabled` the `pages`
server is not mounted, as with `reach`. The Access Bypass application for
`/app/pages/v/` is a one-time Cloudflare change for each hostname.

## Left to the builder

- Module layout. Suggested: `pages.py` (registry, publish, viewers, tokens),
  `pages_server.py` (MCP), routes in the app connector beside
  `web_files.route()` and before it, `store/pages.py`, and
  `pages_static/wrapper.html` and `page_api.js`.
- Where exactly the script is injected (after `<head>` when present, else at
  the start) and how a non-UTF-8 HTML file is handled (refuse it at publish).
- The wording of the tool descriptions and errors, the exact backoff, and
  whether `page_state` also lists the agent's other open pages.
- Whether a reload after a republish should restore the slide (for example by
  the wrapper offering the old state to the new page). Without it, the reloaded
  deck starts at the top and the agent can flip it back.
- Tests: publish and confinement, the same path giving the same id, size limits,
  token expiry and 404s, the headers on every page response, the origin check
  on v2, viewer selection, the action round trip with timeout, and a voice copy
  seeing the "Pages open now" section. Add one Playwright test in `web/e2e` that
  opens a wrapper against the fake or a local bot, presses an arrow key, and
  reads `page_state`, to prove the sandbox, CSP and bridge together. In that test,
  also check that a `fetch('/app/v2/sync')` from the page is blocked.
- The Cloudflare change (a path application with a Bypass policy for
  `claub.example.com/app/pages/v/`), checked with an unauthenticated `curl`: a
  valid token is 200 and a random one 404, while `/app/pages/<id>` is still the
  Access login.
- Docs: `AGENTS.md` (project structure, the harness servers list),
  `example-claub` (`app.url`, the allow entry) and the vault's Claub note.

## Open question for Alan

1. **Instances without the app (Riley, Sam, Kim).** They have no web server
   and no Access application, so pages would not exist there. Giving them pages
   means an Access-gated hostname for each, with the app connector on and Access
   policies for their own emails. Is that wanted now, or are pages for Alan's
   instance only until those instances get the web app?

## As built (2026-11-15)

Alan's answer to the open question: pages are for his instance only for now;
elsewhere the `pages` server is not mounted and processes get no entry for it.
Where the build differs from the design above:

- **`app.url` is required with `app.enabled`** (a config error otherwise),
  because the Origin check on v2 needs it as much as pages do: without it,
  every request carrying an `Origin` would be refused.
- **The token comes on the socket, not with the wrapper page.** The wrapper
  HTML is static; its socket's `hello {token}` mints the token (the upgrade is
  Access-verified too), and only then is the iframe loaded. So the wrapper's
  `frame-src` is the whole `/app/pages/v/` prefix (a reconnect gets a new
  token), and its `connect-src` names the `wss://` origin explicitly.
- **The handshake starts in the page.** The page API posts `claub-ready` to
  `window.parent` with Claub's origin as the target; the wrapper answers with
  the port only when `event.source === iframe.contentWindow`, and the page
  takes a port only from `window.parent` with `event.origin` equal to Claub's.
  Each new document in the iframe gets a new port.
- **The wrapper coalesces what goes up** (the page holds its end of the port
  and cannot be trusted to throttle): the newest state and action list at
  most every 250 ms, activity at most once a second, results only for actions
  Claub asked for. The server's 20 frames a second is the backstop.
- **Page files carry `Access-Control-Allow-Origin: *`.** The page's origin is
  opaque, so its own fetches (`connect-src` allows them), module scripts and
  fonts are CORS requests; without it they fail. They are never credentialed,
  and the token is the only key either way.
- **Files live in `data/pages/<id>/<version>/`**: a staging folder is renamed
  to the next version, the row is updated, older versions are removed. Each
  file is copied through descriptors opened from `/` without following links
  (`O_NOFOLLOW`, `O_NONBLOCK`), so a file or folder swapped for a link after
  the checks brings nothing in. Backups skip `data/pages/`.
- The wrapper's files are `pages_static/wrapper.{html,js,css}` and are
  served at `/app/pages/wrapper.js` and `.css` behind Access.
- After the first review (2026-11-15): publishing follows `files.read` and
  `files.deny` (a denied or hidden source is refused; in a folder, denied
  paths and all dotfiles are left out and listed); the page API is injected at
  publish and files are streamed; all pages together are capped at 1 GB and
  only current versions are kept; a reconnecting wrapper rebinds its iframe's
  old token (unknown, expired or the same page's), so the page's own fetches
  work after a restart or a long sleep; the wrapper sends
  `Cross-Origin-Opener-Policy: same-origin`; the active viewer prefers a
  visible tab; and after a reload the wrapper calls the page's `restore`
  action, if declared, with the last state.
- Not built: listing the agent's other open pages in `page_state`.
