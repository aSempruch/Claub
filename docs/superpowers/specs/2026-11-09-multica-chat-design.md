# Multica agents in the Claub app: text chat (design, 2026-11-09)

## Intent

Alan wants to talk to his Multica agents from the Claub app, next to his Claub agents. Multica is his self-hosted agent workspace at `https://multica.example.com` on Homelab, with the ChipClip, Speliarmus and sMedia Faculty workspaces, each with a lead agent "Mika" plus specialists. His decision: **text only for now** ("let's stick with text only for Multica for now").

Success: Multica agents appear in the app, grouped by workspace, can be favorited like Claub agents, and a chat with one feels like a chat with a Claub agent: send text, see it working, get the reply, and get notified when the reply lands while the app is closed.

## Goals

- List Multica agents: unarchived ones in every workspace Alan belongs to, grouped by workspace, with name, description and avatar.
- Start a chat with a Multica agent from the app, send follow-ups in it, and see replies.
- Notify Alan when a reply lands, through the same push path as Claub agents (FCM, else the event stream).
- Favorites and the Ask sheet's agent list include Multica agents for **text** (the sheet opens a chat; no voice).

## Non-goals

- No voice: no `/ask`, no calls, no spoken replies to Multica agents.
- No reach/outreach: Multica agents never escalate (no bubble/nag/call) and create no reminders.
- No mirroring of Multica chats started elsewhere (web UI, Home Assistant). The app shows the chats it started. The same "no sync" rule as Discord ↔ app.
- No attachments in v1 (Multica supports them; text only).
- No changes to Multica itself.

## Anti-goals

- The app must never hold Multica credentials or talk to Multica directly. It talks only to Claub, through the same two locks.
- Riley's, Sam's and Kim's instances must be unaffected: the feature is off unless configured, and only Alan's instance configures it.
- A Multica outage must not break Claub agents or the app's agent list. Multica agents disappear or show as unavailable; everything else works.

## How it works

**Claub relays.** A new `MulticaBridge` in the Claub server (Alan's instance only) talks to Multica's chat API as Alan, the same way Home Assistant's `multica` integration does:

- Requests go to `https://multica.example.com` with `Authorization: Bearer <PAT>`, the Cloudflare Access service-token headers, `X-Workspace-Slug: <slug>` per request, and redirects not followed. Cloudflare answers a bad token with a login redirect; treat that as an auth error with a clear message.
- **Discovery:** `GET /api/workspaces`, then `GET /api/agents` per workspace. Results are cached for 5 minutes and refreshed on demand when `GET /app/v1/agents` is called after expiry. On failure the last good list is kept, and the error is logged once per outage.
- **New chat:** `POST /api/chat/sessions {agent_id, title}`. The title is the first message's first 60 characters, since Multica's auto-titling isn't configured on this self-host. Then `POST /api/chat/sessions/{id}/messages {content}`, which returns `{message_id, queued}`.
- **Replies:** while a chat has an unanswered message, Claub polls `GET /api/chat/sessions/{id}/messages` every 3 s. After 2 min it falls back to every 15 s, and gives up after 2 h with a notice. It picks out replies with the same rule as HA's `find_reply`: the first assistant message after ours that doesn't answer an earlier user message. `failure_reason` becomes a notice; `message_kind == "no_response"` becomes "(no reply)". Every assistant message after ours that isn't yet stored is appended, so multi-message replies all arrive. `GET .../pending-task` drives the working indicator: running vs queued.
- **Polling scope:** only chats with an outstanding message are polled. Once answered, a chat costs nothing until Alan sends again. Outstanding work survives a restart: the outstanding message ID is stored, and polling resumes on startup.

**Storage and the app protocol.** A Multica chat is an ordinary app conversation in `HistoryStore`, so the app's inbox, chat screen, events, unread state and push work unchanged:

- **Agent names** in the app protocol are namespaced `multica:<workspace-slug>:<agent-id>`; display names are the Multica names. They don't collide with Claub agent names, which match `[A-Za-z0-9_-]+`.
- **The `Agent` object gains optional fields.** Unknown fields are ignored by old clients, so this is additive:
  - `"source": "claub" | "multica"`.
  - `"group"`: the workspace name, for Multica agents.
  - `"capabilities"`: `["chat"]` for Multica; Claub agents get `["chat", "ask", "call"]`.
  - The app hides voice and call affordances for an agent without `ask`/`call`.
- **Avatars:** Multica's `avatar_url` (its own `/api/attachments/...` URL) is proxied by Claub at `/app/v1/agents/{name}/avatar` like the bundled pictures, so the app never contacts Multica.
- **Turns:** `POST /conversations` and `POST /conversations/{id}/messages` for a Multica agent go to the bridge instead of the agent runtime.
  - Claub stores the user message, publishes `turn` events (`queued` while Multica says `queued`, then `running`, then `done` or `failed`) and stores each reply as an agent message. It pushes it like any agent message: the normal message notification, never reach steps.
  - `POST .../stop` maps to `DELETE /api/chat/sessions/{id}/queued-tasks`, which drops queued messages. v0.6.1 has no chat-task cancel (its `.../tasks/{taskId}/cancel` is issue-scoped), so a reply already running isn't stopped. In that case Claub answers `409` with "Multica can't stop a reply that's already running".
- `busy` for a Multica agent comes from `GET /api/chat/pending-tasks`, refreshed with the agent list.
- The mapping app-conversation ↔ Multica `chat_session_id` (+ workspace slug, outstanding message ID) lives in a new `multica_chats` table in `app.sqlite3`.

**Configuration (Alan's instance only).** `claub.yaml` gets `multica: {enabled: true, url: https://multica.example.com}`. Secrets live in the deploy environment, never the repo:
- `CLAUB_MULTICA_TOKEN`: a new Multica PAT for Claub that Alan creates in Multica's UI, named "Claub app".
- `CLAUB_MULTICA_ACCESS_ID` and `CLAUB_MULTICA_ACCESS_SECRET`: a new Cloudflare Access service token `claub-multica-chat`, added to the Access app "Multica" through its own policy, like HA's `hass-multica-chat`.

Startup fails clearly if `multica.enabled` is set without them. Without `multica:` the bridge doesn't exist.

**App changes.**
- The agent list shows sections: Claub agents first, then one section per Multica workspace. Favorites can mix both.
- The chat screen is unchanged, except that voice/call buttons are hidden for chat-only agents.
- The Ask sheet lists Multica agents in "everyone else" under their workspace; tapping one opens a text chat, not voice.

## Decided by Alan

- Text only for Multica; no voice and no outreach.
- Claub relays as Alan with a PAT plus a Cloudflare service token, like HA (proposed and accepted on 2026-11-08).
- Grouped by workspace and favoritable.
- Claub polls for replies and notifies Alan.

## My calls (Alan can override)

- Only app-started chats appear in the app; no import of existing Multica chats.
- The polling cadence (3 s, then 15 s after 2 min, giving up after 2 h) and a 5-min agent-list cache.
- Namespaced agent names and the additive `source`/`group`/`capabilities` fields.
- A dedicated PAT and service token for Claub, rather than reusing HA's, so either can be revoked alone.

## Left to the builder

- Module layout, the table schema, and error message wording.
- How the avatar proxy caches Multica pictures.

## What Alan has to do

Create the Multica PAT "Claub app" in Multica's settings. Run one `!` command that creates the Cloudflare service token, adds its policy to the Access app "Multica" and stores all three secrets in the Mac Mini's deploy environment. I'll write that script.
