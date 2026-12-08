# Claub on the phone: a messaging core, connectors, and an Android app

Date: 2026-11-07. Status: design approved by Alan on 2026-11-07; not built yet.

## Why

Alan talks to his Claub agents through Discord. On his phone that has two
problems:

- **Reaching an agent is slow.** Open Discord, find the server, find the
  channel, find or start a thread. There is no quick way to ask one particular
  agent something or to get on a voice call with it.
- **Agents can't get his attention.** Reminders from his main agent (chores,
  for example) arrive as ordinary Discord notifications, in the same pile as
  everything else he has learned to ignore. They are too easy to dismiss.

He wants a custom Android app that bypasses Discord on the phone. It should
make agents hard to ignore when they need him, and make reaching a specific
agent as quick as a phone assistant. He still uses Discord on his MacBook and
will keep doing so for the foreseeable future.

He also wants this built on a better footing than an app bolted onto a
Discord bot. Claub should get a **central messaging core** with **connectors**
plugged into it, and Discord should become just one of those connectors.

## Goals

1. **Agents can reach Alan in a way that escalates until he deals with it.**
   A reminder climbs four steps (quiet → bubble → nag → call). The agent picks
   the starting step and Alan sets the highest step it may reach.
2. **Long-press the side button to talk to an agent.** An agent picker with
   pinned favorites, then talking right away, then hearing the reply spoken.
3. **Voice calls with any agent from the phone, started from either end.**
   Alan can call an agent in two taps, and an agent can ring Alan's phone like
   a real incoming call.
4. **Claub has a core with connectors.** Discord becomes a connector and the
   Android app is a second one. Nothing changes for Discord users.

## Non-goals

- **Syncing between Discord and the app.** Each conversation belongs to the
  connector it started in. A conversation started in the app is not visible in
  Discord, and the reverse.
- **A Home Assistant connector.** Alan plans to retire Home Assistant's link to
  Claub. Satellite speakers that connect straight to Claub are a separate,
  later project. That would be another, audio-only connector, so the core's
  voice design has to leave room for it.
- **A web UI or Mac app.** Discord stays the Mac interface. A web app may come
  later if Discord is ever retired.
- **A floating head that is always on screen.** Alan wants the bubble to
  appear only when an agent needs him.
- **Other people using the app.** Riley's, Sam's and Kim's instances stay
  Discord-only and must behave exactly as they do now.
- iOS, the Play Store, and publishing the app anywhere.
- *(My call)* A hands-free wake word such as "Hey Claub". The side button is
  the way in.

## Anti-goals

These would make the project a failure even if everything technically works:

- **It becomes one more thing Alan tunes out.** If bubbles feel like
  notifications, the project has failed at its main purpose.
- **It nags so much that he turns it off.** Escalation must be bounded by his
  limits and quiet hours. "Done", "snooze" and "skip it" must be one tap.
- *(My addition)* Any regression in Discord behavior for any instance.

## What Alan decided

- A custom native Android app. Alan accepted native Kotlin as the default.
- The four-step escalation (below), including the phone call step.
- The bubble appears only when an agent needs him and stays until he deals
  with it.
- The side button opens an agent picker first, with pinned or favorite
  agents. He expects to use **Researcher** (`researcher`) and **Shopping
  Assistant** (`shopping-assistant`) most.
- Discord stays. There is no sync between Discord and the app.
- Claub is restructured as a core plus connectors, not with the app bolted on.
- No Home Assistant connector.
- Losing Gemini and "Hey Google" on the phone is fine. He doesn't use them.
- Remote access through the existing Cloudflare tunnel, and push through
  Firebase. These were my recommendations, and he agreed.
- His phone is a Samsung Galaxy S24 on One UI 9 (he believes).
- **Keep it simple:** a quick question to an agent that is busy waits its
  turn. No extra copies of agents run to answer it sooner.
- **The phone must be unlocked** before the side-button sheet opens or before
  a bubble or nag can be acted on.
- **The Android code lives on his MacBook**, where it is built and installed,
  not in this repo on the Mac Mini.

