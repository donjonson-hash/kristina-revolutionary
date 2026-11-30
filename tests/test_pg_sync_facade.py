"""PGSyncFacade contract tests (integration: TEST_DATABASE_URL + psycopg)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_support import require_dsn, reset_schema  # noqa: E402


def test_row_access_shapes():
    pytest.importorskip("psycopg")
    from database.pg_sync_facade import Row
    row = Row(("id", "name"), (1, "x"))
    assert row[0] == 1 and row["name"] == "x"
    assert dict(row) == {"id": 1, "name": "x"}
    assert set(row.keys()) == {"id", "name"}


def test_pool_open_close_and_timeouts():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    facade = PGSyncFacade(dsn)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            st = conn.execute("SHOW statement_timeout").fetchone()[0]
            lt = conn.execute("SHOW lock_timeout").fetchone()[0]
            assert st == "5s", st
            assert lt == "2s", lt
    finally:
        facade.close()


def test_one_physical_connection_per_transaction():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    facade = PGSyncFacade(dsn, max_size=4)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            first = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            second = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            conn.execute("BEGIN IMMEDIATE")
            third = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            assert first == second == third
    finally:
        facade.close()


def test_begin_immediate_block_commits_and_rolls_back():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    from database.schema_pg import create_all
    facade = PGSyncFacade(dsn)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            create_all(conn)
        # commit path: with-block + BEGIN IMMEDIATE, как в save_exchange
        with facade.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO sessions (session_id, user_name) VALUES (?, ?)",
                ("s1", "a"))
        with facade.transaction() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE session_id = 's1'").fetchone()[0] == 1
        # rollback path: исключение внутри with откатывает транзакцию
        with pytest.raises(RuntimeError):
            with facade.transaction() as conn:
                conn.execute(
                    "INSERT INTO sessions (session_id, user_name) VALUES (?, ?)",
                    ("s2", "b"))
                raise RuntimeError("boom")
        with facade.transaction() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE session_id = 's2'").fetchone()[0] == 0
    finally:
        facade.close()


def test_pragma_table_info_shim():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    from database.schema_pg import create_all
    facade = PGSyncFacade(dsn)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            create_all(conn)
            rows = conn.execute("PRAGMA table_info(messages)").fetchall()
            names = [row[1] for row in rows]
            assert names[:3] == ["id", "session_id", "role"]
    finally:
        facade.close()


def test_lastrowid_via_returning():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    from database.schema_pg import create_all
    facade = PGSyncFacade(dsn)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            create_all(conn)
        with facade.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp)"
                " VALUES (?, 'user', ?, ?) RETURNING id",
                ("s1", "hello", "2026-11-30T10:00:00"))
            assert cur.lastrowid == 1
            cur2 = conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp)"
                " VALUES (?, 'user', ?, ?) RETURNING id",
                ("s1", "world", "2026-11-30T10:00:01"))
            assert cur2.lastrowid == 2
    finally:
        facade.close()


def test_lock_timeout_blocks_second_writer():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    from database.schema_pg import create_all
    facade = PGSyncFacade(dsn, max_size=4)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            create_all(conn)
        with facade.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions (session_id) VALUES (?)", ("lock-me",))
        writer_a = facade.connection()
        writer_a.execute("BEGIN IMMEDIATE")
        writer_a.execute("UPDATE sessions SET user_name = 'a' WHERE session_id = 'lock-me'")
        try:
            writer_b = facade.connection()
            with pytest.raises(Exception) as caught:
                writer_b.execute("BEGIN IMMEDIATE")
                writer_b.execute("UPDATE sessions SET user_name = 'b' WHERE session_id = 'lock-me'")
            assert "ock" in type(caught.value).__name__ or "timeout" in str(caught.value).lower()
        finally:
            writer_a.rollback()
    finally:
        facade.close()


def test_commit_failure_still_returns_connection(monkeypatch):
    """Слот пула возвращается даже если commit() бросает (ревью PR 103)."""
    import psycopg
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    facade = PGSyncFacade(dsn, max_size=1)
    facade.open(wait=True)
    returned = []
    original_putconn = facade._pool.putconn

    def counting_putconn(conn, *args, **kwargs):
        returned.append(conn)
        return original_putconn(conn, *args, **kwargs)

    facade._pool.putconn = counting_putconn

    def broken_commit(self):
        raise psycopg.OperationalError("simulated commit failure")

    monkeypatch.setattr(psycopg.Connection, "commit", broken_commit)
    try:
        conn = facade.connection()
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(psycopg.OperationalError):
            conn.commit()
        assert returned, "putconn must run even when commit fails"
    finally:
        facade.close()


def test_literal_percent_without_params_roundtrips():
    """psycopg v3 не разэкранирует %% без параметров: литеральный % цел."""
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    facade = PGSyncFacade(dsn)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            assert conn.execute("SELECT '100%'").fetchone()[0] == "100%"
            # с params конвертация удваивает % и psycopg разэкранирует обратно
            assert conn.execute("SELECT ? || '100%'", ("a",)).fetchone()[0] == "a100%"
    finally:
        facade.close()


def test_reads_release_connections():
    dsn = require_dsn()
    reset_schema(dsn)
    from database.pg_sync_facade import PGSyncFacade
    from database.schema_pg import create_all
    facade = PGSyncFacade(dsn, max_size=1)
    facade.open(wait=True)
    try:
        with facade.transaction() as conn:
            create_all(conn)
        # max_size=1: 30 последовательных чтений не должны исчерпать пул,
        # если коннект возвращается после буферизации
        for _ in range(30):
            conn = facade.connection()
            assert conn.execute("SELECT 1").fetchone()[0] == 1
            conn.close()
    finally:
        facade.close()
