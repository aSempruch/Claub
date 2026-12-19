# The v2 fake

An in-memory Claub for protocol v2 (`../schema.json`): all of `/app/v2` and the `/_test`
control interface, for the web app, the Android app and the conformance suite. It passes the
conformance suite (`../conformance`), which is its only test.

```bash
uv run --project protocol/v2/fake python protocol/v2/fake/fake_claub.py --port 9421 --token dev-token
# --host 0.0.0.0 to reach it from a phone; the emulator reaches 127.0.0.1 as 10.0.2.2
# --min-client android/12 (repeatable): the oldest build served; default conformance/1
```

- Requests to `/app/v2` need `Authorization: Bearer <token>` (the conformance server's
  token auth; the actor is `dev`). `X-Claub-Client: <name>/<build>` below a `--min-client` gets
  `426 client_too_old`; a request without the header is served.
- It starts with a seeded tree: the root (`root: true`, never a row, no conversations), and below it `Main`, `Research`, `Shopping`,
  `Investing` (model `sonnet`) with `Roth IRA` and `Taxes` (colour `pink`). Top-level topics
  get palette colours in order (`red`, `orange`, `amber`, `green`); seeded topic ids are
  readable (`t_main`, `t_roth_ira`), but clients must not rely on any id.
- It holds one embed (2.40), `sample`, in Main: `GET /embeds` lists it, and its routes find or make a
  conversation per key and send into it (source `embed`). It asks no embedding app for context or replies.
- A turn with no script runs 0.3 s, shows one `Read` activity item, streams `reply_delta`
  frames and replies `echo: <the turn's messages>`. Eight turns run at once; more queue.
- Pushes are not sent; each one the notification rules would send is recorded
  (`GET /_test/pushes`), per registered device, with the policy of spec section 12
  (attention level, the topic's `notify`, presence within 120 s, quiet hours,
  `silent_push`). A device's presence is forgotten when the socket that sent it
  closes. A read withdraws (`cancel`) only what was pushed for the conversation,
  once it is read through all of it. One token or endpoint is one device: the
  same one under another id replaces it. A subscription's endpoint must be
  `https` at a browser vendor's push service. `active` counts for 30 s; a
  message that arrives meanwhile is held and pushed once Alan is no longer
  active on its conversation, unless it was read. Presence is per socket.
- Call audio echoes each frame back after 0.2 s once `connected`; `/ask` listens for speech
  (RMS 300 or more), ends after 1.7 s of silence or `{"type": "end"}`, transcribes it as
  `hello there` and runs a turn for it, streaming the reply as `reply_text` and a tone.
  `/dictate` listens until `{"type": "end"}` (no pause ends it), sends the transcript's words
  so far as `partial` every 10 voiced frames, then `final` with the whole transcript (or
  `ended` `no_speech` when nothing was voiced, `ended` `error` with `recognition: error`) and
  stores nothing. `?dictation=<id>` (2.11) keeps it across sockets until the next reset: a new
  socket with the id is sent the words so far and carries on, and its `end` gets the same
  `final`. `POST /_test/dictate/drop` (feature `dictate_drop`) closes every open `/dictate`
  socket at once, as a lost connection.
- Not modelled: notes (search finds messages only), the fold-up turn on close, real cron
  times (a cron schedule's next firing is an hour away), titles other than the first 60
  characters of the first message.

## /_test

No auth. The same interface the server's conformance runtime offers, except `GET /_test/log`.

| Method and path | Body (schema) | Does |
|---|---|---|
| `POST /_test/reset` | `TestResetRequest` | Back to the seeded state; `process_slots` sets how many turns run at once. Closes every socket. Change numbers (`seq`) go on counting up from before the reset, as a real server's never go back. |
| `POST /_test/route` | `TestRouteRequest` | The next routing decision of `POST /route` (and `/ask` without a topic): a topic and a conversation to continue (or null), `topic_id: null` for "nothing fits", `fail` for a failure; both go to a new conversation in the first top-level topic. Without one: the first top-level topic, a new conversation. |
| `POST /_test/script` | `TestScriptRequest` | The next turns of a conversation (or, with `conversation_id: null`, of any conversation without its own): reply text, `fail`, `silent`, `run_s`, activity items (`{tool, detail}`, or `{say}` for narration). |
| `POST /_test/agent_message` | `TestAgentMessageRequest` | Output the agent sends unasked, in a conversation or a new one in a topic (`origin` defaults to `chat`); `count` adds numbered messages; `schedule_id` records it as that schedule's firing. |
| `POST /_test/reminder` | `TestReminderRequest` | A reminder (or a one-off with `reminder: false`) and its carrying message; pushed. |
| `POST /_test/reminder/{id}/step` | `TestReminderStepRequest` | Climb (or set) its step; pushed. |
| `POST /_test/schedule` | `TestScheduleRequest` | A schedule, as an agent would make it. |
| `POST /_test/call` | `TestCallRequest` | An incoming call (a reminder's, or in a conversation or topic); rings by push. |
| `POST /_test/call/{id}/end` | | Claub's side hangs up (`hangup`, or `unanswered` before the socket). |
| `GET /_test/pushes` | | `TestPushesResponse`, oldest first. |
| `POST /_test/clock` | `TestClockRequest` | Moves the clock forward and runs the sweep (the 24-hour rule, expiries). |
| `POST /_test/restart` | | As a restart of Claub: running turns stop and their conversations go idle (announced), sockets close (1012), calls end, presence is forgotten; stored data stays. |
| `POST /_test/admin` | `TestAdminRequest` | The topics admin command as an outside writer (actor `admin`): `list`, `show`, `set <t> k=v…`, `create <parent> <title>`, `rename`, `close`, `reopen`, `log`; a topic is named by id or title. |
| `GET /_test/features` | | `TestFeaturesResponse`: everything. |
| `POST /_test/voice` | `TestVoiceRequest` | How calls and `/ask` behave: `connect_delay_s`, `fail_calls` (`POST /calls` is 503), `recognition: error`, `max_speech_s`, `transcript`. |
| `POST /_test/dictate/drop` | none | Fake only (`dictate_drop`): closes every open `/dictate` socket, answering `{"dropped": n}`. |
| `GET /_test/log` | | Fake only: every request (method, path, query, the auth and client headers) as JSON lines. |
