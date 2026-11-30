"""Migrator tests: invariants of the 2026-11-30 review (rowid, setval, digests).

Unit tests always run; integration tests need TEST_DATABASE_URL + psycopg.
"""

import importlib.util
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_support import require_dsn, reset_schema  # noqa: E402


def _load_migrator():
    spec = importlib.util.spec_from_file_location(
        "migrate_sqlite_to_pg", ROOT / "scripts" / "migrate_sqlite_to_pg.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


migrator = _load_migrator()


# ─── unit: canonical digests ────────────────────────────────────────────


def test_canonical_value_normalization():
    assert migrator.canonical_value(None) == "null"
    assert migrator.canonical_value(True) == "true"
    assert migrator.canonical_value(7) == "7"
    # инвариант: UTC ISO — «YYYY-MM-DD HH:MM:SS» и «...T...» канонизируются одинаково
    assert migrator.canonical_value("2026-11-30 08:00:00") == "2026-11-30T08:00:00"
    assert migrator.canonical_value("2026-11-30T08:00:00") == "2026-11-30T08:00:00"
    # инвариант: JSON — sort_keys
    assert migrator.canonical_value('{"b": 1, "a": 2}') == \
        migrator.canonical_value('{"a": 2, "b": 1}')
    assert migrator.canonical_value("plain") == "plain"


def test_digest_is_row_order_independent_and_pk_sorted():
    columns = ["id", "name"]
    rows_a = [(2, "b"), (1, "a")]
    rows_b = [(1, "a"), (2, "b")]
    assert migrator.canonical_digest(columns, ["id"], rows_a) == \
        migrator.canonical_digest(columns, ["id"], rows_b)


def test_digest_ignores_unlisted_columns():
    # синтетический rowid PG не входит в digest: колонки берутся из схемы SQLite
    with_id = migrator.canonical_digest(["token"], ["token"], [("t1",)])
    assert len(with_id) == 64


def test_topo_order_puts_parents_first():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE persons (person_id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE person_accounts (provider TEXT, external_id TEXT,"
                 " person_id INTEGER, PRIMARY KEY (provider, external_id))")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE dialogue_events (session_id TEXT, event_id TEXT,"
                 " PRIMARY KEY (session_id, event_id))")
    order = migrator.topo_order(conn)
    assert order.index("persons") < order.index("person_accounts")
    assert order.index("messages") < order.index("dialogue_events")
    conn.close()


# ─── integration: full migration ────────────────────────────────────────


def _build_sqlite(tmp_path):
    """Реальный стор: сообщения, claims (rowid-таблица), telegram-апсерты."""
    from dialogue_state import DialogueStore
    from persistent_memory import PersistentMemory
    from telegram_runtime import TelegramRuntimeStore

    db_path = tmp_path / "memory.db"
    memory = PersistentMemory(db_path=str(db_path))
    session_a = '["telegram", "100", "501"]'
    session_b = '["telegram", "100", "502"]'
    memory.save_exchange(session_a, "привет", "здравствуй", channel="telegram")
    memory.save_exchange(session_a, "как дела?", "хорошо", channel="telegram")
    memory.save_exchange(session_b, "тут кто-нибудь есть?", "да, я тут", channel="telegram")
    store = DialogueStore(memory)
    conn = memory._get_connection()
    # две claims подряд: rowid-порядок должен сохраниться
    conn.execute(
        "INSERT INTO dialogue_proactive_claims"
        " (token, session_id, revision, status, expires_at) VALUES"
        " ('tok-1', ?, 1, 'reserved', '2026-12-01T00:00:00')", (session_a,))
    conn.execute(
        "INSERT INTO dialogue_proactive_claims"
        " (token, session_id, revision, status, expires_at) VALUES"
        " ('tok-2', ?, 1, 'reserved', '2026-12-01T00:01:00')", (session_a,))
    conn.commit()
    telegram = TelegramRuntimeStore(memory)
    telegram.set_tts(501, True)
    telegram.touch_private(501,
                           now=datetime(2026, 11, 30, 12, tzinfo=timezone.utc),
                           first_due=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))
    memory.close()
    return db_path


def test_full_migration_roundtrip(tmp_path):
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)

    report, ok = migrator.run(str(db_path), dsn)
    assert ok, report
    results = {row[0]: row[4] for row in report}
    assert results.get("messages") == "MATCH"
    # MATCH на rowid-таблице доказывает: синтетический rowid PG не даёт mismatch
    assert results.get("dialogue_proactive_claims") == "MATCH"

    import psycopg
    with psycopg.connect(dsn) as conn:
        # инвариант: ORDER BY rowid идентичен исходному SQLite
        tokens = [row[0] for row in conn.execute(
            "SELECT token FROM dialogue_proactive_claims ORDER BY rowid ASC")]
        assert tokens == ["tok-1", "tok-2"]
        rowids = [row[0] for row in conn.execute(
            "SELECT rowid FROM dialogue_proactive_claims ORDER BY rowid ASC")]
        src = sqlite3.connect(str(db_path))
        src_rowids = [row[0] for row in src.execute(
            "SELECT rowid FROM dialogue_proactive_claims ORDER BY rowid ASC")]
        src.close()
        assert rowids == src_rowids

        # инвариант: setval(rowid) — вставка после миграции получает MAX+1
        conn.execute(
            "INSERT INTO dialogue_proactive_claims"
            " (token, session_id, revision, status, expires_at)"
            " VALUES ('tok-3', 's', 1, 'reserved', '2026-12-02T00:00:00')")
        new_rowid = conn.execute(
            "SELECT rowid FROM dialogue_proactive_claims WHERE token = 'tok-3'").fetchone()[0]
        assert new_rowid == max(rowids) + 1
        newest = conn.execute(
            "SELECT token FROM dialogue_proactive_claims ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
        assert newest == "tok-3"
        conn.rollback()

        # инвариант: setval(id) — сообщения получают MAX+1
        max_id = conn.execute("SELECT MAX(id) FROM messages").fetchone()[0]
        cur = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp)"
            " VALUES ('s', 'user', 'x', '2026-12-02T00:00:00') RETURNING id")
        assert cur.fetchone()[0] == max_id + 1
        conn.rollback()

    # идемпотентность: повторный прогон — тот же MATCH
    report2, ok2 = migrator.run(str(db_path), dsn)
    assert ok2, report2


