# Claub app protocol v2

The contract between Claub (`/app/v2`) and its clients, the web app and the Android app.
Design: `docs/superpowers/specs/2026-11-14-app-protocol-v2-design.md` (private), whose
prose this directory makes exact.

| Path | What |
|---|---|
| `schema.json` | The source: every resource, request and response body, feed item, socket frame, push payload, the error body and the `/_test` bodies, as `$defs`. |
| `examples/<Name>.<n>.json` | At least one valid document per definition. |
| `gen/generate.py` | Writes `generated/protocol.ts` and `generated/Protocol.kt` from the schema (standard library only). |
| `generated/` | The generated types, committed. |
| `fake/` | The v2 test fake: all of `/app/v2` and `/_test/*`, in memory. |
| `conformance/` | The conformance suite, run against the fake or the real server. |

Checks: `bot/tests/test_protocol_schema.py` (every example validates, every definition has
one, the generated files are current, the generator refuses what is outside the subset, and
in Node the TypeScript decoder decodes every example) and `bot/tests/test_conformance.py`.

## Changing the schema

1. Edit `schema.json`; add or change an example for what you touched.
2. `python protocol/v2/gen/generate.py` (`--check` exits 1 when a file would change).
3. Commit the schema, the examples and both generated files together.
4. Each client copies its file (`protocol.ts`, `Protocol.kt`) byte for byte and checks the
   copy against this one.

Additions raise `x-protocol.minor` and need no client change, so **a field added after 2.0
is optional** (not in `required`): an older server does not send it, and a required field
it lacks would fail the newer client's decode. A removal or a change of meaning is a new
major version on a new path.

## Sealed secrets

The value a user gives a `SecretRequest` (2.54) is encrypted on the device, so only Claub's own process
reads it: not a CDN or tunnel that ends TLS, not a proxy, not the LAN. The scheme is `claub-secret-v1`.
Every binary field is base64url without padding; keys are uncompressed P-256 points (65 bytes); `‖` joins
bytes and `\n` is one newline.

1. **Check.** `seal.signature` must be `seal.identity`'s ECDSA P-256 SHA-256 signature (r and s, 32 bytes
   each) of `claub-secret-v1\n<id>\n<label>\n<reason>\n<seal.key>`, in UTF-8, the fields as they are in the
   JSON. Neither text has a newline. No `seal`, or a signature that does not verify: send nothing.
2. **Trust.** Keep `seal.identity` per server at the first answer. When a later request names another, send
   nothing until the user accepts the new one; show both fingerprints (the first 16 hex digits of the
   SHA-256 of the 65 bytes, in fours). The server logs its own at each start.
3. **Seal.** Make a fresh P-256 key pair. Z is the ECDH secret with `seal.key` (32 bytes). OKM is
   HKDF-SHA256 of Z, no salt, info `claub-secret-v1\n<id>\n<seal.key>\n<your public key>`, 44 bytes: the
   AES-256-GCM key (32), then the nonce (12). The plaintext is the value in UTF-8 ‖ `0x80` ‖ zeros up to a
   multiple of 256, so its length does not show; the additional data is `<id>`. `sealed` is
   `{key: your public key, box: ciphertext ‖ tag}`.

The server makes a new `seal.key` for each request and keeps its private half in memory only, so recorded
traffic cannot be opened later. The limits: the first answer trusts the key it is given, and the web app's
own code comes through the same path, so whoever can change that code can read what is typed into it. An
installed app does not have that weakness.

## The subset

`generate.py` accepts only these, and refuses anything else with the place it found it:

- A definition is one of: a strict **object** (`type: object`, `properties`, `required`,
  `additionalProperties: false`); a **map** (`type: object`, `additionalProperties: <type>`,
  no `properties`); an **enum** of lower_snake strings with `x-unknown`, the value an
  unknown wire value decodes to (one of its own); a **union**, `oneOf` of `$ref`s to objects
  that each have a required `type: {"const": "<name>"}`.
- A property's type is `string`, `integer`, `number`, `boolean`, an `array` (`items`), a map
  (`type: object` with `additionalProperties`), a `$ref`, or `{}` (any JSON value). A
  nullable scalar, array or map is `type: [<type>, "null"]`; a nullable `$ref` is
  `anyOf: [{"$ref": …}, {"type": "null"}]`. `description` is allowed everywhere.
- No inline enums or objects (name them), no `allOf`, `format`, `pattern`, bounds or other
  keywords. Integers are JSON integers (`5`, not `5.0`); the suite's validator checks that.

Field rules: a field in `required` is always present (possibly null when its type allows);
a field not in `required` may be absent. Section 4 of the spec says "field lists are
complete", so every resource field is required.

## What the generated code does

Both follow the first rule for clients, *ignore what you do not know*, the same way:

- Unknown fields are dropped.
- An unknown enum value decodes to the enum's `x-unknown` value (for example an unknown
  `Step` is `quiet`, an unknown `TopicColor` is `slate`).
- An unknown `type` of a union (a feed item, a frame, a push) decodes to an Unknown
  variant that keeps the object as it came: `{type: "_unknown", wire_type, raw, seq}` in
  TypeScript, `<Union>.Unknown(raw)` in Kotlin (encoding it writes `raw` back), for every
  union, frames included. Its type and seq are read from `raw`: `wire_type` / `type` is
  `raw.type` when that is a string, else null (never an empty string); `seq` is `raw.seq`
  when that is an integer, else null. (`UnknownWithSeq` is kept as an alias of `Unknown`.)
- A union whose members all carry a required `seq` (`FeedItem`) exposes it: the Kotlin sealed
  interface declares `val seq: Long?` (each member overrides it with its `Long`, the Unknown
  member with the raw object's), so a client can move its cursor past an item type it does
  not know.

**TypeScript** (`protocol.ts`, erasable syntax only, so Node runs it with type stripping):
interfaces with the wire's snake_case names, string-literal unions for enums, and
`decode(name, value)`, which checks and cleans a parsed JSON value (throws `ProtocolError`
on a missing required field or a wrong type).

**Kotlin** (`Protocol.kt`, package `claub.protocol.v2`, kotlinx.serialization): data
classes with camelCase properties and `@SerialName`; enums with UPPER_SNAKE entries and a
`wire` name; unions are sealed interfaces whose serializer reads `type` (variants carry no
`type` property; encoding through the union adds it). Decode and encode with
`ProtocolJson`. A required nullable field has no default (it is always written, as null
when null); an optional field defaults to null and is left out when null. An optional
field that may also be null on the wire (`PatchConversationRequest.model_override`,
`Conversation.voice_model_override`, `PatchSettingsRequest.quiet_hours`) is a `JsonElement?`: Kotlin null leaves it out,
`JsonNull` sends null.

Topic settings (`TopicSettings`, `Topic.resolved`) are maps of JSON values, because unknown
keys must be carried. The known keys' value types are named in the schema (`Step` for
`ceiling`, `NotifyLevel` for `notify`, `TopicColor` for `color`); decode a value with them.
