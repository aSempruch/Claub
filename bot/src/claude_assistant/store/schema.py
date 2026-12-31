"""The database schema.

``SCHEMA`` creates a new database at ``BASE_VERSION`` (3, the version every
instance was at on 2026-11-15, when the migrations that led there were
folded into it). ``MIGRATIONS[n]`` takes a database from version
``BASE_VERSION + n`` to the next; the runner in ``db`` applies each in one
transaction and records the version in ``meta``. Never edit a released
migration: add the next one.

Times are Unix seconds (REAL) unless a column says otherwise; JSON columns
hold text.

The change feed (app protocol v2): ``seq`` on topics, conversations,
reminders, schedules and settings is the number of the row's latest
client-visible change, drawn from ``changes`` by the ``v3_*`` triggers in
the statement that makes the change, whoever writes (the bot, the admin
command, raw SQL). A stamp's number, like one ``Database.next_seq`` draws, is
drawn from ``changes`` and its row deleted at once (nothing reads it: the feed reads the rows' ``seq``,
``last_seq`` reads ``sqlite_sequence``, and AUTOINCREMENT never reuses a
number), so the table does not grow with stamps. ``touched`` is bumped to
restamp a row whose own columns did not change but whose wire shape did (a
conversation got a message, a topic's ancestor changed a setting). A
deletion of a topic, conversation, reminder or schedule draws a number and
leaves a ``deleted`` row (kind ``stamp.deleted``).
"""
from __future__ import annotations

BASE_VERSION = 3

TABLES = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- One tree with one root. ``agent`` is a top-level topic's label, the name its
-- processes answer to; ``folder`` its folder under ``workspace/topics/`` (NULL
-- for the root). ``closed_by`` is ``close:<topic id>`` for what that topic's
-- close closed (so its reopen undoes exactly that); ``seq`` and ``touched``
-- are the change feed's (see the triggers).
CREATE TABLE topics (
    id         TEXT PRIMARY KEY,
    parent_id  TEXT REFERENCES topics(id),
    agent      TEXT UNIQUE,
    title      TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
    locked     INTEGER NOT NULL DEFAULT 0,
    position   INTEGER NOT NULL DEFAULT 0,
    settings   TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    folder     TEXT,
    closed_by  TEXT,
    seq        INTEGER NOT NULL DEFAULT 0,
    touched    INTEGER NOT NULL DEFAULT 0,
    closed_at  REAL,
    CHECK (parent_id IS NOT NULL OR agent IS NULL)
);
CREATE UNIQUE INDEX topics_one_root ON topics((parent_id IS NULL)) WHERE parent_id IS NULL;
CREATE INDEX topics_by_parent ON topics(parent_id, position);
CREATE INDEX topics_by_seq ON topics(seq);

-- ``origin`` and ``state`` are checked in Python (``store.conversations.ORIGINS``/``STATES``), so new
-- values need no table rebuild. ``closed_by`` is apart from ``state``, which the runtime writes at every
-- turn. ``read_through`` is the ``messages.id`` read through; ``live`` what the feed last announced;
-- ``last_activity_at`` the newest message or turn.
CREATE TABLE conversations (
    id                TEXT PRIMARY KEY,
    topic_id          TEXT NOT NULL REFERENCES topics(id),
    origin            TEXT NOT NULL,
    title             TEXT,
    title_provisional INTEGER NOT NULL DEFAULT 0,
    state             TEXT NOT NULL DEFAULT 'idle',
    pinned            INTEGER NOT NULL DEFAULT 0,
    hidden            INTEGER NOT NULL DEFAULT 0,
    model_override    TEXT,
    generation        INTEGER NOT NULL DEFAULT 0,
    context_pct       REAL,
    last_turn_at      REAL,
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL,
    closed_by         TEXT,
    closed_at         REAL,
    seq               INTEGER NOT NULL DEFAULT 0,
    touched           INTEGER NOT NULL DEFAULT 0,
    read_through      INTEGER,
    live              INTEGER NOT NULL DEFAULT 0,
    last_activity_at  REAL
);
CREATE INDEX conversations_by_topic ON conversations(topic_id, updated_at);
CREATE INDEX conversations_by_updated ON conversations(updated_at);
CREATE INDEX conversations_by_seq ON conversations(seq);

-- A conversation's backend session per generation (``/clear`` starts the next one).
CREATE TABLE sessions (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    generation      INTEGER NOT NULL,
    session_id      TEXT NOT NULL,
    cwd             TEXT,
    created_at      REAL NOT NULL,
    last_used_at    REAL NOT NULL,
    PRIMARY KEY (conversation_id, generation)
);

