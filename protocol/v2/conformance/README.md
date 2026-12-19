# The v2 conformance suite

One set of cases, run against the fake or the real server. A case speaks only HTTP and
WebSocket to `/app/v2` and `/_test`, through `client.py`, which validates every response
body and frame (and every body a case sends) against `../schema.json`.

```bash
cd protocol/v2/conformance
uv run pytest                                   # against the fake (default)
uv run pytest --target server                   # against claude_assistant.conformance_server (task 10)
uv run pytest --target url --base-url http://127.0.0.1:9421 --token dev-token
uv run pytest --features-report=/tmp/f.json     # which features were skipped
```

`bot/tests/test_conformance.py` runs it from the bot suite.

## Features

A case declares what it needs, `@pytest.mark.needs("send", "send.dispositions")`. A target
lists what it implements in `GET /_test/features`; a case needing anything else is skipped
and its features are reported. The fake lists everything. Group A uses `sync`,
`topics.read`, `topics.create` (the colour case), `conversations.list`, `messages.page`,
`send`, `send.dispositions`, `uploads`, `changes`, `events`, `run`, `interrupt`, `auth`,
`client_version`.

## What a target must be

- `/app/v2` with `Authorization: Bearer <token>` (token auth); `/_test/*` on the same
  port without auth.
- `conformance/1` is its oldest served `X-Claub-Client` (so `conformance/0` gets 426).
- After `POST /_test/reset` it holds the fake's seeded tree (`fake/README.md`): a root, at
  least two top-level topics, one with a child; no conversations; one embed (`GET /embeds`) in a top-level
  topic, with no context or replies endpoint. `process_slots` in the
  reset body caps how many turns run at once (default 8).
- An unscripted turn replies `echo: <text>` within a few seconds; `POST /_test/script`
  scripts the next turns.
- The server target is started as
  `uv run --project bot python -m claude_assistant.conformance_server --port <p> --token <t> --data <dir>`.

Cases are grouped by slice (plan "The conformance suite"): `test_a_*` is group A.