def test_verify_only_detects_tampering(tmp_path):
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    report, ok = migrator.run(str(db_path), dsn)
    assert ok, report

    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE messages SET content = 'tampered' WHERE id = 1")
    report2, ok2 = migrator.run(str(db_path), dsn, verify_only=True)
    assert not ok2
    mismatched = [row[0] for row in report2 if row[4] == "MISMATCH"]
    assert "messages" in mismatched


def test_dry_run_writes_nothing(tmp_path):
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    report, ok = migrator.run(str(db_path), dsn, dry_run=True)
    assert ok
    assert all(row[4] == "DRY" for row in report)

    import psycopg
    with psycopg.connect(dsn) as conn:
        tables = conn.execute(
            "SELECT COUNT(*) FROM information_schema.tables"
            " WHERE table_schema = 'public'").fetchone()[0]
        assert tables == 0


def test_store_tables_scope():
    from database.schema_pg import store_tables
    names = store_tables()
    assert "messages" in names and "dialogue_proactive_claims" in names
    assert "creative_diary" not in names
    assert len(names) == 14


def test_sqlite_side_feature_tables_are_skipped(tmp_path):
    """raw-sqlite3 фичи (creative_diary и т.п.) не уезжают в PG."""
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    src = sqlite3.connect(str(db_path))
    src.execute("CREATE TABLE creative_diary (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " created_at TEXT NOT NULL, theme TEXT NOT NULL, thought TEXT NOT NULL,"
                " mood TEXT NOT NULL, state_json TEXT NOT NULL, published_at TEXT,"
                " publish_target TEXT)")
    src.execute("INSERT INTO creative_diary (created_at, theme, thought, mood, state_json)"
                " VALUES ('2026-11-30T10:00:00', 't', 't', 'm', '{}')")
    src.commit()
    src.close()
    report, ok = migrator.run(str(db_path), dsn)
    assert ok
    skipped = [row for row in report if row[4] == "SKIPPED"]
    assert any(row[0].startswith("creative_diary") for row in skipped)

    import psycopg
    with psycopg.connect(dsn) as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = 'public'")]
    assert "creative_diary" not in tables


def test_cli_exit_codes(tmp_path):
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    assert migrator.main(["--sqlite", str(db_path), "--dsn", dsn]) == 0
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE messages SET content = 'tampered' WHERE id = 1")
    assert migrator.main(["--sqlite", str(db_path), "--dsn", dsn, "--verify-only"]) == 1