-- What a connector calls a topic (a Discord channel) or a conversation (a
-- Discord thread; the app names a conversation by its core id). At most one per connector and conversation.
CREATE TABLE connector_links (
    connector       TEXT NOT NULL,
    external_id     TEXT NOT NULL,
    topic_id        TEXT REFERENCES topics(id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,
    created_at      REAL NOT NULL,
    PRIMARY KEY (connector, external_id),
    CHECK ((topic_id IS NULL) <> (conversation_id IS NULL))
);
CREATE UNIQUE INDEX connector_links_one_per_conversation
    ON connector_links(conversation_id, connector) WHERE conversation_id IS NOT NULL;
CREATE INDEX connector_links_by_topic ON connector_links(topic_id) WHERE topic_id IS NOT NULL;

-- Issues every sequence number clients see.
CREATE TABLE changes (
    seq  INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ref  TEXT,
    at   REAL NOT NULL
);

-- A log of turns (the in-memory locks stay the source of truth).
CREATE TABLE turns (
    id              INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    generation      INTEGER NOT NULL,
    kind            TEXT NOT NULL,
    -- ``interrupted``: left open by a crash, ended at the next start.
    state           TEXT NOT NULL CHECK (state IN ('queued', 'running', 'replied', 'failed', 'dropped', 'interrupted')),
    queued_at       REAL NOT NULL,
    started_at      REAL,
    ended_at        REAL,
    error           TEXT,
    firing_id       INTEGER REFERENCES firings(id) ON DELETE SET NULL
);
CREATE INDEX turns_by_conversation ON turns(conversation_id, queued_at);

-- ``shown`` is what clients display, ``said`` what search indexes; either may be NULL, not both.
-- ``client_id`` names a client's send, with the ``disposition`` it got; ``notice`` is a notice's kind
-- (``failure``, ``note``, ``activity``, ``call``, ``compaction``); ``source`` where a user message was written;
-- ``activity`` a finished turn's items (JSON).
CREATE TABLE messages (
    id              INTEGER PRIMARY KEY,
    seq             INTEGER NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_id         INTEGER REFERENCES turns(id) ON DELETE SET NULL,
    role            TEXT NOT NULL CHECK (role IN ('user', 'agent', 'notice')),
    kind            TEXT NOT NULL,
    shown           TEXT,
    said            TEXT,
    reminder_id     TEXT,
    at              REAL NOT NULL,
    client_id       TEXT,
    steered         INTEGER NOT NULL DEFAULT 0,
    source          TEXT,
    activity        TEXT,
    disposition     TEXT,
    notice          TEXT,
    CHECK (shown IS NOT NULL OR said IS NOT NULL)
);
CREATE INDEX messages_by_conversation ON messages(conversation_id, seq);
CREATE INDEX messages_by_time ON messages(at);
CREATE UNIQUE INDEX messages_client_id ON messages(client_id) WHERE client_id IS NOT NULL;
CREATE INDEX messages_by_conversation_id ON messages(conversation_id, id);

CREATE VIRTUAL TABLE messages_fts USING fts5(
    said, content='messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER messages_ai AFTER INSERT ON messages WHEN new.said IS NOT NULL BEGIN
    INSERT INTO messages_fts(rowid, said) VALUES (new.id, new.said);
END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages WHEN old.said IS NOT NULL BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, said) VALUES ('delete', old.id, old.said);
END;
CREATE TRIGGER messages_au AFTER UPDATE OF said ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, said)
        SELECT 'delete', old.id, old.said WHERE old.said IS NOT NULL;
    INSERT INTO messages_fts(rowid, said) SELECT new.id, new.said WHERE new.said IS NOT NULL;
END;

-- App uploads and reply files; ``message_id`` is NULL until a message claims the upload.
CREATE TABLE attachments (
    id         TEXT PRIMARY KEY,
    message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    name       TEXT NOT NULL,
    mime       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    path       TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX attachments_by_message ON attachments(message_id);

-- The index of each topic's memory notes; ``path`` is relative to the topic's folder.
CREATE TABLE notes (
    id       INTEGER PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    path     TEXT NOT NULL,
    heading  TEXT NOT NULL,
    text     TEXT NOT NULL
);
CREATE INDEX notes_by_path ON notes(topic_id, path);

CREATE VIRTUAL TABLE notes_fts USING fts5(
    heading, text, content='notes', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER notes_ai AFTER INSERT ON notes BEGIN
    INSERT INTO notes_fts(rowid, heading, text) VALUES (new.id, new.heading, new.text);
END;
CREATE TRIGGER notes_ad AFTER DELETE ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, heading, text) VALUES ('delete', old.id, old.heading, old.text);
END;
CREATE TRIGGER notes_au AFTER UPDATE OF heading, text ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, heading, text) VALUES ('delete', old.id, old.heading, old.text);
    INSERT INTO notes_fts(rowid, heading, text) VALUES (new.id, new.heading, new.text);
END;

CREATE TABLE note_files (
    topic_id TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    path     TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size     INTEGER NOT NULL,
    PRIMARY KEY (topic_id, path)
);

-- ``id`` stays the 6-hex id agents see. A one-shot has an absolute ``fire_at``;
-- ``cron`` keeps the expression it was given. ``next_fire_at`` includes the jitter.
CREATE TABLE schedules (
    id              TEXT PRIMARY KEY,
    topic_id        TEXT NOT NULL REFERENCES topics(id),
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('once', 'cron')),
    cron            TEXT,
    fire_at         REAL,
    next_fire_at    REAL,
    skip_chance     REAL NOT NULL DEFAULT 0,
    prompt          TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'paused', 'done', 'missed')),
    created_by      TEXT,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    paused_by       TEXT,
    seq             INTEGER NOT NULL DEFAULT 0,
    touched         INTEGER NOT NULL DEFAULT 0,
    CHECK ((kind = 'cron' AND cron IS NOT NULL) OR (kind = 'once' AND fire_at IS NOT NULL))
);
CREATE INDEX schedules_due ON schedules(state, next_fire_at);
CREATE INDEX schedules_by_topic ON schedules(topic_id);
CREATE INDEX schedules_by_seq ON schedules(seq);

