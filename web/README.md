# Claub web app

Claub's client for a desktop browser, installed as a PWA: the topic tree, conversations, and a
Vim-style keymap. On a phone (an iPhone's Home Screen above all) it is one pane at a time, by touch; see
"On a phone" below. It speaks app protocol v2 (`../protocol/v2`) and follows the shared client
design (the private spec `2026-11-14-clients-shared-design.md`), so it has the same screens,
words, marks and colours as the Android app.

## Try it

```bash
cd web
npm install
npm run demo        # the v2 fake, seeded, and the built app: http://localhost:5199
```

`npm run demo` starts the test fake (`protocol/v2/fake`, needs `uv`) on port 9421, fills it with
a believable instance (a tree a few levels deep with colours, a reminder, replies that need you,
a running turn, older conversations, pins), builds the app if `dist/` is missing and serves it.
Add `-- --build` to rebuild first, `-- --no-seed` for the fake's own small tree, `-- --port N`.
`npm run dev` is the same with the Vite dev server and hot reload (no service worker).

Press Space and wait: the menu shows what can follow. `Space f h` lists every key.

**Machines (2.15; system mode since 2.8).** When a top-level topic is a machine's (`Topic.machine`, from the server's `claub.yaml`), a tab strip
above the panes splits Home into Agents and system mode (the system topic's title, in its own teal
accent and monospace; on a Home narrower than 420px it wraps onto a second line before it ends in an ellipsis).
The usage meter's providers are ordered by the user's last message to each, newest at the left (`used_at`, 2.56; Alan, 2027-01-01).
It sits in the strip, so it takes no room from Home's header: at its right end, after the tabs (Alan,
2026-12-15; on a phone too since 2026-12-17); on a
phone too narrow for both, the tabs scroll sideways and the meter stays whole. A provider whose windows have all reset since its last
report (one not used lately, like Gemini) is left out of the meter (Alan, 2026-12-16; `src/model/usage.ts`); the rest keep their mark, even
when only one is left. Each Home lists only its half; in system mode the tree starts at the system
topic's children, its own conversations follow, and New/Ask starts a conversation in the system
topic (never routed). Every tab, the open one too (its width stays put; Alan, 2026-12-21), shows a count of what needs you there, or a dot for unread, and the running mark after its label while an agent works there (a turn runs or waits, or a background task runs; like the Android tab bar, Alan 2026-12-21).
`Shift-H` and `Shift-L` open the left and right tab (as buffers switch in his editor; vim's `H` and `L`
screen-row moves have no key since, only the help picker), `Space m` switches; opening a topic or conversation of the other half switches with it. The open
tab is kept in `localStorage` (`claub.ui`, `mode`). Model: `Tree.systemTopic`, `modeOf`, `modeBadge`.
**Tab order** (2.45, Alan 2026-12-21): the tabs' order is Claub's (`Settings.tab_order`), so the Android app shows the
same one. Drag a tab onto another (its left half puts it before, its right half after; wide windows), or use Settings >
Tabs (← and →, also on a phone). A tab the setting leaves out (a new machine) goes after the rest. `Tree.modes`,
`orderModes`, `movedBy`; tests `tests/tree.test.ts`, `e2e/system.spec.ts` "the tabs reorder…".

## Stack, and why

| Choice | Why |
|---|---|
| **TypeScript, Vite** | The protocol's types are generated TypeScript; Vite builds plain static files. |
| **Preact** | The app is lists and a keymap, not a framework problem. Preact gives components and hooks in about 5 kB; React's ecosystem is not needed. |
| **No state library** | One store object with a version number; components redraw when it changes. A second number, `dataVersion`, moves only when the data the lists derive from changes, so the tree and each pane's rows are rebuilt for that and for the UI state they depend on (`App.memo`), never for a key press, a toast or a streamed reply delta; a delta that only lengthens a reply already shown redraws just the live reply (`Store.subscribeLive`). The store, the sync engine, the tree model and the key engine are plain classes with no DOM, so they are unit tested directly. |
| **IndexedDB, used directly** | The local copy is seven object stores; a wrapper library would be more code than the wrapper (`src/data/db.ts`). |
| **marked + DOMPurify** | Agent text is Markdown and may quote anything, so it is parsed and then sanitised before it reaches the page. Images in Markdown are dropped (a remote image would tell its host when a message is read). |
| **Inter and JetBrains Mono, bundled** (`@fontsource-variable`) | The same two typefaces as the Android app, served from the same origin so the app works offline. |
| **A hand-written service worker** | It caches the app shell and nothing else; Workbox would be a dependency for forty lines. |
| **Vitest, fake-indexeddb, Playwright** (dev only) | Unit tests in Node; browser tests against the real fake process. |

Runtime dependencies: `preact`, `marked`, `dompurify` and the two font packages.

## Layout of the code

```
src/data/     api.ts      REST: every answer goes through the generated decode()
              db.ts       the local copy in IndexedDB
              store.ts    resources as they are now, the outbox, drafts, read marks, live turns
              sync.ts     /sync, /changes, the /events socket, presence
              outbox.ts   queued sends with client ids, retry backoff and read marks
              requests.ts on-demand message paging, search and resource operations
src/keys/     engine.ts   sequences, counts, the which-key pause; no DOM
              keymap.ts   every key: one table for the engine, the menu and the help picker
              flash.ts    the `s` jump's rules (flash.nvim): matching, labels, its keys; no DOM
src/model/    tree.ts     children, colours, the strongest mark below a topic, the rows of Home and Topic
              fmt.ts      times, schedules in words, the fuzzy matcher
src/ui/       app.ts      which pane has the keys, the cursors, every action by id
              Shell, Home, TopicPane, Picker, CallBar, Dictation, Secret, Subagent, parts
              Conversation  composes ConversationHeader, PinnedLinks, MessageList, TurnActivity,
                            DraftOwn, BackgroundStrip, MessageBox
              Overlays      dispatcher for Prompt, Menu, ModelEffort, TopicSettings, TopicLog,
                            Instructions, Settings, NotSent, ImageViewer, SubagentTranscriptView
                            (plus WhichKey, ModelChoices)
src/call/     pcm.ts      the call's frames: 16 kHz s16le, 20 ms; resampling, framing, the playback queue
              worklet.ts  the AudioWorklet: microphone to frames, frames to the loudspeaker
              audio.ts    getUserMedia (echo cancellation, noise suppression) and the worklet
              mic.ts      the system default input, followed mid-call
              session.ts  one call's audio socket          manager.ts  the call state machine
src/dictate/  session.ts  one dictation's /dictate sockets     dictations.ts  the app's dictations, queued
src/push.ts   Web Push for this browser
public/sw.js  the service worker
scripts/      serve.mjs (static files + proxy), fake.mjs, control.mjs, seed.mjs, demo.mjs
tests/        unit tests          e2e/   browser tests and the screenshots
```

The protocol types are imported straight from `../protocol/v2/generated/protocol.ts` (the alias
`@protocol`), not copied: the app lives in the same repository, so there is no copy to drift.

## How it talks to Claub