## How it fits together

```
   Connectors                     Core                         Unchanged
 ┌──────────────┐        ┌───────────────────────────┐     ┌───────────────┐
 │ Discord      │◄──────►│ Conversations & messages  │     │ Agents        │
 │  text, voice │        │ Turns (processes, locks,  │◄───►│ Memory/archive│
 ├──────────────┤        │   steering, sessions)     │     │ Schedules &   │
 │ Android app  │◄──────►│ Reaching the user  (new)  │     │   heartbeat   │
 │  (new)       │        │ Voice sessions            │     │ MCP tools     │
 ├──────────────┤        └───────────────────────────┘     └───────────────┘
 │ HTTP API     │  stays as is until Home Assistant's link is retired
 └──────────────┘
```

### The core

The core is a boundary inside the bot's code, not a separate service or a
REST API. It owns:

- **Conversations and messages.** A conversation has a core-assigned ID and
  belongs to one connector. Today a conversation's identity *is* its Discord
  thread ID (session keys `{agent}:{thread_id}`, archive conversation IDs). The
  core needs its own conversation IDs, and the Discord connector maps them to
  threads. **Hard constraint:** after the split, every existing Discord
  thread on every instance resumes its session and keeps its archive history.
  How IDs are migrated or mapped is left to the builder, within the repo's
  "one path, no compatibility layers" rule.
- **Turns.** The per-agent turn lock, process start/switch/restart,
  steering, `[NO_POST]`/`[REPLY]`/`[FILE:…]` handling, tool-progress events,
  narration, thread titles, idle compaction, auth-error handling. This is
  today's logic in `discord_bot.py`, with the Discord calls moved out.
- **Reaching the user** (new, below).
- **Voice sessions.** Today `voice.py` mixes session logic (STT/TTS streams to
  the voice server, holds and interruptions, speaking while generating, the
  voice copy, `message_text_self`, the handoff/debrief) with Discord audio I/O
  (`discord.AudioSource`, `voice_recv`). The session logic moves to the core.
  A connector supplies the audio in and out and the call lifecycle (start,
  answer, hang up), so a Discord voice channel, an app call and a future
  satellite speaker can all host a session.
- **Message history for connectors that don't keep their own.** Discord
  stores its own history. The app does not, so the core must be able to serve
  a conversation's messages, including attachments and what the agent
  posted. Whether this extends the existing archive or uses a separate store
  is the builder's call. *(My call)* It shouldn't assume a single device, so a
  later web app could plug into the same connector and see the same
  conversations.

### Connectors

A connector translates between the core and one outside surface. Inbound, it
delivers a user message (text and attachments) into a conversation, starts a
new conversation, sends commands (stop, clear, compact, model), and handles
call events and audio. Outbound, it posts replies and files, shows and edits
tool-progress activity, sets conversation titles, delivers reach-the-user
events at a given urgency, and plays call audio. The exact interface is the
builder's.

- **Discord connector:** everything Discord-specific: channel routing,
  threads, webhooks/avatars, chunking to 2000 chars, slash commands,
  attachments download, the voice channel.
- **App connector:** serves the Android app (protocol below). It is enabled
  per instance in `claub.yaml`, and only Alan's instance turns it on.
- **HTTP API:** left as it is. It keeps posting into Discord until Alan
  retires Home Assistant's link, and is not ported to the new model.

### Where agent-started conversations go

Schedules, heartbeat check-ins, voice debriefs without a call thread, and
agent-to-agent messages start conversations that no user started. The core
sends them to the instance's **home connector for outreach**: the app if it
is enabled and a device is registered, otherwise Discord, as today. *(My
call)* On Alan's instance, agent-to-agent conversations follow the same rule
and arrive in the app at the quiet step.

A voice call started from a Discord conversation (`join_voice_channel`) stays
in Discord. A call started from the app or by escalation lives in the app.

## Reaching Alan: the escalation steps