-- Written when a firing starts, updated when it ends. ``schedule_id`` has no
-- foreign key: heartbeat wakes use 'heartbeat' and chain wakes 'chain'.
CREATE TABLE firings (
    id              INTEGER PRIMARY KEY,
    lane            TEXT NOT NULL CHECK (lane IN ('schedule', 'heartbeat', 'chain')),
    schedule_id     TEXT,
    topic_id        TEXT NOT NULL REFERENCES topics(id),
    cron            TEXT,
    prompt          TEXT,
    one_shot        INTEGER,
    reason          TEXT,
    planned_at      REAL,
    started_at      REAL NOT NULL,
    ended_at        REAL,
    outcome         TEXT,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL
);
CREATE INDEX firings_by_topic ON firings(topic_id, lane, started_at);
CREATE INDEX firings_by_time ON firings(started_at);

CREATE TABLE reminders (
    id                  TEXT PRIMARY KEY,
    topic_id            TEXT NOT NULL REFERENCES topics(id),
    conversation_id     TEXT NOT NULL REFERENCES conversations(id),
    text                TEXT NOT NULL,
    reminder            INTEGER NOT NULL,
    step                TEXT NOT NULL,
    top_step            TEXT NOT NULL,
    state               TEXT NOT NULL,
    snoozed_until       REAL,
    next_escalation_at  REAL,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    outcomes            TEXT NOT NULL,
    call_attempts       INTEGER NOT NULL,
    last_delivered_step TEXT,
    paused_by           TEXT,
    seq                 INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX reminders_by_state ON reminders(state);
CREATE INDEX reminders_by_updated ON reminders(updated_at);
CREATE INDEX reminders_by_seq ON reminders(seq);

CREATE TABLE devices (
    device_id  TEXT PRIMARY KEY,
    fcm_token  TEXT NOT NULL,
    name       TEXT NOT NULL,
    updated_at REAL NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'fcm',
    subscription TEXT,
    capabilities TEXT,
    protocol     INTEGER NOT NULL DEFAULT 1,
    client       TEXT,
    actor        TEXT,
    last_seen_at REAL,
    push_errors  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    seq   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX settings_by_seq ON settings(seq);

-- Every change to a topic: who, when, the value before and after (JSON). ``action`` is checked in
-- Python (``store.topics.ACTIONS``).
CREATE TABLE topic_log (
    id       INTEGER PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    at       REAL NOT NULL,
    actor    TEXT NOT NULL,
    action   TEXT NOT NULL,
    key      TEXT,
    before   TEXT,
    after    TEXT
);
CREATE INDEX topic_log_by_topic ON topic_log(topic_id, at);

-- What was deleted, for a client following the feed; and the first response to an Idempotency-Key, for a day.
CREATE TABLE deleted (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, id TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX deleted_by_at ON deleted(at);
CREATE TABLE idempotency (key TEXT PRIMARY KEY, path TEXT NOT NULL, status INTEGER NOT NULL,
                          body TEXT NOT NULL, at REAL NOT NULL);
"""

_NOW = "((julianday('now') - 2440587.5) * 86400.0)"

# The columns of each stamped table that clients see (directly or through
# what is computed from them); a write that changes one of these, or
# ``touched``, gives the row a new ``seq``. Anything else (a session's
# generation, a reminder's call attempts) does not. These are version 3's, which the base schema's triggers
# watch; a later version that adds one makes its table's update trigger again (``WIRE_COLUMNS``).
_V3_WIRE_COLUMNS: dict[str, tuple[str, ...]] = {
    "topics": ("parent_id", "title", "state", "locked", "position", "settings", "updated_at", "closed_at",
               "touched"),
    "conversations": ("topic_id", "origin", "title", "title_provisional", "state", "hidden", "model_override",
                      "context_pct", "closed_by", "read_through", "live", "last_activity_at", "touched"),
    "reminders": ("topic_id", "conversation_id", "text", "reminder", "step", "top_step", "state",
                  "snoozed_until", "next_escalation_at", "updated_at", "outcomes", "paused_by"),
    "schedules": ("topic_id", "conversation_id", "kind", "cron", "fire_at", "next_fire_at", "skip_chance",
                  "prompt", "state", "paused_by", "touched"),
    "settings": ("value",),
}
# 8 added ``conversations.voice_model_override``, 11 ``conversations.background``, 12 ``pinned_links``.
_V8_CONVERSATION_COLUMNS = (*_V3_WIRE_COLUMNS["conversations"], "voice_model_override")
_V11_CONVERSATION_COLUMNS = (*_V8_CONVERSATION_COLUMNS, "background")
# 14 added ``topics.machine``, 15 ``conversations.model``. Those migrations name their columns as literals, as
# released: one that adds a column must not change what an earlier one did.
_V14_TOPIC_COLUMNS = ("parent_id", "title", "state", "locked", "position", "settings", "updated_at", "closed_at",
                      "touched", "machine")
_V15_CONVERSATION_COLUMNS = ("topic_id", "origin", "title", "title_provisional", "state", "hidden", "model_override",
                             "context_pct", "closed_by", "read_through", "live", "last_activity_at", "touched",
                             "voice_model_override", "background", "pinned_links", "model")
_V19_CONVERSATION_COLUMNS = (*_V15_CONVERSATION_COLUMNS, "effort_override")
_V21_CONVERSATION_COLUMNS = (*_V19_CONVERSATION_COLUMNS, "ephemeral")
_V23_CONVERSATION_COLUMNS = (*_V21_CONVERSATION_COLUMNS, "waiting")
_V24_CONVERSATION_COLUMNS = (*_V23_CONVERSATION_COLUMNS, "voice_effort_override")
_V27_CONVERSATION_COLUMNS = (*_V24_CONVERSATION_COLUMNS, "kept")
WIRE_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V3_WIRE_COLUMNS, "conversations": _V27_CONVERSATION_COLUMNS, "topics": _V14_TOPIC_COLUMNS}
# Feed kind and key column of each stamped table.
_STAMPED = {"topics": ("topic", "id"), "conversations": ("conversation", "id"), "reminders": ("reminder", "id"),
            "schedules": ("schedule", "id"), "settings": ("settings", "key")}
# What a deletion is called in the feed.
_DELETED = {"topics": "topic", "conversations": "conversation", "reminders": "reminder", "schedules": "schedule"}
# A topic change its conversations show (their topic path, whether they are live).
_PATH_COLUMNS = ("parent_id", "title", "state", "settings", "touched")


def _changed(columns: tuple[str, ...]) -> str:
    return " OR ".join(f"old.{c} IS NOT new.{c}" for c in columns)


def _touch_conversation(id_expr: str, at_expr: str | None = None) -> str:
    activity = (f", last_activity_at = max(coalesce(last_activity_at, 0), {at_expr})" if at_expr else "")
    return f"UPDATE conversations SET touched = touched + 1{activity} WHERE id = {id_expr};"


def _stamp(table: str) -> str:
    kind, key = _STAMPED[table]
    return (f"INSERT INTO changes(kind, ref, at) VALUES ('stamp.{kind}', new.{key}, {_NOW});"
            f" UPDATE {table} SET seq = last_insert_rowid() WHERE {key} = new.{key};"
            " DELETE FROM changes WHERE seq = last_insert_rowid();")


def _update_trigger(table: str, columns: tuple[str, ...], extra: str = "") -> str:
    return (f"CREATE TRIGGER v3_{table}_update AFTER UPDATE OF {', '.join(columns)} ON {table}"
            f" WHEN {_changed(columns)} BEGIN {_stamp(table)}{extra} END;")


def _feed_triggers() -> list[str]:
    out: list[str] = []
    for table in _STAMPED:
        stamp = _stamp(table)
        extra_insert = extra_update = ""
        if table == "reminders":
            extra_insert = extra_update = " " + _touch_conversation("new.conversation_id")
        if table == "schedules":
            touch = (" UPDATE conversations SET touched = touched + 1 WHERE id = new.conversation_id;"
                     " UPDATE conversations SET touched = touched + 1 WHERE id = old.conversation_id"
                     " AND old.conversation_id IS NOT new.conversation_id;")
            extra_insert = " UPDATE conversations SET touched = touched + 1 WHERE id = new.conversation_id;"
            extra_update = touch
        if table == "reminders":
            extra_update += (" UPDATE conversations SET touched = touched + 1 WHERE id = old.conversation_id"
                             " AND old.conversation_id IS NOT new.conversation_id;")
        out.append(f"CREATE TRIGGER v3_{table}_insert AFTER INSERT ON {table} BEGIN {stamp}{extra_insert} END;")
        out.append(_update_trigger(table, _V3_WIRE_COLUMNS[table], extra_update))
    for table, kind in _DELETED.items():
        extra = ""
        if table in ("reminders", "schedules"):
            extra = " UPDATE conversations SET touched = touched + 1 WHERE id = old.conversation_id;"
        out.append(
            f"CREATE TRIGGER v3_{table}_delete AFTER DELETE ON {table} BEGIN"
            f" INSERT INTO changes(kind, ref, at) VALUES ('stamp.deleted', old.id, {_NOW});"
            f" INSERT INTO deleted(seq, kind, id, at) VALUES (last_insert_rowid(), '{kind}', old.id, {_NOW});{extra} END;")
    # A topic's conversations carry its path and go out of the lists when it closes.
    out.append(
        f"CREATE TRIGGER v3_topics_paths AFTER UPDATE OF {', '.join(_PATH_COLUMNS)} ON topics"
        f" WHEN {_changed(_PATH_COLUMNS)} BEGIN UPDATE conversations SET touched = touched + 1"
        " WHERE topic_id = new.id; END;")
    # A message stamps its conversation after itself: its own seq is drawn before the write (Messages).
    out.append("CREATE TRIGGER v3_messages_insert AFTER INSERT ON messages BEGIN "
               + _touch_conversation("new.conversation_id", "new.at") + " END;")
    out.append("CREATE TRIGGER v3_messages_update AFTER UPDATE OF seq, shown ON messages"
               " WHEN old.seq IS NOT new.seq OR old.shown IS NOT new.shown BEGIN "
               + _touch_conversation("new.conversation_id", "new.at") + " END;")
    # A turn queued, starting or ending changes its conversation's run state and turn.
    out.append("CREATE TRIGGER v3_turns_insert AFTER INSERT ON turns BEGIN "
               + _touch_conversation("new.conversation_id", "new.queued_at") + " END;")
    out.append("CREATE TRIGGER v3_turns_update AFTER UPDATE OF state ON turns WHEN old.state IS NOT new.state BEGIN "
               + _touch_conversation("new.conversation_id", "coalesce(new.ended_at, new.started_at, new.queued_at)")
               + " END;")
    # A conversation gains or loses a connector link: v2 shows only those with an app link, and lists them all.
    out.append("CREATE TRIGGER v3_links_insert AFTER INSERT ON connector_links WHEN new.conversation_id IS NOT NULL"
               " BEGIN " + _touch_conversation("new.conversation_id") + " END;")
    out.append("CREATE TRIGGER v3_links_delete AFTER DELETE ON connector_links WHEN old.conversation_id IS NOT NULL"
               " BEGIN " + _touch_conversation("old.conversation_id") + " END;")
    # A schedule's firing is its ``last_firing``.
    for event in ("INSERT", "UPDATE"):
        out.append(
            f"CREATE TRIGGER v3_firings_{event.lower()} AFTER {event} ON firings"
            " WHEN new.lane = 'schedule' AND new.schedule_id IS NOT NULL BEGIN"
            " UPDATE schedules SET touched = touched + 1 WHERE id = new.schedule_id; END;")
    return out


SCHEMA = TABLES + "\n".join(_feed_triggers())

# 4 (2026-11-15): protocol v1 is gone. Its devices and their ``protocol`` column go; the app's links name their
# conversations by core id (not ``app-…``); an activity notice shows its items' summary (rows from before
# 2026-11-15 held v1's Discord-markup text: the summary when they have items, else the text without the
# ``-# `` subtext prefixes); the stored ``tool_progress`` setting (removed earlier) and v1's ``favorites`` and
# ``ceilings`` in the reach settings row are dropped, with v1's one-time ``ceilings_moved`` mark.
_V4 = """
DELETE FROM devices WHERE protocol = 1;
ALTER TABLE devices DROP COLUMN protocol;
UPDATE connector_links SET external_id = conversation_id
    WHERE connector = 'app' AND conversation_id IS NOT NULL AND external_id != conversation_id;
UPDATE messages SET shown = json_extract(activity, '$.summary')
    WHERE notice = 'activity' AND json_valid(activity) AND json_type(activity, '$.summary') = 'text'
    AND shown IS NOT json_extract(activity, '$.summary');
UPDATE messages SET shown = substr(replace(char(10) || shown, char(10) || '-# ', char(10)), 2)
    WHERE notice = 'activity' AND shown IS NOT NULL
    AND (activity IS NULL OR NOT json_valid(activity) OR json_type(activity, '$.summary') IS NOT 'text')
    AND (shown LIKE '-# %' OR instr(shown, char(10) || '-# ') > 0);
UPDATE topics SET settings = json_remove(settings, '$.tool_progress')
    WHERE json_valid(settings) AND json_type(settings, '$.tool_progress') IS NOT NULL;
UPDATE settings SET value = json_remove(value, '$.favorites', '$.ceilings')
    WHERE key = 'reach' AND json_valid(value)
    AND (json_type(value, '$.favorites') IS NOT NULL OR json_type(value, '$.ceilings') IS NOT NULL);
DELETE FROM meta WHERE key = 'ceilings_moved';
"""

# 5 (2026-11-15): hosted pages (``store/pages.py``): an agent's published HTML page, its files in
# ``data/pages/<id>/``. Not in the change feed: no client lists pages.
_V5 = """
CREATE TABLE pages (
    id           TEXT PRIMARY KEY,
    agent        TEXT NOT NULL REFERENCES topics(id),
    source       TEXT NOT NULL,
    title        TEXT NOT NULL,
    conversation TEXT,
    version      INTEGER NOT NULL,
    bytes        INTEGER NOT NULL,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    UNIQUE (agent, source)
);
"""

# 6 (2026-11-17): a grant is the tools of a connection the topic may use (``["*"]`` all of them), no longer
# extra allow rules on top of the whole connection, so a stored ``[]`` (the whole connection) becomes ``["*"]``.
_V6 = """
UPDATE topics SET settings = json_set(settings, '$.grants', (
    SELECT json_group_object(g.key, CASE WHEN g.type = 'array' AND json_array_length(g.value) = 0
                                         THEN json('["*"]') ELSE json(g.value) END)
    FROM json_each(topics.settings, '$.grants') g))
    WHERE json_valid(settings) AND json_type(settings, '$.grants') = 'object'
    AND EXISTS (SELECT 1 FROM json_each(topics.settings, '$.grants') g
                WHERE g.type = 'array' AND json_array_length(g.value) = 0);
"""

# 7 (2026-11-18): a conversation may start in its own directory (``runtime.default_dir`` and the topic's
# ``start_dir`` otherwise); its session records where it ran (``sessions.cwd``).
_V7 = "ALTER TABLE conversations ADD COLUMN start_dir TEXT;"

# 8 (2026-11-18): a conversation's own voice model (the app's conversation settings), ahead of
# its topic's ``voice.model``. Clients see it, so the conversations' update trigger watches it too.
_V8 = ("ALTER TABLE conversations ADD COLUMN voice_model_override TEXT;\n"
       "DROP TRIGGER v3_conversations_update;\n"
       + _update_trigger("conversations", _V8_CONVERSATION_COLUMNS))

# 9 (2026-11-26): continuations (``store/continuations.py``): one more turn an agent asked for in its own
# conversation, at Claub's next start or by its deadline. One pending per conversation. Not in the change feed.
_V9 = """
CREATE TABLE continuations (
    id              INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    message         TEXT NOT NULL,
    created_at      REAL NOT NULL,
    due_at          REAL NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done', 'cancelled')),
    fired_at        REAL,
    fired_by        TEXT CHECK (fired_by IN ('restart', 'deadline'))
);
CREATE UNIQUE INDEX continuations_one_pending ON continuations(conversation_id) WHERE state = 'pending';
CREATE INDEX continuations_due ON continuations(state, due_at);
"""

# 10 (2026-11-27): an agent message's summary (``reply_summary``): the glance the app shows ahead of its text.
_V10 = "ALTER TABLE messages ADD COLUMN summary TEXT;"

# 11 (2026-11-28): the conversation's live background tasks (``Conversations.set_background``), a JSON list the
# runtime writes as its process reports them; NULL when none. Clients see them, so the update trigger watches it.
_V11 = ("ALTER TABLE conversations ADD COLUMN background TEXT;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V11_CONVERSATION_COLUMNS))

# 12 (2026-11-28): the links pinned at the top of the conversation (``Conversations.pin_link``): a JSON list of
# ``{url, title, at}``, NULL when none. An agent pins them (a published page pins itself); the user unpins them.
_V12 = ("ALTER TABLE conversations ADD COLUMN pinned_links TEXT;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", (*_V11_CONVERSATION_COLUMNS, "pinned_links")))

# 13 (2026-11-28): a one-shot that resumes its conversation (``Schedule.resumes``): Claub sets one for a turn the
# usage limit stopped (``usage_limit``), and its firing runs in ``conversation_id`` instead of a new conversation.
_V13 = "ALTER TABLE schedules ADD COLUMN resumes INTEGER NOT NULL DEFAULT 0;"

# 14 (2026-11-29): machines (``claub.yaml`` ``machines``; docs/superpowers/specs/2026-11-28-machines-design.md).
# A top-level topic's ``machine`` names the machine its tree runs on, which replaces system mode: the top-level
# topic that set ``system: true`` becomes the machine named by its label, and every ``system`` and ``remote``
# setting goes (logged as ``migration``). Every topic is restamped, as its wire shape changed.
_V14 = f"""
ALTER TABLE topics ADD COLUMN machine TEXT;
CREATE UNIQUE INDEX topics_one_per_machine ON topics(machine) WHERE machine IS NOT NULL;
INSERT INTO topic_log(topic_id, at, actor, action, key, before, after)
    SELECT id, {_NOW}, 'migration', 'set', 'machine', NULL, json_quote(agent) FROM topics
    WHERE json_extract(settings, '$.system') = 1 AND agent IS NOT NULL;
INSERT INTO topic_log(topic_id, at, actor, action, key, before, after)
    SELECT id, {_NOW}, 'migration', 'set', 'system',
           CASE json_type(settings, '$.system') WHEN 'true' THEN 'true' WHEN 'false' THEN 'false'
           ELSE json_quote(json_extract(settings, '$.system')) END, NULL FROM topics
    WHERE json_type(settings, '$.system') IS NOT NULL;
INSERT INTO topic_log(topic_id, at, actor, action, key, before, after)
    SELECT id, {_NOW}, 'migration', 'set', 'remote', json_quote(json_extract(settings, '$.remote')), NULL FROM topics
    WHERE json_type(settings, '$.remote') IS NOT NULL;
UPDATE topics SET machine = agent WHERE json_extract(settings, '$.system') = 1 AND agent IS NOT NULL;
UPDATE topics SET settings = json_remove(settings, '$.system', '$.remote');
UPDATE topics SET touched = touched + 1;
DROP TRIGGER v3_topics_update;
""" + _update_trigger("topics", _V14_TOPIC_COLUMNS)

# 15 (2026-12-04): the model a conversation's last turn ran on (``Conversations.touch``), which the apps show
# beside its context reading. Clients see it, so the update trigger watches it.
_V15 = ("ALTER TABLE conversations ADD COLUMN model TEXT;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V15_CONVERSATION_COLUMNS))

# 16 (2026-12-06): indexes for lookups that scanned their table: a firing's turns (``ON DELETE SET NULL`` as
# ``Firings.prune`` deletes, every scheduler tick), a schedule's firings (``Firings.running``, ``last_for``), the
# message carrying a reminder (``Messages.carrying``, at every reminder push), each conversation's firings,
# schedules, reminders and continuations (the foreign key checks of ``Conversations.delete_empty``), the
# conversations by activity (``Conversations.for_topic``'s order) and each conversation's said messages (the memory
# tools' listings). ``changes`` loses the rows ``Database.next_seq`` left before it deleted them too (the sequence
# itself is in ``sqlite_sequence``); deletions keep theirs.
_V16 = """
CREATE INDEX turns_by_firing ON turns(firing_id) WHERE firing_id IS NOT NULL;
CREATE INDEX firings_by_schedule ON firings(schedule_id) WHERE schedule_id IS NOT NULL;
CREATE INDEX firings_by_conversation ON firings(conversation_id) WHERE conversation_id IS NOT NULL;
CREATE INDEX schedules_by_conversation ON schedules(conversation_id) WHERE conversation_id IS NOT NULL;
CREATE INDEX reminders_by_conversation ON reminders(conversation_id);
CREATE INDEX continuations_by_conversation ON continuations(conversation_id);
CREATE INDEX messages_by_reminder ON messages(reminder_id) WHERE reminder_id IS NOT NULL;
CREATE INDEX conversations_by_activity ON conversations(coalesce(last_activity_at, updated_at), id);
CREATE INDEX messages_said_by_conversation ON messages(conversation_id, at) WHERE said IS NOT NULL;
DELETE FROM changes WHERE kind != 'stamp.deleted';
"""

# 17 (2026-12-06): a ``secret`` notice's request (``secret_requests``): JSON ``{id, label, reason, state,
# expires_at}``, NULL on every other message. The value the user gives is never stored.
_V17 = "ALTER TABLE messages ADD COLUMN secret TEXT;"

# 18 (2026-12-09): which backend owns each stored session (``claude``, ``agy``, ...), so switching a
# conversation between backends starts fresh with a recap instead of passing an incompatible session id.
_V18 = "ALTER TABLE sessions ADD COLUMN backend TEXT NOT NULL DEFAULT 'claude';"

# 19 (2026-12-09): a conversation's own effort level (``set_effort_override``), ahead of its topic's ``effort``.
# Clients see it, so the update trigger watches it.
_V19 = ("ALTER TABLE conversations ADD COLUMN effort_override TEXT;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V19_CONVERSATION_COLUMNS))

# 20 (2026-12-13): a continuation set, cancelled or fired stamps its conversation, whose wire form carries the
# pending one (protocol 2.29 ``Conversation.continuation``: the apps mark a conversation that queued a deploy).
_V20 = ("CREATE TRIGGER v3_continuations_insert AFTER INSERT ON continuations BEGIN "
        + _touch_conversation("new.conversation_id") + " END;\n"
        "CREATE TRIGGER v3_continuations_update AFTER UPDATE OF state ON continuations"
        " WHEN old.state IS NOT new.state BEGIN " + _touch_conversation("new.conversation_id") + " END;")

# 21 (2026-12-15): an ephemeral conversation (protocol 2.32): made so in a topic whose ``ephemeral`` setting is on,
# left out of Recent by the apps and deleted, its transcripts too, a day after it went quiet unless kept
# (``Conversations.set_ephemeral``). Clients see it, so the update trigger watches it.
_V21 = ("ALTER TABLE conversations ADD COLUMN ephemeral INTEGER NOT NULL DEFAULT 0;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V21_CONVERSATION_COLUMNS))

# 22 (2026-12-16): subagents (protocol 2.35; docs/superpowers/specs/2026-12-16-subagents-design.md). A subagent is a
# hidden conversation of its parent's topic: ``parent_id`` names the conversation whose agent started it (deleting
# the parent deletes it), and the parent's ``subagent`` notice carries its card, JSON ``{id, description, model,
# status, started_at, ended_at, summary}``, NULL on every other message. Neither is a wire column of conversations.
_V22 = ("ALTER TABLE conversations ADD COLUMN parent_id TEXT REFERENCES conversations(id) ON DELETE CASCADE;\n"
        "CREATE INDEX conversations_by_parent ON conversations(parent_id) WHERE parent_id IS NOT NULL;\n"
        "ALTER TABLE messages ADD COLUMN subagent TEXT;\n"
        "CREATE INDEX messages_subagent_cards ON messages(conversation_id) WHERE subagent IS NOT NULL;")

# 23 (2026-12-16): how many of the user's messages wait for the conversation's running turn to take them in
# (protocol 2.37 ``Conversation.waiting``; ``AgentRuntime`` writes it, ``reset_states`` zeroes it at start): the apps
# show Send now while one waits. Clients see it, so the update trigger watches it.
_V23 = ("ALTER TABLE conversations ADD COLUMN waiting INTEGER NOT NULL DEFAULT 0;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V23_CONVERSATION_COLUMNS))

# 24 (2026-12-16): the effort its calls run on (protocol 2.38 ``Conversation.voice_effort_override``), beside its
# voice model; NULL: medium. Clients see it, so the update trigger watches it.
_V24 = ("ALTER TABLE conversations ADD COLUMN voice_effort_override TEXT;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V24_CONVERSATION_COLUMNS))

# 25 (2026-12-20): a topic's ``quiet`` setting (protocol 2.43) took over what ``ephemeral`` also did (its
# conversations' replies count for nothing, and they stay out of Recent); the two are separate toggles now. A
# topic that sets ``ephemeral: true`` itself gets ``quiet: true`` too, so it behaves as before.
_V25 = ("UPDATE topics SET settings = json_set(settings, '$.quiet', json('true'))"
        " WHERE json_type(settings, '$.ephemeral') = 'true' AND json_type(settings, '$.quiet') IS NULL;\n")

# 26 (2026-12-26): what a continuation waits for (protocol 2.47 ``PendingContinuation.after_restart``): Claub's next
# start, or only its ``due_at``. The rows from before wait for the start, as they all did.
_V26 = "ALTER TABLE continuations ADD COLUMN after_restart INTEGER NOT NULL DEFAULT 1;"

# 27 (2026-12-28): a kept conversation (``Conversations.set_ephemeral`` false) is an ordinary one in a quiet topic too:
# its replies count, notify and show in Recent. Clients see it as ``quiet``, so the update trigger watches it.
_V27 = ("ALTER TABLE conversations ADD COLUMN kept INTEGER NOT NULL DEFAULT 0;\n"
        "DROP TRIGGER v3_conversations_update;\n"
        + _update_trigger("conversations", _V27_CONVERSATION_COLUMNS))

# 28 (2026-12-28): when the running turn took a steered message in (protocol 2.52 ``Message.taken_at``), NULL while it
# waits and on every other message: the apps hold it at the end of the turn until then (``Messages.taken``).
_V28 = "ALTER TABLE messages ADD COLUMN taken_at REAL;"

# 29 (2026-12-29): private machines' messages and notes are encrypted at rest (``enc:v1:…``, ``store/crypto.py``), so
# the on-disk FTS5 triggers skip encrypted rows instead of indexing ciphertext (private search uses an in-memory FTS5
# index). Updating a plaintext row to ciphertext deletes its old entry from the on-disk FTS table automatically.
_V29 = """
DROP TRIGGER IF EXISTS messages_ai;
DROP TRIGGER IF EXISTS messages_ad;
DROP TRIGGER IF EXISTS messages_au;
CREATE TRIGGER messages_ai AFTER INSERT ON messages
WHEN new.said IS NOT NULL AND new.said NOT LIKE 'enc:v1:%' BEGIN
    INSERT INTO messages_fts(rowid, said) VALUES (new.id, new.said);
END;
CREATE TRIGGER messages_ad AFTER DELETE ON messages
WHEN old.said IS NOT NULL AND old.said NOT LIKE 'enc:v1:%' BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, said) VALUES ('delete', old.id, old.said);
END;
CREATE TRIGGER messages_au AFTER UPDATE OF said ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, said)
        SELECT 'delete', old.id, old.said WHERE old.said IS NOT NULL AND old.said NOT LIKE 'enc:v1:%';
    INSERT INTO messages_fts(rowid, said)
        SELECT new.id, new.said WHERE new.said IS NOT NULL AND new.said NOT LIKE 'enc:v1:%';
END;

DROP TRIGGER IF EXISTS notes_ai;
DROP TRIGGER IF EXISTS notes_ad;
DROP TRIGGER IF EXISTS notes_au;
CREATE TRIGGER notes_ai AFTER INSERT ON notes
WHEN new.heading NOT LIKE 'enc:v1:%' AND new.text NOT LIKE 'enc:v1:%' BEGIN
    INSERT INTO notes_fts(rowid, heading, text) VALUES (new.id, new.heading, new.text);
END;
CREATE TRIGGER notes_ad AFTER DELETE ON notes
WHEN old.heading NOT LIKE 'enc:v1:%' AND old.text NOT LIKE 'enc:v1:%' BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, heading, text) VALUES ('delete', old.id, old.heading, old.text);
END;
CREATE TRIGGER notes_au AFTER UPDATE OF heading, text ON notes BEGIN
    INSERT INTO notes_fts(notes_fts, rowid, heading, text)
        SELECT 'delete', old.id, old.heading, old.text
        WHERE old.heading NOT LIKE 'enc:v1:%' AND old.text NOT LIKE 'enc:v1:%';
    INSERT INTO notes_fts(rowid, heading, text)
        SELECT new.id, new.heading, new.text
        WHERE new.heading NOT LIKE 'enc:v1:%' AND new.text NOT LIKE 'enc:v1:%';
END;
"""

_V30 = "ALTER TABLE messages ADD COLUMN accepted_at REAL;"

MIGRATIONS: tuple[str, ...] = (
    _V4, _V5, _V6, _V7, _V8, _V9, _V10, _V11, _V12, _V13, _V14, _V15, _V16, _V17, _V18, _V19, _V20, _V21, _V22, _V23,
    _V24, _V25, _V26, _V27, _V28, _V29, _V30,
)