- **No login in the app.** In production a login in front of it (Authentik or Cloudflare Access) authenticates the origin and Claub
  verifies its signed header; the app sends no credential and has no login screen. A `401`
  shows "signed out" with a button that reloads the page, which lets Access ask again. When the
  Access session has ended, Access answers a request with a redirect to its login (or its own 403
  page) instead of JSON; requests do not follow redirects (`redirect: "manual"`, `Api.send`), and a
  redirect or a 403 that is not JSON counts as that `401` (tests `tests/api.test.ts`). Only a page
  load lets Access sign in again, so the button reloads; on a phone it is a bar across the top
  ("Signed out. Tap to sign in again."). The manifest link has `crossorigin="use-credentials"`: a
  manifest fetched without the Access cookie got the login redirect, and iOS's Add to Home Screen
  then used a default name and icon.
- **In development** `scripts/serve.mjs` (and the Vite dev proxy) stand where Access stands: they
  add `Authorization: Bearer <token>` on the way to the fake. The fake's `/events` would also take
  `?access_token=`, but that would put the token in the page; and the fake serves no static files
  and sends no CORS headers, so a same-origin proxy is needed anyway. The page never holds a
  credential, in development or in production.
- **Start:** the local copy is read and drawn; then `GET /changes?after=<cursor>` (or `GET /sync`
  when there is no cursor, or on `410`), then the `/events` socket at the cursor. A dropped
  socket retries with backoff (doubling to 30 s, with jitter); `hello.resync` bootstraps again.
  The server sends nothing on its own while nothing happens, but acknowledges every `presence` frame
  (`presence_ack`), so a socket that delivers nothing 15 s after it opens or 10 s after a presence frame
  (sent at least once a minute) is taken for dead and replaced at once; coming back online or to the page,
  a socket quiet for 20 s is asked with a presence frame (`Sync.probe`, tests `tests/sync.test.ts`).
- **Ask** (a message with no topic) is queued like any send and posted to `POST /route`; the
  server picks the topic and the thread. Only the answer says where it went and why, so a routed
  send stays queued until it is answered, even when its stored message arrives by the feed first;
  a retry with the same `client_id` gets the stored decision (200), never a second message. The
  conversation pane then shows "sent to <path>", the router's reason and Move.
- **Timeouts.** A request that has no answer (and body) in 30 s is aborted and fails as the network
  (`REQUEST_TIMEOUT_MS`, `Api.within`): after a network switch a half-open connection never answers,
  and the catch-up and the outbox would otherwise wait on it until a reload. The send stays pending and
  is retried with the same client id. An upload gets two minutes plus the file's time at 20 KB/s
  (`uploadTimeoutMs`; a fetch reports no upload progress). Tests: `tests/api.test.ts`, `tests/sync.test.ts`.