| Step | What Alan sees | Typical use |
|---|---|---|
| 1 · Quiet | Goes in the app's inbox. No buzz and nothing on screen. | "Done", FYI, finished research |
| 2 · Bubble | The agent's face floats over whatever app he's in. Tapping it opens a small chat with **Done**, **Snooze** and **Reply**. It stays until he deals with it. Swiping it away counts as a snooze. | Reminders start here |
| 3 · Nag | If ignored, it comes back: it buzzes again, shows on the lock screen and gets more insistent. | Reminders left alone for about an hour |
| 4 · Call | The phone rings like a real incoming call. Answering puts him on a voice call with the agent. | Only where Alan allows it |

Behavior:

- **Only reminders climb.** *(My call)* An agent sends Alan one of two kinds
  of message. A **reminder** asks him to do something: it stays open and
  climbs. Any other message arrives once at the step the agent picked and
  never climbs. The agent marks which kind it is sending. How it says so is
  the builder's call: a tool such as `reach_user(message, step, reminder,
  top_step)`, or a marker on a scheduled turn's reply like today's
  `[NO_POST]`.
- **For a reminder, the agent picks a starting step and a top step.** For
  example, chores start at bubble and stop at nag, while "your flight leaves
  in an hour" may go up to call. Alan's per-agent ceiling caps both.
- **Ordinary replies don't use the steps.** *(My call)* A reply in a
  conversation Alan started, and any agent-started post that isn't marked,
  arrives once as an ordinary notification (one buzz, like a Discord reply
  today) and never climbs.
- **A reminder stays open** until Alan taps Done, replies, or skips it ("drop
  it for today"). A snooze hides it until the snooze ends, then it returns at
  the same step. If he ignores it, it moves up a step after a delay, never
  past its top step or the ceiling. Suggested starting delays are about an hour from bubble
  to nag and another hour from nag to call. The builder tunes them, and they
  should be easy to change.
- **Alan sets the limits.** Each agent has a ceiling (for example, Bookworm
  quiet only, main up to call). There is also a quiet-hours window with its
  own ceiling (for example, nothing louder than a bubble after 11 PM). Limits
  are set in the app's settings and stored by the core in the instance's
  data, not in `claub.yaml`. *(My call)* Ceilings are per agent, not per kind
  of message, in this version. "Chores can nag but never call" is the
  reminder's own top step. This is
  separate from Claub's existing schedule `quiet_hours`, which stays as it is.
- **The agent can find out what happened** to each reminder: done, snoozed,
  skipped, replied or ignored, and when. That way it can adjust, for example
  by starting laundry reminders higher if Alan keeps ignoring them. The
  mechanism is the builder's call (a tool to list its reminders, or the
  outcome added to its next turn).
- **Acting on a reminder needs an unlocked phone.** Done, Snooze, Reply and
  skip on a bubble or nag ask for unlock first (Android's
  authentication-required notification actions). A nag's text may still show
  on the lock screen. *(My call)* Answering an agent's incoming call works on
  the lock screen, like any phone call.
- **Instances without the app** see no change. An agent's post goes to
  Discord as it does now, and there's no escalation.
- *(My call)* Declining a ringing call counts as a 30-minute snooze, and the
  agent is told the call was declined.

## Reaching an agent: the side-button sheet

The app registers as an Android **digital assistant** (assistant role,
`VoiceInteractionService`). On the S24, Alan sets it at Settings → Advanced
features → Side button → Press and hold → Digital assistant. That takes the
power-off menu off the button, which he can still reach from Quick Settings or
Side + Volume Down.

1. **Pick who.** Long-pressing the side button opens a sheet over whatever is
   on screen. On the lock screen it asks for face or fingerprint unlock
   first, then opens the sheet. Pinned agents appear large at the top. Everyone else is in a
   smaller row, with "more" if the list doesn't fit (Alan has 14 agents).
   Long-pressing a face pins or unpins it.
2. **Just talk.** Tapping a face starts listening immediately, and a live
   transcript shows as he speaks. There are buttons to switch to typing and
   to turn the exchange into a full voice call.
3. **Hear the answer.** The agent's reply is spoken while it is still being
   written, as Claub's voice calls do now, and it is shown as text. Alan can
   close the sheet at any time. The exchange is a new conversation in the app,
   so he can pick it up later. If the agent needs a while, the result comes
   back later as an ordinary notification.

*(My call)* A quick question is a normal text turn of the agent's persistent
session, with its tools, in a new app conversation. It is flagged as spoken
so the agent keeps its reply short and speakable. Mic audio goes to Claub,
which transcribes it with the voice server (`/v1/stt/stream`) and speaks the
reply with `/v1/tts/stream` and the TTS sanitizer. That keeps one speech
path and one voice for quick questions and calls.

**When the agent is busy** with another conversation (a long research turn,
say), the quick question waits its turn on the agent's turn lock, like any
other conversation does today. That was Alan's decision, to keep things
simple. The sheet says the agent is busy and the question is queued. Alan can
close it, and the answer arrives later as an ordinary notification.

## Voice calls in the app

- **Alan calls an agent:** from the side-button sheet or from a chat.
- **An agent calls Alan:** the call step of escalation, or an agent asking to
  talk. While the phone rings, the voice copy writes its opening, the same
  way the Discord voice channel prepares the opening before the bot joins.
  When Alan answers, he hears it right away.
- A call uses the same voice-copy rules as Discord voice: interruptions,
  `message_text_self`, and the handoff and debrief when it ends, posted in the
  call's app conversation.
- The incoming call uses Android's Telecom framework (self-managed
  `ConnectionService`) with a full-screen incoming-call UI and `CallStyle`
  notification, so it rings on the lock screen.
- Echo cancellation: Discord does this on the client today, so the app must
  record with the voice-communication audio source and the platform echo
  canceller, or Claub will hear itself.
- *(My call)* Call audio goes over the same WebSocket connection as
  everything else (Opus or 16 kHz PCM frames) rather than WebRTC. This works
  through the Cloudflare tunnel without a TURN server. Revisit if cellular
  jitter makes calls choppy.

## The Android app

- **Built with** native Kotlin and Jetpack Compose. It targets the S24 only,
  so a recent `minSdk` is fine. It is installed by sideloading from the
  MacBook, which has Android Studio, the SDK, `adb`, Gradle and Java.
- **Where the code lives:** its own Git repo on Alan's MacBook (Alan's
  decision). *(My call)* The repo is `/Users/you/repos/claub-android`, next to
  his other projects. Claub owns the protocol: the app connector's contract is
  documented in this repo, the way `AGENTS.md` ("HTTP API") documents the
  current API, and the app follows it. A change that touches both lands as a
  commit in each, with the server side deployed first.
- **Screens:**
  - **Inbox:** agents with their latest conversations, and unread and open
    reminders at the top.
  - **Chat:** text, photos and files in both directions (a photo of a product
    for Shopping Assistant), the agent's files (`[FILE:…]`), and the
    tool-progress activity line Discord shows today. There is a Stop button,
    and "new conversation" replaces `/clear`. *(My call)* Model switching
    and `/compact` are optional for the first version.
  - **The bubble's small chat:** an Android conversation bubble per agent
    (`BubbleMetadata` with a long-lived shortcut per agent), with Done,
    Snooze and Reply. One UI may default to its own "Smart pop-up view", so
    the app must check that Settings → Notifications → Advanced → Floating
    notifications is set to **Bubbles** and walk Alan to the setting if not.
  - **Call screen.**
  - **Settings:** server address and token, per-agent ceilings, quiet hours,
    and favorites (which are also editable from the sheet).
- **Agent faces** come from each agent's `avatar_url` where one is set, and
  otherwise a generated initial.

## Connectivity

- **Protocol** *(the builder's design)*: the app connector serves an
  authenticated HTTP and WebSocket endpoint from the Claub container. It uses
  a token of its own, not Home Assistant's `CLAUB_API_TOKEN`. A WebSocket
  carries live events (messages, tool progress, reminder state, call audio)
  while the app is in the foreground.
- **Away from home:** a hostname on the existing **Boston-HomeAssistant
  Cloudflare tunnel** (for example `claub.example.com`), pointing at the
  Mac Mini on the LAN and protected by a Cloudflare Access app with a
  non-identity service-token policy. The app sends that service token plus
  Claub's own token. Adding the hostname, DNS record and Access app changes
  live Cloudflare configuration, so the builder must confirm with Alan before
  doing it. See the vault's Cloudflare tunnels note for the zone, the tunnel
  and the existing reusable policies. Cloudflare's Browser Integrity Check
  rejects default client User-Agents, so the app must send its own.
- **Waking the phone:** Firebase Cloud Messaging, with high-priority data
  messages for bubbles, nags and calls, so they arrive with the app closed and
  the phone dozing. This needs a Firebase project under Alan's Google account
  and its server credentials in the instance's deploy environment, never in
  the repo. Setting that up is a step for Alan or one he authorizes.

## Carried into Stage 2 from the Stage 1 review

Stage 1's final review found these. None can trigger while there's only one
connector, so they're Stage 2's first work:

- `ClaubCore.attach` accepts exactly one connector, and nothing calls
  `Connector.owns()` yet. Keep a list of connectors. Route `post`,
  `has_conversation`, `run_request(conversation_id=…)` and the voice debrief
  to the connector that owns the conversation. Route new agent-started
  conversations to the outreach connector.
- `DiscordConnector._voice_call_thread` runs `int()` on the current
  conversation ID. It must check `self.owns(...)` first, or a `join_voice`
  from an app conversation raises `ValueError`.
- How a turn ends is decided in the Discord connector
  (`_run_request_turn`, `_handle_agent_message`): steer or run, dropping a
  `Cleared` turn, the auth and "Agent stalled…" texts, `[FILE:]`
  extraction, and titles. Move that decision into the core, for example as
  `run_conversation_turn(...)` returning an outcome, so connectors only
  render it.
- `voice.py` assumes the endpoint cancels echo, because Discord's client
  does. State that requirement and the frame format (48 kHz, 16-bit stereo,
  20 ms) on the `VoiceEndpoint` protocol, and remove the remaining Discord
  wording from `voice.py`'s comments.

## Order of work

1. **Stage 1: core plus the Discord connector.** No visible change. Every
   instance is deployed through `deploy-all.sh`, which the repo's standing
   workflow authorizes.
2. **Stage 2: the app connector, reaching the user, and the Android app.**
   The connector is enabled on Alan's instance only. Stage 2 can be built and
   checked in slices (chat, then bubbles and escalation, then the side-button
   sheet, then calls) as the builder sees fit.

## How we'll know it works

**Stage 1**

- The full bot test suite passes.
- After deploying to all four instances, each one:
  - answers a new message in a new thread,
  - continues an existing thread with its old session and archive history,
  - posts a scheduled message in a new thread, and
  - shows tool progress.
- A voice call on Alan's instance works, including an interruption and the
  debrief.
- The HTTP API still posts in Discord.

**Stage 2** *(on the S24 over `adb`, much of it scripted with short test
delays)*

- With the app killed and the phone idle, an agent's reminder appears as a
  bubble.
- Ignored, the reminder becomes a nag and then a ringing call, and stops at
  its top step or the ceiling.
- Done, snooze, skip and swipe-away each change the reminder's state, and the
  agent can see the outcome.
- The side button opens the sheet, and pinning a face works.
- A spoken quick question gets a spoken and written answer.
- A call works in both directions, including interrupting the agent.
- Everything also works on mobile data through the Cloudflare hostname.
- Discord on Alan's instance is unaffected.

## Left to the builder

- The interface between the core and connectors, the app protocol, and where
  message history is stored.
- How conversation IDs migrate or map, within the hard constraint above.
- How an agent sets a message's step and learns what happened to it.
- Escalation timings, nag repetition, snooze lengths, and the exact visuals.
- Library choices, audio codec, reconnect behavior, and how the app is updated
  after the first install.
- Updating `AGENTS.md`, `docs/` and the `example-claub` README for the new
  structure. Update the vault's Claub note once the public hostname and the
  Firebase dependency exist, since those are material changes to Claub's
  dependencies.
