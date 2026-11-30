"""Unit tests for the SQLite->psycopg dialect contract (PR 2, Stage B)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database.dialect import (  # noqa: E402
    begin_statement,
    is_begin,
    is_commit,
    is_rollback,
    to_psycopg,
)


def test_plain_placeholders():
    assert to_psycopg("SELECT * FROM t WHERE a = ? AND b = ?") == \
        "SELECT * FROM t WHERE a = %s AND b = %s"


def test_question_mark_inside_literal_untouched():
    assert to_psycopg("SELECT * FROM t WHERE s = 'what?' AND x = ?") == \
        "SELECT * FROM t WHERE s = 'what?' AND x = %s"


def test_escaped_quote_keeps_literal_open():
    assert to_psycopg("SELECT * FROM t WHERE s = 'it''s ? here'") == \
        "SELECT * FROM t WHERE s = 'it''s ? here'"


def test_literal_percent_doubled_inside_and_outside_literals():
    # контракт: LIKE-литералы и любые литеральные % удваиваются
    assert to_psycopg("SELECT * FROM t WHERE c LIKE '%100%' AND x = ?") == \
        "SELECT * FROM t WHERE c LIKE '%%100%%' AND x = %s"


def test_like_index_prefix_percent():
    # реальный запрос из persistent_memory.search_cross_chat_speakers
    sql = "SELECT * FROM messages WHERE session_id LIKE '[%' AND (content LIKE ?)"
    assert to_psycopg(sql) == \
        "SELECT * FROM messages WHERE session_id LIKE '[%%' AND (content LIKE %s)"


def test_mixed_literal_and_placeholder():
    assert to_psycopg("SELECT * FROM t WHERE a = ? AND s = '50% ?'") == \
        "SELECT * FROM t WHERE a = %s AND s = '50%% ?'"


def test_insert_returning_unaffected():
    sql = "INSERT INTO messages (session_id) VALUES (?) RETURNING id"
    assert to_psycopg(sql) == "INSERT INTO messages (session_id) VALUES (%s) RETURNING id"


def test_begin_immediate_detection():
    assert is_begin("BEGIN IMMEDIATE")
    assert is_begin("  begin exclusive")
    assert not is_begin("BEGINNING")
    assert is_commit("COMMIT;") and is_commit("end")
    assert is_rollback("ROLLBACK")
    assert begin_statement() == "BEGIN"


def test_non_string_sql_rejected():
    try:
        to_psycopg(None)  # type: ignore[arg-type]
    except TypeError:
        return
    raise AssertionError("expected TypeError")