- **The server's clock** is `now` in `/sync` and `hello`; times are drawn on it.
- **Attachments** (2026-11-29, Alan's request): the paperclip in the message box, a paste of files into
  it, or files dropped on the conversation. On a touch screen (a phone) a camera button beside the paperclip opens
  the camera itself (an `image/*` input with `capture="environment"`, Alan 2026-12-19) and the photo is attached like any
  picked file; with a mouse there is no camera button. Each file is uploaded (`POST /uploads`) as soon as it is
  picked and shows as a chip above the box (uploading, its size, or why it was not uploaded); the
  server's `limits` (bytes per file, files and bytes per message) are checked first. Send waits until
  none is uploading, needs text or one uploaded file, and names the uploads by id; the outbox keeps them
  with the text, so a retry sends the same ids. Picked files are kept in memory per box only (a reload
  drops them; the server drops an upload nothing claims after a day). Ask (`Space a`) sends text only.
  A paste attaches its files only when it carries no text or the text is just their names (a Finder
  copy); Excel, Word, Notes and Slack copy a picture beside the text, and that paste is the text (`pastesFiles`).
  In the thread a message's files are links to them, except pictures (Alan, 2026-12-13): an `image/*` attachment,
  his or the agent's, is a thumbnail (at most 320×240), and a click opens it as large as the window over the page
  (Download, Close, Esc or a click outside closes it; overlay `image`). A picture the browser cannot draw falls back to
  its link. Markdown images stay dropped (below): only Claub's own files are shown. `Attachments` in `src/ui/MessageList.tsx`.
  Rules: `src/model/attaching.ts`; tests `tests/attaching.test.ts`, `e2e/attach.spec.ts`, `e2e/phone.spec.ts` (the camera).
- **Send now** (2.37, Alan 2026-12-16): while a message he sent waits for the running turn (`Conversation.waiting`:
  steered and not taken in yet, or queued behind it), the empty box keeps Send beside Stop, as an accent ring
  (`.sendbtn.now`). A click (action `send-now`) is `POST /conversations/{id}/send-now`: the running turn is interrupted
  so the message is answered at once; unlike Stop (Ctrl-c) nothing is dropped. `src/ui/MessageBox.tsx`; test
  `e2e/more.spec.ts`.
- **Dictation** (Alan's request 2026-11-30, as the Android app's; most of all for the phone's Home Screen
  app): the message box's mic (in send's place while there is nothing to send; beside Stop while a turn
  runs; beside send otherwise) in a conversation, a new conversation's first message, and Ask's dialog ("Dictate"). It speaks
  `WS /app/v2/dictate` like the Android app (`dictate/DictationSession` there): 20 ms frames of 16 kHz
  s16le from the call's worklet up, Claub's whole transcript so far down (`partial`), `{"type":"end"}`
  at Stop and send and the whole of it back (`final`). While it listens the box is a bar: Cancel, a
  pulsing dot, "Listening" (or "Connecting · your words are kept"), a waveform of the mic (thin bars of one size; a wider bar reaches further back), and Stop and send,
  one line high with no preview of the words heard (Alan, 2026-12-16: it grew the box and moved the send button). From that tap the box is back and the words wait in the thread, dimmed,
  "Transcribing…", until Claub has them all (into a running turn: at the foot of its live steps, where the
  message will join it; Alan, 2026-12-15); then they go through the outbox as a typed message would. A message
  typed meanwhile is held and goes after them (on a new conversation's box, into the one they start; `typed-during-dictation.test.ts`)
  (Ask's dialog closes and the pane follows the routed message if it is still where it was). The
  dictation belongs to the app (`App.dictations`), so leaving the conversation does not stop it; never
  during a call. **Typed text and files** (Alan, 2026-12-10, as on Android): the mic is there when the box
  has text, and starting takes that text (and its saved draft) as the start of the message: the bar shows
  it and then the words, and the message is the text, a space (none after a new line; spaces and tabs at
  its end dropped) and the words (`joinTyped`). Cancelled, or ended with nothing heard, the text goes back
  into the box, before anything typed there since (`typedBack`; Ask's dialog gets it back too). Files go
  with the dictated words: those picked before it or while it listens (the bar keeps the box's paperclip
  and its chips; a paste or a drop of files attaches too), but not those picked after Stop and send, which
  wait for the next message (`Attaching.claim` at Stop and send). The message waits, in its place in the
  queue, until they are uploaded; one that failed is left off and its chip stays, and the chips of those
  that went leave the box. Tests: `dictate.test.ts` "on typed text", "with files",
  `typed-during-dictation.test.ts` "a dictation on typed text", "files picked for a dictation",
  `e2e/dictate.spec.ts`. **Dictations queue** (Alan, 2026-12-10): one listens at a time, but the mic is there while
  others are still transcribing (in this box or any other), and tapping it while one listens elsewhere
  stops and sends that one first. They are sent in the order they were started, each once every earlier
  one is, whatever their conversations; each waits in its thread, dimmed, meanwhile, with messages typed
  between them ("After the dictation…") in their places (`Dictations.after`). On a new conversation's box
  the later ones (and typed ones) go into the conversation the first starts (`App.startedFrom`). Tests:
  `typed-during-dictation.test.ts` "queued dictations", `dictate.test.ts` "Dictations, queued",
  `e2e/dictate.spec.ts` (another conversation's mic while one listens). **Enter** (Alan, 2026-12-19; it replaced the bare `d` key of 2026-12-10) in the conversation pane, with no field or button focused,
  starts a dictation into the open conversation (a topic with none open: a new conversation's box); in Home and the topic pane it still opens the row.
  In the message box Enter dictates too while the box is empty (no text, no files: `MessageBox` `onKeyDown`), and sends otherwise.
  While one listens, Enter anywhere (Ask's dialog too) is Stop and send, unless a field (a message typed meanwhile) or a focused button (Cancel) has the keys
  (`DictationBar` catches it before the keys engine; `e2e/dictate.spec.ts` "Enter …"). Space is the leader everywhere, never a dictation key
  (Alan tried Space in the box on 2026-12-21 and went back: one key, one meaning).
  **Esc** while one listens cancels it, as the bar's × does (Alan, 2027-01-01), unless a field, a dialog over the bar or a
  key sequence has it; in Ask the dialog stays, with what was typed (`e2e/dictate.spec.ts` "Esc …"). No modifier key
  dictates (a tap of Option did until 2027-01-01; Alan found it confusing). **Nothing said is lost to a bad connection**
  (2026-12-27, as the Android app's `DictationSession`): everything said stays in the page until Claub's
  `final`, Claub counts the frames it has taken (`received`, 2.49) and a new socket for the same dictation
  (`?dictation=<id>`) goes on from there; a socket whose count stands still for 10 s is given up for a new
  one. After Stop there is no deadline while anything gets through; after 30 minutes with nothing, or three
  failures of Claub's own, it is not sent and what was heard goes back to the box. A browser
  is not told why an upgrade failed, so every failure is retried. **On a phone:** the AudioContext is
  made in the tap itself (iOS starts audio only from one) at the device's rate (the worklet resamples),
  the screen is kept on while it listens (Screen Wake Lock, where the browser has it), and when the page
  is shown again after a locked screen or another app the context is resumed, an ended mic track
  reopened and the socket tried at once. iOS stops a web app's microphone while it is in the background;
  the words heard before are kept. Rules: `src/dictate/session.ts`, `src/dictate/dictations.ts`, UI
  `src/ui/Dictation.tsx`; tests `tests/dictate.test.ts`, `e2e/dictate.spec.ts` (Chromium's fake mic
  playing a tone), `e2e/phone.spec.ts` "dictation on the phone" (WebKit's mock mic).
- **Background tasks** (2.12, Alan's request 2026-11-28): a conversation whose agent runs background
  tasks (`background_tasks`: a backgrounded command, a background subagent, a monitor) is in Recent even
  while no turn runs, and so is one that works while a reply there waits for Alan: its row has
  the needs-you mark and no reminder card until it stops (`isWorking` in `src/model/tree.ts`); its row says how many and the oldest's time (`1 in background · 12m`), never a task's words (a long command
  pushed the topic path off a phone's row; Alan, 2026-12-19), with every task in the tooltip; above the message box each task is a line that a click expands in place to its whole command or prompt (2.34 `detail`), in a box of at most a third of the window that scrolls; with a turn running
  too it adds `+N in background`. The tree marks it running. In the conversation, a strip above the
  message box lists each task's kind (command, agent, monitor, workflow, subagent, task), words and time. Rules:
  `src/model/background.ts`; tests `tests/background.test.ts`, `e2e/background.spec.ts` (fake:
  `POST /_test/background`).
- **Pinned links** (2.13, Alan's request 2026-11-28): the links a conversation's agent pinned
  (`pinned_links`: `pin_link`, or a page it published, which pins itself) sit as chips in one row under
  the conversation's title, so a page the agent keeps republishing is one click away instead of a scroll
  back. Each opens in a new tab (tooltip: the title and where it points, `page` for a hosted page); its ×
  unpins it (`PATCH pinned_links` with the rest). Rules: `src/model/pinned.ts`; tests
  `tests/pinned.test.ts`, `e2e/pinned.spec.ts` (fake: `POST /_test/pinned_links`).
- **Links to Claub** (2.46, Alan 2026-12-23): in agent text a bare URL of this instance (also in backticks) reads as
  the title of what it opens: a hosted page (`/app/pages/<id>`, title from `GET /pages/{id}`), a conversation
  (`/#/c/<id>`) or a topic (`/#/t/<id>`). A link the agent gave its own words keeps them; an unknown one stays a URL.
  A conversation or topic opens in place, a page in a new tab. Rules: `src/model/links.ts`, drawn by `MarkdownHtml`
  (`src/ui/parts.tsx`); tests `tests/links.test.ts`, `e2e/links.spec.ts` (fake: a page is one some conversation pinned).
- **Model and context** (2.17, Alan's request 2026-12-04): a conversation's header shows, after the
  topic's path on its row (Alan 2027-01-01; on a phone on its own line under the title, so the title has the row; Alan 2026-12-19), the model its next turn runs on (its own `model_override`, else its topic's model; the last
  turn's exact `Conversation.model` when that is the same model: `headerModel`), after its provider's mark in color (`ModelMark`; Alan 2027-01-01), named as people say it
  (`Opus 5.5`, `opus` → `Opus`), so a model picked mid-conversation shows at once (Alan 2026-12-13), with its
  effort override or the default effort its own model brought, and how full its context window was
  (`context_pct`, amber from 75 %, red from 90 %); the tooltip has the model's id. Before a first turn it
  names the model it will run on. Clicking it opens **Model and effort** (also the conversation menu's entry; `ModelEffort` in
  `src/ui/ModelEffort.tsx`): the new conversation's model and effort pills, each click applied at once, the
  default's pill (the topic's model, the effort it falls back to; dashed `.pill.topic`, also on a draft's pills)
  back to the topic's (a chosen one clicked again stays: `pickOrFollow`), and a model with a default effort in Settings clearing the
  conversation's own effort in the same PATCH; "Other model…" opens the typed Model prompt (`<leader>co`). Every model
  pill (these, a draft's, Settings' pinned and per-model effort lists) starts with its provider's mark in color
  (`modelProvider`, `ModelMark` in `src/ui/icons.tsx`: Claude orange, Gemini's gradient, OpenAI's for GPT/Codex in
  the text color; the same on a chosen pill, no disc behind it; the pill's left padding 3px less), 14px so the pill keeps its height (Alan 2026-12-13); the
  usage meter uses the same marks in gray, except the open conversation's provider (below). Rules: `src/model/modelinfo.ts`; tests
  `tests/modelinfo.test.ts`, `e2e/pinned.spec.ts` (the fake's `POST /_test/context`).
- **Secret requests** (2.18): when an agent asks for a password or token, the request is a card docked
  above the message box (outside the scrolling list, so it is in view however far the list is scrolled)
  while it is pending (`pendingSecrets`: oldest first, "1 of N" when several wait): the label, the
  agent's reason, how long it waits ("expires in 9 min"), a masked field (`autocomplete="off"`, no
  spellcheck, hints for password managers to ignore it) with an eye to show it, Save (or Enter) and Skip.
  Its `secret` notice, at its place in the list, is one line: the label and "waiting · answer below"
  (a click takes the keys to the card's field). The field is uncontrolled: its value is read
  when it is sent (`POST /secrets/{id}`, `Requests.answerSecret`), encrypted in the page for Claub's process
  (2.54, `src/model/sealing.ts`; the protocol's README has the scheme), and the field is emptied at once; it never
  goes to state, the drafts, the outbox, the local copy or a log, and there is no `<form>`, so the
  browser offers no password save. Keys typed there are text, not commands (`isTyping`); Esc leaves the
  field. A docked card for a new request takes the keys when the message box is empty and nothing else
  has them (not on a phone). Answered (here or elsewhere), skipped, expired (its `expires_at` passed,
  before the server says so) or cancelled, the card leaves the dock and the line says the label and
  Entered, Skipped, Expired or Cancelled; a 409 `secret_closed` shows the state the server gave. The browser remembers the
  server key it first sealed to (`claub.secretKey` in localStorage); under another one the card shows both
  fingerprints and takes nothing until "Trust new key". Rules:
  `src/model/secret.ts`, UI `src/ui/Secret.tsx` (`SecretDock`, `SecretLine`); tests
  `tests/secret.test.ts`, `e2e/secret.spec.ts`, `e2e/phone.spec.ts` (the fake's `POST /_test/secret`,
  `GET /_test/secret/{id}`).
- **Subagents** (2.35): an agent can start a background subagent (a hidden conversation on any model). Its
  `subagent` notice is a card at its place in the thread: what it does, its model as a chip (named and marked as the
  model pills are: `modelName`, `ModelMark`), where it is (the spinning running mark while it runs; done, failed,
  stopped or interrupted as a coloured word) with how long it ran, and the first line of its last reply under it. The
  same message comes again through the feed as it moves on, so the card updates by itself. A click opens its
  transcript read-only (overlay `subagent`, `GET /conversations/{id}/subagents/{subagent}`): what it was told and
  what it said, read again every 3 s while it runs; a 404 says it has expired. While it runs it is a `subagent` task
  in the background strip, and a click there opens the same transcript. Without the `subagents` capability the card
  is still drawn but opens nothing; a notice with no card is a plain line. Rules: `src/model/subagent.ts`, UI
  `src/ui/Subagent.tsx`; tests `tests/subagent.test.ts`, `e2e/subagent.spec.ts` (the fake's `POST /_test/subagent`,
  `POST /_test/subagent/{id}`).
- **Subscription usage** (2.10, Alan's request 2026-11-28): the tab strip's right end (or, with no strip, Home's
  header beside the title) shows the `usage` frame: providers side by side, each one's five-hour window over its week
  (Alan, 2026-12-13: stacked as in the Android app), each labelled with the time left until it resets (`3h05m`, `2d4h`; Alan, 2026-11-28), then a bar and a percent (amber from 80 %, red from 95 %;
  a window whose reset has passed shows 0 %); hovering it says when each resets and how old the numbers
  are. The provider the open conversation's next turn runs on (the model its top bar names; a draft's topic's) has its
  mark in color, as on a model pill, and a rounded box around its mark and bars (`App.convProvider`; Alan, 2026-12-19; the phone hides the meter in a conversation,
  so only the wide layout shows it). On a wide window Home is always on screen, so the meter is too. Kept in memory only (the socket
  sends it again after `caught_up`). Rules: `src/model/usage.ts`; tests `tests/usage.test.ts`,
  `e2e/usage.spec.ts` (the fake's `POST /_test/usage`).
- **Topic emoji** (2.14, Alan's request 2026-11-28): a topic's own `emoji` setting (never inherited) is drawn
  before its title in tree rows, the topic pane's header and every path (`Emoji`, `emojiOf` in
  `src/ui/parts.tsx`). Set or cleared in the topic settings dialog like the model. Test: `e2e/app.spec.ts`
  "a topic's emoji…".
- **Topic order** is Alan's (2026-11-28): drag a topic row onto a sibling's (the top half puts it
  before that sibling, the bottom half after; a line shows where), or use the row menu's Move up and
  Move down (Space t k, Space t j). Only siblings reorder this way; Move changes the parent. Each is one
  `POST /topics/{id}/move`; the siblings' new positions come back through the feed. Rule:
  `Tree.dropBefore`; tests `tests/tree.test.ts`, `e2e/more.spec.ts` "topics reorder…".
- **Sends** get a `client_id` when Enter is pressed and are stored in the outbox. Each is posted
  until a 2xx (stored) or a 4xx (kept as failed, with Retry and Discard). The stored message
  replaces the pending row by its `client_id`, whichever of the answer and the feed is first.
  The status bar counts the pending ones ("N to send") apart from the refused ones ("N not sent", a
  button): that opens a dialog with every refused send, where it was written, why, Retry and Discard,
  since its own conversation may be out of reach (a new conversation in a topic closed since; a send
  once sat there as "1 to send" for hours, 2026-12-13). Test: `e2e/app.spec.ts` "a send the server refused…".
- **The thread stays glued to its end** like a chat app's: at the end (within 40 px), it follows
  new messages, the running turn's steps and its reply as they grow, also growth without a redraw
  (a `ResizeObserver` on the thread); scrolled up, it stays put until Alan scrolls back down or
  sends a message (`App.wantBottom`). The running turn shows only at the thread's end, not as a chip
  in the title (Alan, 2026-11-28). Test: `e2e/more.spec.ts` "at the end, the thread follows…".
- **Opened on a reply that waited unread, the thread starts at its first line** (Alan, 2026-12-29), also when the
  hidden page comes back; a running turn or a read conversation opens at the end, and a reply that finishes on
  screen never moves the view. `src/model/opening.ts`, `App.startReply`. Tests: `tests/opening.test.ts`,
  `e2e/phone.spec.ts` "a reply that waited unread…". The Android app does the same.
- **Up to the start of a reply** (Alan, 2026-12-07: on the phone he scrolled back hunting for his
  own message above a long reply). When the message of Alan's that the reply at the top of the view
  answers is above the view or cut off by its top edge, an up-arrow button (`to-start`) sits in the
  thread's lower right; a tap scrolls that message to the top (and holds the view there, as a scroll
  up does). `askedAbove` in `src/ui/MessageList.tsx`. Test: `e2e/phone.spec.ts` "on a long reply, the up
  button…". The Android app has the same button.
- **A turn's steps** render along a vertical timeline rail, matching the Android app (`TurnSteps` in
  `src/ui/TurnActivity.tsx`, Alan 2026-12-09): each narration as plain text with no bullet (the latest in full
  text colour, earlier ones gray), and consecutive tool calls connected on a `1.5 px` hairline rail with
  monochrome category icons, amber dots for writes/edits, a subagent branch + `sub` badge, and a spinning
  live-gradient ring + shimmer sweep on the active tool (the first of `ActivityFrame.running`, 2.48, never just the last step; calls waiting for it are dimmed; a click expands it: the tool's name on top, all of its detail (the whole command, up to 4000 characters) on the lines below at full width, Alan 2026-12-10, 2026-12-19). When queued or
  thinking before/between tools, a Shimmer Frontier (breathing four-point spark + shimmer label) sits at
  the foot of the thread; streaming text ends with a live-gradient pulsing caret. While a turn is active,
  a `1.5 px` live-gradient shimmer (`data-beam="working"|"writing"|"queued"`) drifts smoothly across the
  composer's border at constant speed (silver and slower while queued, softened while writing). The running turn shows
  its latest 12 steps ("N earlier steps" shows the rest) and keeps them while the reply is written; a
  finished turn folds into a raised surface capsule (`ActivityFold`) that unfolds to the same rail.
  Test: `e2e/more.spec.ts` "a running turn shows its activity…". A remote-workspace call (protocol 2.28,
  `ActivityItem.remote`) comes as the built-in tool it mirrors (`Bash`, `Read`, `Edit`…) and is drawn
  as one, with an accent badge (server icon + workspace name, `.step-remote`) after the name (Alan 2026-12-10).
- **Tool descriptions (2.55)** appear in collapsed rows when provided. Expand to read the original command or other detail. Calls without a description keep their usual preview.
- **Live activity (2.53)** shows whether the first response or next step is pending and Thinking on a reasoning signal, without the contents.
  `Conversation.compaction` tracks dedicated compaction turns, including one queued behind chat. Automatic
  compaction uses `turn_status` and leaves an `ActivityItem.compaction` divider. Both survive reconnects.
  ACP steers appear at `Message.accepted_at` with an acceptance label because ACP v1 gives no read time.
- **Steered messages** (a send that joined the running turn) are held at the end of the turn, dimmed and marked
  "not read yet", until the agent reads them (2.52 `Message.taken_at`; Alan, 2026-12-28), then drawn among that
  turn's live steps where it did, not under the message that started the turn. Messages queued behind the turn, sends
  still on their way and dictations still transcribing are held there too (`heldMessages`, `LiveTurn`). When the turn ends they return to the thread, and the turn's unfolded steps show them in place too
  (Alan, 2026-11-28; `model/steps.ts`, as the Android app). A steered message's files show with it there,
  as in the thread (a picture alone was an empty bubble, 2026-12-19). Tests: `tests/steps.test.ts`,
  `e2e/more.spec.ts` "a message sent into a running turn is held…" and "a picture sent into a running turn…".
- **Read marks** follow what is on screen (the conversation open, the window focused); they wait
  for a connection like sends do. **Drafts** are kept per conversation.
- **Offline:** Home, the tree and every conversation opened before are readable; sends queue.
  The shared design's table says the web reads "from memory while the tab lives"; this build
  goes further, as the step 5 brief asked.

## Serving it from Claub

`npm run build` writes `dist/`: `index.html`, `sw.js`, `manifest.webmanifest`, `icons/` and
hashed files under `assets/`. Claub serves them at `/`, next to `/app/v2`:

- `/assets/*` may be cached for ever (the names carry a hash). `index.html`, `sw.js` and the
  manifest must be `Cache-Control: no-cache`, or a new build will not be picked up.
- Unknown paths under `/` need no fallback to `index.html`: the app keeps its place in the URL
  fragment (`/#/c/<conversation>`, `/#/t/<topic>`).
- `X-Claub-Client` is `web/<package version>` (`web/0.2.0`, set at build time). A build that is not a
  bare number is served and never compared, so no web build is ever refused as too old.
- Claub serves them itself: the image builds `web/` in a Node stage of the root `Dockerfile` and
  holds `dist/` at `/app/web`; an instance turns it on with `app.web: /app/web` in its
  `claub.yaml` (`bot/src/claude_assistant/web_files.py`). The files and `/app/v2` (REST and the
  `/events` upgrade) share one origin, behind the same Access check, so the Access application
  must cover the whole hostname: the cookie set for the page also signs the socket upgrade.
  `sw.js` is served from `/` (its scope).

## On a phone

Below 980 px wide (`WIDE` in `src/ui/Shell.tsx`; the class `narrow` on `.shell`) the app shows one pane at
a time, like the Android app: Home, then a tapped conversation (or a topic's details) full screen with a
Back button. Above it nothing changes. The task that made it phone-worthy (2026-11-30, for Alan's dad on
an iPhone, instead of an iOS app) asked for about 700 px; the one-pane switch was already at 980 px, so
that stayed, and everything below is under `.shell.narrow`.

**Look at it on a phone before it ships** (Alan, 2026-12-17, after a day-old timestamp squeezed replies into half
the screen and nobody had looked): a change to what the app shows is not done until it has been seen at phone
width. Run `npm run screenshots` (`SHOTS_DIR` says where) and look at the phone and iPhone shots of the screens it
touches, in dark and light; add a screen to `e2e/*.shots.ts` when the change has none. Real phones are less kind
than the seed: older messages carry long stamps, paths are deep, titles long, and Alan's Android has large text, so
try those too. A layout bug found this way gets a test in `e2e/phone.spec.ts`. That file and the iPhone shots run
twice: on an iPhone 13 and on an iPhone 14 Pro with Display Zoom at "Larger Text" (`e2e/devices.ts`; Alan, 2026-12-22,
from his dad's phone), which iOS lays out only 320 px wide. A layout change has to fit both.

- **Back.** A pane over Home is a history entry of its own (`history.state.claubPane`, Shell), so the
  iOS edge swipe, Android's back and the browser's Back return to Home as the Back button does; Home's
  address is then `#/`. The Back button and a return by other means take the entry off again.
- **The keyboard.** iOS shrinks only the visual viewport when its keyboard opens and scrolls the page
  under it, so the frame is fixed to the visual viewport (`--app-h`, `--app-top`, set from
  `visualViewport` in Shell; `100dvh` before that). The message box stays just above the keyboard.
  Chrome on Android gets `interactive-widget=resizes-content` in the viewport tag instead. On a touch
  screen Return is a new line; the send button sends (Enter still sends with a hardware keyboard).
- **iOS.** `viewport-fit=cover`, and the frame is padded by `env(safe-area-inset-*)` (the notch, the
  home indicator, landscape's sides; `--safe-bottom` is 0 while the keyboard is up). Fields are 16 px, so
  iOS does not zoom into them. Tap targets are at least 44 px (icon buttons, send and attach, pills, the
  `+` beside a topic, menu items, search results), but what shows is the Android app's size (Alan, 2026-12-20: the 44 px
  circles and pills looked chunky): icon buttons draw a 40 px circle, Back none, pills are 40 px and the model and effort
  pills 32 px, each with an invisible tap area around it; the five effort pills share one row's width, all in view. The `apple-mobile-web-app-*` tags in `index.html` name
  it Claub on the Home Screen, with the `default` status bar (dark text on light; `black-translucent`
  would put white text over the light theme).
- **Touch.** A long press on a row (500 ms, `RowShell`) opens its menu, as a right click does, since iOS
  sends no `contextmenu`; topic rows are not draggable here (Move up and Move down are in that menu). A
  menu is a sheet along the bottom, and so are the pills-only dialogs (Model and effort, Call on); Search is full screen with a Close button; the `+` beside every
  topic is always shown. The conversation's header has its menu and call buttons.
- **Room.** The empty message box's hint shrinks with the box (`.boxroom`), so it stays on one line beside every button. 320 px is little: a doubled margin or a hint costs a line. So on a phone keyboard hints are hidden (`.keyhint`),
  a setting's value sits under its name at full width, a search result's path under its title, a topic's page shows its
  name with only New conversation and the menu beside it (the menu has Call and Settings), and a dialog's buttons keep
  their words on one line (2026-12-23). A dialog clips what sticks out, so `noSideways` does not see it there: use
  `buttonsFit` in `e2e/phone.spec.ts`.
- **No sideways page.** The page never scrolls sideways; code blocks, tables and the pinned links scroll
  inside themselves, tool lines are cut with an ellipsis.
- **Install and notifications.** On an iPhone: Safari, the Share button, Add to Home Screen, then open
  Claub from there. iOS (16.4 or later) sends Web Push only to such an app, and asks for permission only
  from a tap. Settings says so in a Safari tab instead of offering a switch that cannot work
  (`IOS_INSTALL` in `src/push.ts`); in the installed app Home offers "Turn on notifications" (and "Not
  now", kept in `localStorage` `claub.push.offer`) until they are on (`pushOffered`). `PushEnv` has `ios`
  and `standalone` so the rules run in the unit tests. The device is named "Safari on iOS".
- **Calls** work only while the app is open, as in a tab; the call bar wraps onto two lines.

## Calls

The web app calls the agent and takes its calls while the tab is open (the shared design had no
web calls; Alan asked for them). The wire is the Android app's: `POST /calls` with a
`conversation_id` or a `topic_id` (a new voice conversation there), then `WS /calls/{id}/audio`
with binary 20 ms frames of 16 kHz mono s16le (640 bytes) both ways, `{"type":"hangup"}` up,
`connected` and `ended` down. Frames go up only after `connected`; a muted call sends nothing.

- **The voice model and effort.** The conversation menu's "Voice model and effort" (`Space c v`) opens the model and
  effort pills of "Model and effort" (`VoiceModel.tsx`, the same `ModelChoices` and `EffortChoices`) for the model
  and effort its calls run on: a click applies it (`PATCH voice_model_override` / `voice_effort_override`, 2.38), a
  dashed pill (the topic's `voice.model`; medium, `VOICE_EFFORT`) follows the default again, "Other model…" types a
  name (a dash clears it). Holding the call button (a long press, with a finger or the mouse, or a right click;
  `IconButton`'s `onHold`) or `Space v c` opens the same pills as "Call on": an effort click only chooses, a model
  click is the call, on that model at that effort (`POST /calls` `voice_model`, 2.36, `voice_effort`, 2.38, both
  kept as the conversation's); its dashed model pill calls on the topic's, Call on the model shown.
- **A topic's voice model and effort** (2.39). Topic settings' "Voice" row has the same model pills, custom model
  field and effort pills as "Model" and "Effort" (`VoiceSetting` in `TopicSettings.tsx`): each click sets that key
  of the topic's own `voice` setting (inherited key by key; the dashed pills are what it inherits, and a click on one
  of those or on its own value takes its own out; Clear takes the whole setting). Its conversations' calls run on them unless they name their own; the conversation's picker shows the
  topic's effort as its dashed default (`App.topicVoiceEffort`). Test: `e2e/calls.spec.ts`.
- **Only on a server with calls.** Without the `calls` capability the Call buttons, the menus' Call and Voice model
  items and the call keys are left out (`App.can`, `App.offers`, `App.canCall`).
- **No device for calls.** `POST /calls` is sent without `device_id`: the tab carries the audio
  itself and needs no push, and this browser's Web Push registration has no `calls` capability
  (Claub would refuse it with `no_calls`). Incoming calls ring here from `call` frames on
  `/events` (and `/sync`'s call, and `GET /calls/current` after a catch-up), not from a push; a call
  pushed to the phone rings in the tab too, and the first to answer takes it.
- **The microphone** is asked for only when a call is started or answered, with the browser's echo
  cancellation, noise suppression and gain control. An AudioWorklet resamples it to 16 kHz and
  plays Claub's frames through a 60 ms jitter buffer. "use headphones" shows when the browser says
  it is not cancelling echo.
- **iPhone Home Screen app:** iOS keeps the microphone's permission only until the app is closed
  (WebKit bug 327237, open), and asks again some minutes after the last use; nothing in the page can
  change that. What the page does: `getUserMedia` is the first thing a tap calls (`Mic.open`; WebKit refuses
  without asking when an earlier request was refused and this one is outside the tap), and a refusal
  says what to do there (`deniedWords`), as the app has no site settings.
- **The microphone is always the system's default input** (`src/call/mic.ts`; following it
  is for Chromium): its `default` entry (`deviceId: {ideal: "default"}`; other browsers ignore the wish and open their
  default, and there only an ended track is reopened). When a `devicechange` moves the default to another device (the entry's group or label
  changed), or the track ends because its device went away, the default is
  opened again and its stream swapped in under the same worklet: the call, its frames and mute go
  on, and the old track stops. A change that leaves the default where it was swaps nothing. The
  bar shows "Mic: <name>" (without "Default - ") and a meter of the frames actually sent
  (`CallSession.micLevel`; flat when muted or when nothing goes up; a dot under reduced motion).
  There is no picker.
- **The bar** across the top: Incoming call (Answer, Decline, a soft ring when the browser allows
  sound, the title blinking), then Connecting…, the timer, agent speaking / listening / muted,
  Mute and Hang up; an ended call stays a moment with why. Closing or reloading the page hangs up
  (and asks first). The call button is on the Conversation and Topic headers and in their menus,
  not on the root or anything closed. Keys: `Space v v` call (or answer), `Space v m` mute,
  `Space v h` hang up (or decline), `Space v d` decline, `Space v o` the call's conversation.

## The keys

Two modes, as in the shared design: **normal** (keys are commands) and **insert** (typing in a
field). The status line says which. In a field only these act: Enter (send), Shift-Enter (a new
line), Esc or Ctrl-[ (leave), and in the message box Ctrl-k (to the messages) and Ctrl-c (stop
the turn, when nothing is selected). Cmd and Option chords are never taken from the browser.

`Space f h` is the full list; `src/keys/keymap.ts` is its source. Beyond section 8:

| Keys | Action | Why |
|---|---|---|
| `Space r d`, `Space r s` | Done / Snooze on the reminder under the cursor | section 8 has no key for the card's two actions |
| `Space u t`, `Space u n`, `Space u s` | Theme, relative numbers (in the lists, not beside messages), Settings | his editor keeps toggles under `<leader>u` |
| arrows | as `h j k l` | |
| Backspace in a sequence | back one key | which-key does this |
| in the pin list: `Alt-j` / `Alt-k`, `Ctrl-x` | move a pin down / up, remove it | section 8 says "reorder or remove" without keys; `Alt-j/k` moves a line in his editor |
| Tab in a picker | the next way of finding | the picker is also the Search screen |

Where it differs from section 8:

- **Recent instead of Needs you.** Home is Pinned, Recent, then the tree. Recent lists every live conversation
  that needs Alan (with its dot, or its reminder card), every one that works (a turn or a background task; its
  second line says what runs, as in the old Running section) and the three newest other live ones (`RECENT_N`
  in `src/model/tree.ts`, `recent()`), all newest first by last activity, so a conversation that only runs a long
  command sinks below one that just said something (Alan, 2026-12-05: Running and Recent were one list; a
  separate Running section had been his choice on 2026-11-28). Below it, "Show more (N)" adds three more of the
  other live ones at a time (`RECENT_STEP`) and "Show fewer" goes back to three (Alan, 2026-12-11); how many
  are shown is the tab's own and a reload forgets it. Those rows stay in line under Recent (not in the footer),
  on the right, out of the section labels' lane, and Topics starts close below them (Alan, 2026-12-11; `e2e/more.spec.ts`). `Space x x` jumps to the first one that needs
  him there; `]r` / `[r` still step through what runs.
- **One sidebar, no topic screen.** Home is the only list: beside it is the conversation, or a
  topic's details when they are asked for. On a topic row `l`, `za`, `zo` and `Enter` (and a click
  on the title or the arrow) unfold it in place, `h`, `zc` and `Enter` again fold it; `Enter` on a
  topic with nothing below it starts a conversation there. The `+` beside every topic's title (and
  `Space c n` on its row) starts a new conversation in it. `l` on a topic that is already unfolded
  steps to its first row; on a conversation row `l` opens it, as `Enter` does. On a wide window a conversation
  opened from the keys (`Enter`, `l`, also a pinned one) shows beside the list while the cursor stays in the list, so
  `j`/`k` keep moving and `i` starts typing; `Enter` on the conversation already open goes into it (Alan, 2026-12-19;
  `e2e/ops.spec.ts`). A click, or a narrow window, goes straight into the conversation. A topic's details
  (child topics, all its conversations with older ones and the trash paged in, its schedules, the
  settings, call and menu buttons) open from the row menu's Details or `Space t d`, take the place
  of the conversation, and close with their back arrow. Enter (or a tap) on a topic in Find topic (`Space f f`)
  starts a new conversation in it (Alan, 2026-12-19); Ctrl-Enter, or Enter on a closed topic, goes to its row.
  A pin, a topic's
  address (`#/t/…`) and a "sent to" line's path go to the topic's row in the tree, unfolded. A part of the
  conversation header's path starts a new conversation in that topic (Alan, 2026-12-16; the Android app starts
  it in the conversation's own topic from anywhere on the path).
- **Home follows the open conversation** (Alan, 2026-12-05: after `Ctrl-o` the sidebar still showed the old
  one). However a conversation is opened (a click, `Ctrl-o` / `Ctrl-i`, search, a pin, a link, a push), Home
  switches to its tab, unfolds its topic and puts the cursor on its row in the tree, scrolled into view; a cursor
  already on one of its rows (Recent, a pin) stays there (`App.followInHome`). Every row of the open
  conversation has its title in the accent and a thin accent edge, wherever the cursor is (`open` in `RowShell`).
- **A busy topic shows only what is recent** (`treeConversations` in `src/model/tree.ts`). A topic
  with more than five live conversations always lists those that need Alan, run or wait to send, the
  pinned one and the open one; unread ones and those active in the last four hours only fill it up to
  five rows, newest first (Alan, 2026-12-19: a day's worth of recent ones was too many). With five or
  fewer it lists them all. A "Show older (N)" row under
  its conversations adds five at a time: first the live ones left out, then the topic's older
  conversations (no longer live), paged in from the server as they run out. N is what is left, from
  the topic's `older` count. What was added is kept while the tab lives.
- **A compaction is a divider** (protocol 2.16, Alan 2026-11-30): a `compaction` notice is drawn as a dashed
  accent rule across the conversation with its label ("Compacted while idle · context 42% → 1%") in a pill,
  so it is plain that above it the agent has only a summary; other notices stay quiet lines
  (`src/ui/MessageList.tsx`; test `e2e/more.spec.ts`).
- **A wake is a divider** (protocol 2.19, Alan 2026-12-09): a `wake` notice, which Claub posts before a turn it
  started itself after a restart (a continuation, or background tasks the restart ended), is a quiet solid rule
  with its label ("Woke after Claub restarted · continuation set 1:04 AM") in a grey pill that wraps on a phone.
- **What the agent waits for shows by the title** (protocol 2.29, Alan 2026-12-13): while a conversation's agent has
  paused its work to carry on there by itself (`Conversation.continuation`), an accent chip sits after its title in
  Recent, the topic tree, the topic pane and the conversation's top bar: "wakes at 21:54" with a clock, or, for one
  that waits for Claub to restart (`after_restart`, 2.47), "after restart" with the restart icon. Its tooltip
  says when it was set and, for a restart, when it wakes without one (`WakeChip` in `src/ui/parts.tsx`,
  `src/model/continuation.ts`; tests `tests/continuation.test.ts`, `e2e/pinned.spec.ts`). The wake divider follows.
- **Ephemeral conversations stay out of Recent** (protocol 2.32, Alan 2026-12-15): a conversation made in a topic
  whose `ephemeral` setting is on (Topic settings, "Ephemeral conversations") is never in Recent (`recent` in
  `src/model/tree.ts`); its topic lists it. Its top bar shows an "ephemeral" chip and a Keep button
  (`PATCH ephemeral: false`), after which it is an ordinary conversation. The server deletes one a day after it
  went quiet (Claub `AGENTS.md`, "Ephemeral conversations"). Tests `tests/tree.test.ts`, `e2e/ephemeral.spec.ts`.
- **A new conversation picks its model before its first message** (protocol 2.21, Alan 2026-12-09): a draft
  shows a Model field under "Starts in" (placeholder: the topic's model), and the Model command (`<leader>co`)
  on a draft sets it; it goes as `model_override` on `POST /conversations`, so the first turn already runs on
  it (`DraftOwn` in `src/ui/DraftOwn.tsx`; test `e2e/ops.spec.ts`). The `GET /models` catalog is persisted
  in IndexedDB `meta` (`models`, `models_at`) for 6 hours (`MODELS_TTL_MS` in `src/ui/app.ts`), warmed when
  the app comes online, and re-pinned locally whenever `Settings.pinned_models` changes (`applyPinnedModels`),
  so pickers draw immediately without waiting or shifting. Settings' Pinned row is a picker like the others: the pinned
  models, the rest behind "More models (N)" in a box that scrolls (Alan, 2026-12-19); its
  "Reorder" lists them with up and down, and every picker follows that order (`PinnedModelOrder`; Alan, 2026-12-27). Settings also configures per-model default effort
  levels (`Settings.model_efforts`, protocol 2.27, `PATCH /settings` merged per model id), and drafts + Topic
  Settings reflect the resolved default effort live (`resolveDefaultEffort`). Until the draft picks its own,
  the model and effort pills it will run on show chosen (the topic's model matched to a pill by `modelChoiceFor`;
  Alan 2026-12-10); tapping one of those keeps following the topic.
- **Messages from different times are divided** (Alan, 2026-12-01): an agent-side message after the
  agent's own message from another turn, or more than a minute after it, gets a hairline and room
  above (`startsRun` in `src/model/runs.ts`, the row's `run` class), as the Android app does
  (`runBreak`), so replies that came at different times never read as one block (test `e2e/more.spec.ts`).
- **Message times**: beside a message on a wide window (right of a reply's first line, left of a bubble's foot); on a
  phone, on their own line under it (under a bubble at the right), since a day-old stamp (`Wed Dec 16, 22:57`) beside
  a reply took a third of the width (Alan, 2026-12-17; test `e2e/phone.spec.ts`).
- **A conversation has no cursor: no message is ever selected** (Alan, 2026-11-28). `j` and `k`
  scroll it: held, at a steady 900 px a second (reached over 120 ms; the key's auto-repeat is
  ignored) until the key is let go, where it stops (Alan, 2026-11-28: no jumps while held); a tap
  glides at least 64 px, and quick taps add up. `5j` glides five times 64 px. A wheel or touch
  scroll stops either; `k` at the top pages in earlier
  messages. `gg` goes to the top (paging in the earlier ones first), `G` to the end, where it follows
  new messages again. `]m` / `[m`, `n` / `N` and a search hit scroll to the message, counting from
  the top of the view; the pane then stays put until it is scrolled back to the end. `H`, `M`, `L`,
  `zz`, `zt`, `zb`, `l`, `h`, `Enter` and the fold keys do nothing there; a summarised reply's full
  report (protocol 2.6 `Message.summary`) opens with a click on the summary or its "Full report"
  pill (an accent-tinted pill, as on Android). There is no `yy` (copy) or `gx` (open the link).
- **`h`** on a folded topic goes to its parent's row; at the top of the topic details it goes to the
  parent topic (as `-` does).
- **`s`** is flash.nvim's jump, with the defaults his Neovim uses (`opts = {}`, `ignorecase` and
  `smartcase` on): the text dims and each typed character extends a literal search over what is on
  screen in every pane (row titles, paths, message text, buttons), case-insensitive unless
  the pattern has a capital. Every match lights up with a one-letter label just after it, from
  `asdfghjklqwertyuiopzxcvbnm` then the same in capitals, nearest the cursor of the focused pane
  first; a label is never the character after any match, so typing on keeps searching. Typing a
  label jumps: a row gets the cursor (and its pane the keys; a message is only scrolled to), a button or link is pressed. Enter
  jumps to the first (nearest) match, Backspace shortens the pattern, Esc cancels, and a character
  that matches nothing ends the jump. One match left does not jump by itself (`jump.autojump` is
  off). The status line shows `JUMP` and the pattern. The rules are `src/keys/flash.ts`; the
  screen side (text, ranges, the CSS highlights) is `src/ui/flash.ts`.
- **`/`** dims the rows that do not match rather than hiding them, so the tree keeps its shape.
- **`Ctrl-f` / `Ctrl-b` / `Ctrl-d` / `Ctrl-u`** in a conversation glide the messages a pane or half
  a pane; in the lists they move the cursor by rows.
- **`Space Space`** marks read when the conversation has unread messages, else unread. A reminder
  keeps a conversation's card in Recent until it is acted on; the key does not change that.
- **Ask is `Space a`** and the Home button "Ask": a message box with no topic, sent through the
  router. `Space c n` makes a new conversation in the topic under the cursor (or the open one); with
  no topic there it is Ask too.
- **Added under `Space c` and `Space t`** for what section 8 has no key for: `Space c c` start the
  conversation over (clear), `Space c o` its model override (a dash clears it), `Space c v` the model its calls run on
  (the voice model pills; shown only when the server can call); `Space t p` colour,
  `Space t v` notify level, `Space t i` the topic's `TOPIC.md`, `Space t h` the topic log. A topic's
  close and reopen are one key (`Space t x`), as section 8 has it; `Space c x`, close's key before,
  moves a conversation to the trash or restores it. A topic's list ends with "Trash (N)" when it has
  some, after "Older (N)" (both counted by the server, left out at 0).
- **Pickers follow the open tab** (Alan, 2026-12-19): with machine tabs, every picker lists the topics,
  conversations and messages of the open Home tab first (in their own order) and the other tabs' after them,
  each under its tab's name and dimmer (`byTab` in `src/ui/Picker.tsx`; test `e2e/system.spec.ts`).
- **Move pickers** (`Space c m`, `Space t m`) list the tree as a tree (indented, a guide line per
  ancestor in its colour) until something is typed; then they rank matches with their paths.
  "Top level" is offered only when the server has `top_level`.
- **The instructions editor**: Ctrl-s saves (with `If-Match`); a `412` shows the server's text
  beside yours to keep one; Esc with unsaved changes asks for a second Esc.

## Tests

```bash
npm test             # unit: store, sync, outbox, tree, key engine, call audio and state (Node, no browser)
npm run test:e2e     # Playwright against the real fake process (builds first)
npm run typecheck
SHOTS_DIR=/some/dir npm run screenshots
```

The browser tests run in Chromium at 1440×900, and `e2e/phone.spec.ts` on an iPhone 13 and a large-text
iPhone in WebKit (the `iphone` and `iphone-large-text` projects; install it once with `npx playwright install --with-deps webkit`). The screenshots
add the iPhone in WebKit (`e2e/phone.shots.ts`: Home, the tree, a topic's menu, Search, a running
conversation, its menu, Settings; "the rest": what is docked in a conversation, calls, the topic page, each dialog).

The browser tests start their own fake (port 9431) and server (port 5188; `CLAUB_E2E_PORTS=<fake>,<app>` moves both, so two checkouts can run them at once); they do not touch a
running demo. `CLAUB_NO_BUILD=1` skips the build when `dist/` is current.

## Not built yet

Attachments in Ask, deleting a topic, deleting a schedule, note hits in search,
topic pictures, a chip for a call in progress on the phone (the tab only rings for incoming calls),
picking the microphone or speaker, editing quiet hours and escalation,
editing the read-only topic settings (the voice name, browser profile, heartbeat), a picker
for the model (it is typed), and the `mode: quick` of Ask.
