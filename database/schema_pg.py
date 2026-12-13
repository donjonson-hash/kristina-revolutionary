"""PostgreSQL schema for the Kristina memory store (``kristina_memory.db``).

Mirrors the SQLite DDL created by ``persistent_memory.PersistentMemory._init_db``
plus the ``init_tables`` of ``intention_cycle`` / ``dialogue_state`` /
``telegram_runtime``. Invariants (Stage B):

- Every timestamp-like column stays ``TEXT`` holding the exact strings SQLite
  stored (ISO-8601 with ``T`` or ``YYYY-MM-DD HH:MM:SS``) — required so the
  migrator's canonical SHA-256 digests match bit-for-bit.
- Defaults for ``created_at`` / ``last_active`` reproduce SQLite's
  ``CURRENT_TIMESTAMP`` format: ``YYYY-MM-DD HH:MM:SS`` in UTC.
- ``dialogue_proactive_claims`` gets an explicit ``rowid BIGSERIAL`` column so
  the store's ``ORDER BY rowid`` SQL runs unchanged on both engines.
- Only schema for the MEMORY database. The brain state database
  (``kristina_state.db``: ``nightly_rem_runs``, ``synaptic_reward_ledger``,
  brain-core tables) stays SQLite and is out of Stage B scope.

``AUTOINCREMENT`` tables (messages.id, persons.person_id) map to ``BIGSERIAL``;
the migrator aligns the sequences with ``setval``.
"""

from typing import Any, List, Sequence

# SQLite CURRENT_TIMESTAMP renders UTC as "YYYY-MM-DD HH:MM:SS".
_SQLITE_NOW = "(to_char((now() AT TIME ZONE 'utc'), 'YYYY-MM-DD HH24:MI:SS'))"

# Tables holding AUTOINCREMENT integer PKs; the migrator runs setval on these.
SERIAL_TABLES = {
    "messages": "id",
    "persons": "person_id",
    "creative_diary": "id",
    "person_op_log": "id",
}

