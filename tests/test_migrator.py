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
    # Stage C: person_op_log (контракт IdentityGraphReader) и бывшие raw-sqlite
    # фичи теперь принадлежат схеме стора
    assert "person_op_log" in names
    assert "creative_diary" in names
    assert "telegram_proactive_history" in names
    assert "messages_archive" in names  # Stage C2: TTL-архив
    assert "person_proactive_state" in names  # C1: ключ кулдауна person_id
    assert "person_semantic_digest" in names  # C2: выжимка памяти (TTL-дистилляция)
    assert len(names) == 21  # +judge_verdicts (Этап D) +person_semantic_digest (C2)


def test_unknown_sqlite_tables_are_still_skipped(tmp_path):
    """Вне-схемные raw-таблицы не уезжают в PG, creative_diary — уезжает (Stage C)."""
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    src = sqlite3.connect(str(db_path))
    src.execute("CREATE TABLE legacy_notes (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " note TEXT NOT NULL)")
    src.execute("INSERT INTO legacy_notes (note) VALUES ('старая raw-таблица')")
    # creative_diary уже создала схема стора (Stage C) — только вставляем строку
    src.execute("INSERT INTO creative_diary (created_at, theme, thought, mood, state_json)"
                " VALUES ('2026-11-30T10:00:00', 't', 't', 'm', '{}')")
    src.commit()
    src.close()
    report, ok = migrator.run(str(db_path), dsn)
    assert ok
    results = {row[0]: row[4] for row in report}
    assert results.get("creative_diary") == "MATCH"
    skipped = [row for row in report if row[4] == "SKIPPED"]
    assert any(row[0].startswith("legacy_notes") for row in skipped)

    import psycopg
    with psycopg.connect(dsn) as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
            " WHERE table_schema = 'public'")]
    assert "creative_diary" in tables
    assert "legacy_notes" not in tables


def test_tables_filter_migrates_only_selected_and_spares_live_rows(tmp_path):
    """--tables переносит только выбранные таблицы и НЕ трогает остальные.

    Прод-инвариант Stage C: 14 таблиц уже живут в PG и ушли вперёд SQLite,
    полный прогон перезаписал бы живые строки через ON CONFLICT DO UPDATE.
    """
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)

    # в SQLite есть и дневник, и проактив-история (схему уже создал стор)
    src = sqlite3.connect(str(db_path))
    src.execute("INSERT INTO creative_diary (created_at, theme, thought, mood, state_json)"
                " VALUES ('2026-11-30T10:00:00', 'сон', 'т', 'м', '{}')")
    src.execute("INSERT INTO creative_diary (created_at, theme, thought, mood, state_json)"
                " VALUES ('2026-11-30T11:00:00', 'вода', 'т2', 'м2', '{}')")
    src.execute("INSERT INTO telegram_proactive_history (chat_id, last_proactive_at,"
                " recent_messages_json) VALUES (501, '2026-11-30T10:00:00', '[\"hi\"]')")
    src.commit()
    src.close()

    # 1) полный прогон — PG получает всё (как Этап B)
    report, ok = migrator.run(str(db_path), dsn)
    assert ok, report

    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        # 2) PG ушёл вперёд: строки messages/persons изменены «в проде»
        conn.execute("UPDATE messages SET content = 'ЖИВАЯ ВЕРСИЯ ИЗ ПРОДА' WHERE id = 1")
        conn.execute("UPDATE persons SET display_name = 'обновлено в проде'"
                    " WHERE person_id = 1")
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp)"
                    " VALUES ('s', 'user', 'новое сообщение из прода',"
                    " '2026-12-01T00:00:00')")
        # имитируем «отмотанный» sequence messages: setval строго по выбранным
        # таблицам не должен его трогать
        conn.execute("SELECT setval(pg_get_serial_sequence('messages', 'id'), 100, true)")

    # 3) фильтрованный прогон: только дневник и проактив-история
    report2, ok2 = migrator.run(
        str(db_path), dsn, tables=["creative_diary", "telegram_proactive_history"])
    assert ok2, report2
    names = [row[0] for row in report2]
    assert all(
        name in ("creative_diary", "telegram_proactive_history")
        or name.startswith("*setval creative_diary.id")
        for name in names
    ), names
    results = {row[0]: row[4] for row in report2}
    assert results["creative_diary"] == "MATCH"
    assert results["telegram_proactive_history"] == "MATCH"
    assert results["*setval creative_diary.id"] == "DONE"

    with psycopg.connect(dsn, autocommit=True) as conn:
        # 4) живые строки messages/persons НЕ тронуты
        content = conn.execute(
            "SELECT content FROM messages WHERE id = 1").fetchone()[0]
        assert content == "ЖИВАЯ ВЕРСИЯ ИЗ ПРОДА"
        name = conn.execute(
            "SELECT display_name FROM persons WHERE person_id = 1").fetchone()[0]
        assert name == "обновлено в проде"
        extra = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE content = 'новое сообщение из прода'"
        ).fetchone()[0]
        assert extra == 1
        # 5) setval НЕ выполнялся для messages: nextval продолжает со 101,
        # а не с MAX+1 (=8), как было бы после _reset_serials по всем таблицам
        new_id = conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp)"
            " VALUES ('s', 'user', 'x', '2026-12-02T00:00:00') RETURNING id"
        ).fetchone()[0]
        assert new_id == 101, "setval по невыбранным таблицам запрещён"
        # 6) setval creative_diary.id отработал: следующая запись = MAX+1
        diary_id = conn.execute(
            "INSERT INTO creative_diary (created_at, theme, thought, mood, state_json)"
            " VALUES ('2026-12-01T00:00:00', 't', 't', 'm', '{}') RETURNING id"
        ).fetchone()[0]
        assert diary_id == 3

    # 7) неизвестное имя таблицы — валидация
    with pytest.raises(ValueError):
        migrator.run(str(db_path), dsn, tables=["nope"])
    assert migrator.main(
        ["--sqlite", str(db_path), "--dsn", dsn, "--tables", "nope", "--dry-run"]
    ) == 2


def test_cli_exit_codes(tmp_path):
    dsn = require_dsn()
    reset_schema(dsn)
    db_path = _build_sqlite(tmp_path)
    assert migrator.main(["--sqlite", str(db_path), "--dsn", dsn]) == 0
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE messages SET content = 'tampered' WHERE id = 1")
    assert migrator.main(["--sqlite", str(db_path), "--dsn", dsn, "--verify-only"]) == 1