DDL: Sequence[str] = (
    """CREATE TABLE IF NOT EXISTS messages (
        id BIGSERIAL PRIMARY KEY,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        speaker TEXT,
        channel TEXT DEFAULT 'unknown',
        timestamp TEXT NOT NULL,
        created_at TEXT DEFAULT """ + _SQLITE_NOW + """
    )""",
    "CREATE INDEX IF NOT EXISTS idx_session ON messages(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_timestamp ON messages(timestamp)",
    """CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        user_name TEXT,
        channel TEXT,
        voice_preference TEXT,
        created_at TEXT DEFAULT """ + _SQLITE_NOW + """,
        last_active TEXT DEFAULT """ + _SQLITE_NOW + """
    )""",
    """CREATE TABLE IF NOT EXISTS cognitive_interests (
        session_id TEXT PRIMARY KEY,
        topic TEXT NOT NULL,
        reflection TEXT NOT NULL,
        source_quote TEXT NOT NULL,
        source_message_id BIGINT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS persons (
        person_id BIGSERIAL PRIMARY KEY,
        display_name TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS person_accounts (
        provider TEXT NOT NULL,
        external_id TEXT NOT NULL,
        person_id BIGINT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (provider, external_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_person_accounts_person ON person_accounts(person_id)",
    """CREATE TABLE IF NOT EXISTS session_persons (
        session_id TEXT PRIMARY KEY,
        person_id BIGINT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS dialogue_states (
        session_id TEXT PRIMARY KEY, state_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS dialogue_events (
        session_id TEXT NOT NULL, event_id TEXT NOT NULL, input_sha256 TEXT NOT NULL,
        user_message_id BIGINT NOT NULL, assistant_message_id BIGINT NOT NULL,
        update_json TEXT NOT NULL, PRIMARY KEY (session_id, event_id)
    )""",
    """CREATE TABLE IF NOT EXISTS dialogue_proactive_claims (
        rowid BIGSERIAL,
        token TEXT PRIMARY KEY, session_id TEXT NOT NULL, revision BIGINT NOT NULL,
        status TEXT NOT NULL, expires_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS dialogue_claim_session
        ON dialogue_proactive_claims(session_id, revision)""",
    """CREATE TABLE IF NOT EXISTS agent_intentions (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL, source_message_id BIGINT NOT NULL,
        research_source_message_id BIGINT NOT NULL DEFAULT 0, research_target TEXT,
        status TEXT NOT NULL CHECK(status IN
            ('planning','planned','running','completed','declined','failed','cancelled')),
        created_at TEXT NOT NULL, due_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        plan TEXT, result TEXT, reason TEXT, evidence TEXT,
        emotion_applied BIGINT NOT NULL DEFAULT 0,
        UNIQUE(session_id, source_message_id, research_source_message_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_intention
        ON agent_intentions((1)) WHERE status IN ('planning','planned','running')""",
    """CREATE TABLE IF NOT EXISTS agent_work_budget (
        id BIGINT PRIMARY KEY CHECK(id = 1), last_started TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS telegram_user_preferences (
        user_id BIGINT PRIMARY KEY CHECK (user_id > 0),
        tts_enabled BIGINT NOT NULL CHECK (tts_enabled IN (0, 1))
    )""",
    """CREATE TABLE IF NOT EXISTS telegram_session_preferences (
        session_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL, chat_id BIGINT NOT NULL,
        agent_id TEXT NOT NULL CHECK (agent_id IN ('kristina','advisor','creative','trendscout'))
    )""",
    """CREATE TABLE IF NOT EXISTS telegram_private_chats (
        chat_id BIGINT PRIMARY KEY CHECK (chat_id > 0),
        last_user_at TEXT NOT NULL, next_opportunity_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS messages_archive (
        id BIGINT PRIMARY KEY,
        session_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        speaker TEXT,
        channel TEXT DEFAULT 'unknown',
        timestamp TEXT NOT NULL,
        created_at TEXT DEFAULT """ + _SQLITE_NOW + """
    )""",
    "CREATE INDEX IF NOT EXISTS idx_messages_archive_session ON messages_archive(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_messages_archive_timestamp ON messages_archive(timestamp)",
    """CREATE TABLE IF NOT EXISTS person_op_log (
        id BIGSERIAL PRIMARY KEY,
        person_id BIGINT NOT NULL,
        op TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_person_op_log_person ON person_op_log(person_id)",
    "CREATE INDEX IF NOT EXISTS idx_person_op_log_op ON person_op_log(op)",
    """CREATE TABLE IF NOT EXISTS creative_diary (
        id BIGSERIAL PRIMARY KEY,
        created_at TEXT NOT NULL,
        theme TEXT NOT NULL,
        thought TEXT NOT NULL,
        mood TEXT NOT NULL,
        state_json TEXT NOT NULL,
        published_at TEXT,
        publish_target TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS telegram_proactive_history (
        chat_id BIGINT PRIMARY KEY CHECK (chat_id > 0),
        last_proactive_at TEXT,
        recent_messages_json TEXT NOT NULL DEFAULT '[]'
    )""",
    # C1: персональное состояние проактива — ключ кулдауна person_id (контракт п. 3).
    """CREATE TABLE IF NOT EXISTS person_proactive_state (
        person_id BIGINT PRIMARY KEY,
        last_interaction_at TEXT,
        last_active_account_id TEXT,
        last_proactive_at TEXT,
        updated_at TEXT NOT NULL
    )""",
    # Этап D: журнал LLM-судьи (advisory, append-only). Паритет с SQLite.
    """CREATE TABLE IF NOT EXISTS judge_verdicts (
        id BIGSERIAL PRIMARY KEY,
        person_id BIGINT,
        event_id TEXT NOT NULL,
        q_type TEXT NOT NULL,
        verdict TEXT NOT NULL,
        score DOUBLE PRECISION NOT NULL DEFAULT 0,
        comment TEXT,
        created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_judge_verdicts_created ON judge_verdicts(created_at)",
    # C2 (режим 1): выжимка стабильных фактов и границ общения (TTL-дистилляция).
    """CREATE TABLE IF NOT EXISTS person_semantic_digest (
        person_id BIGINT PRIMARY KEY,
        digest TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )""",
)


def store_tables() -> List[str]:
    """Table names owned by the store schema (memory DB core).

    Stage C: creative_diary and telegram_proactive_history moved from
    raw-sqlite writers into the shared store — the schema now owns the full
    table set and nothing in kristina_memory.db is excluded from the
    PostgreSQL migration.
    """
    names = []
    for statement in DDL:
        head = statement.lstrip().split()
        if head[0].upper() == "CREATE" and head[1].upper() == "TABLE":
            # CREATE TABLE [IF NOT EXISTS] <name> ( ... )
            idx = 5 if head[2].upper() == "IF" else 2
            name = head[idx].rstrip("(")
            if name not in names:
                names.append(name)
    return names


def create_all(conn: Any) -> None:
    """Create the full memory schema on a psycopg connection/adapter."""
    for statement in DDL:
        conn.execute(statement)
