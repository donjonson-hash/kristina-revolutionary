"""Stage C2 tests (kristina-revolutionary): остаток Фазы 3 на SQLite + PG16.

1. person_op_log: link / forgetme / ttl_compact — Zero-PII писатели.
2. messages_archive: TTL архивирует вместо удалять, идемпотентно.
3. /forgetme confirm: полное вычищение персоны из всех таблиц + архива,
   остаётся только обезличенная запись op='forgetme'.
4. per-person слот проактива: связанные чаты одного человека без двойного
   пинга (семантика одного победителя слота, как try_claim_proactive_slot).
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_support import require_dsn, reset_schema  # noqa: E402


@pytest.fixture(params=["sqlite", "pg"])
def memory(request, tmp_path, monkeypatch):
    """PersistentMemory на обоих бэкендах: файловый SQLite и живой PG16."""
    if request.param == "pg":
        dsn = require_dsn()
        reset_schema(dsn)
        monkeypatch.setenv("KRISTINA_DATABASE_URL", dsn)
    else:
        monkeypatch.delenv("KRISTINA_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from persistent_memory import PersistentMemory
    return PersistentMemory(db_path=str(tmp_path / "memory.db"))


def _rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def _log_ops(conn):
    return [
        {"person_id": r[0], "op": r[1], "created_at": r[2]}
        for r in _rows(conn, "SELECT person_id, op, created_at FROM person_op_log ORDER BY id")
    ]


# ─── 1. person_op_log: link / forgetme / ttl_compact ─────────────────────


def test_link_confirm_writes_zero_pii_op(memory):
    conn = memory._get_connection()
    s1 = '["telegram", "100", "501"]'
    memory.resolve_person_id(s1)
    s2 = '["telegram", "100", "502"]'
    memory.resolve_person_id(s2)

    # предпросмотр ничего не пишет
    preview = memory.link_accounts(s1, "502", confirmed=False)
    assert preview["status"] == "preview"
    assert _log_ops(conn) == []

    linked = memory.link_accounts(s1, "502", confirmed=True)
    assert linked["status"] == "linked"
    ops = _log_ops(conn)
    assert len(ops) == 1
    assert ops[0]["op"] == "link"
    assert ops[0]["person_id"] == linked["person_id"]
    # Zero-PII: в журнале только person_id/op/created_at, без external_id
    blob = str(ops[0])
    assert "501" not in blob and "502" not in blob and "telegram" not in blob
    datetime.fromisoformat(ops[0]["created_at"])  # UTC ISO парсится


def test_ttl_archives_and_logs_once_per_moved_batch(memory):
    conn = memory._get_connection()
    s = '["telegram", "100", "501"]'
    memory.save_exchange(s, "старое", "старый ответ")
    memory.save_exchange(s, "свежее", "свежий ответ")
    # одна строка стареет явно (история пишет «сейчас», TTL смотрит timestamp)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    with conn:
        conn.execute(
            "UPDATE messages SET timestamp = ? WHERE content IN ('старое', 'старый ответ')",
            (old_ts,),
        )

    report = memory.purge_older_than(30)
    assert report["archived"] == 2  # пара «старое/старый ответ» ушла в архив
    assert report["messages"] == 2
    assert _rows(conn, "SELECT COUNT(*) FROM messages")[0][0] == 2  # свежие на месте
    archived = _rows(conn, "SELECT content FROM messages_archive ORDER BY id")
    assert {r[0] for r in archived} == {"старое", "старый ответ"}

    ops = _log_ops(conn)
    assert len(ops) == 1 and ops[0]["op"] == "ttl_compact"
    assert ops[0]["person_id"] == 0  # системное событие, не персона

    # повторный прогон ничего не двигает и вторую запись не пишет
    again = memory.purge_older_than(30)
    assert again["archived"] == 0
    assert _rows(conn, "SELECT COUNT(*) FROM messages_archive")[0][0] == 2
    assert len(_log_ops(conn)) == 1


# ─── 2. /forgetme confirm: полный контур ─────────────────────────────────


def test_forgetme_clears_everything_but_the_anonymous_record(memory):
    conn = memory._get_connection()
    s = '["telegram", "100", "501"]'
    memory.save_exchange(s, "привет", "здравствуй")
    memory.resolve_person_id(s)
    person = memory._lookup_person_id(("telegram", "501"))
    assert person is not None

    # архив, проактив, настройки чатов — всё с данными персоны
    with conn:
        conn.execute(
            "INSERT INTO messages_archive (id, session_id, role, content, timestamp)"
            " VALUES (900, ?, 'user', 'архивная тайна', '2026-01-01T00:00:00')",
            (s,),
        )
        conn.execute(
            "INSERT INTO telegram_proactive_history (chat_id, last_proactive_at,"
            " recent_messages_json) VALUES (501, '2026-11-30T10:00:00', ?)",
            ('["hi"]',),
        )
        conn.execute(
            "INSERT INTO telegram_user_preferences (user_id, tts_enabled) VALUES (501, 1)"
        )
        conn.execute(
            "INSERT INTO telegram_private_chats (chat_id, last_user_at, next_opportunity_at)"
            " VALUES (501, '2026-11-30T10:00:00', '2026-12-01T10:00:00')"
        )

    preview = memory.forget_person(s, confirmed=False)
    assert preview["status"] == "preview"
    assert _rows(conn, "SELECT COUNT(*) FROM messages_archive")[0][0] == 1

    done = memory.forget_person(s, confirmed=True)
    assert done["status"] == "forgotten"
    for table in ("messages", "messages_archive", "sessions", "session_persons",
                  "person_accounts", "persons", "telegram_proactive_history",
                  "telegram_user_preferences", "telegram_private_chats",
                  "dialogue_states", "dialogue_events", "cognitive_interests"):
        assert _rows(conn, f"SELECT COUNT(*) FROM {table}")[0][0] == 0, table

    # остаётся ровно одна обезличенная запись журнала
    ops = _log_ops(conn)
    assert len(ops) == 1
    assert ops[0]["op"] == "forgetme"
    assert ops[0]["person_id"] == person
    blob = str(ops[0])
    assert "501" not in blob and "привет" not in blob and "архивная" not in blob


# ─── 3. per-person слот проактива ────────────────────────────────────────


def test_person_proactive_slot_prevents_double_ping(memory):
    from dialogue_state import DialogueStore

    store = DialogueStore(memory)
    chat_a = '["telegram", "100", "501"]'
    chat_b = '["telegram", "200", "501"]'  # связанный чат того же человека
    slot = "person:7"

    now = datetime.now(timezone.utc)
    # первый чат забирает слот человека
    claim_a = store.claim_proactive(chat_a, now=now, slot_id=slot, slot_window_minutes=120)
    assert claim_a is not None
    # второй чат ТОГО ЖЕ человека — двойной пинг запрещён
    assert store.claim_proactive(chat_b, now=now, slot_id=slot, slot_window_minutes=120) is None
    # чужой человек со своим слотом не блокируется
    chat_c = '["telegram", "300", "777"]'
    claim_c = store.claim_proactive(chat_c, now=now, slot_id="person:8",
                                    slot_window_minutes=120)
    assert claim_c is not None

    # доставка первого чата пишет сообщение в ЕГО сессию
    assert store.mark_sending(claim_a, now=now)
    assert store.finish_proactive(claim_a, "привет от Кристины", now=now)
    rows = _rows(
        memory._get_connection(),
        "SELECT session_id FROM messages WHERE content = 'привет от Кристины'",
    )
    assert [r[0] for r in rows] == [chat_a]

    # слот всё ещё держится (окно кулдауна) — второй чат молчит
    later = now + timedelta(minutes=30)
    assert store.claim_proactive(chat_b, now=later, slot_id=slot, slot_window_minutes=120) is None
    # после окна слот освобождается
    after_window = now + timedelta(minutes=121)
    claim_b2 = store.claim_proactive(chat_b, now=after_window, slot_id=slot,
                                     slot_window_minutes=120)
    assert claim_b2 is not None


def test_purge_matching_rejects_unlisted_table(tmp_path):
    import pytest
    from persistent_memory import PersistentMemory

    mem = PersistentMemory(str(tmp_path / "guard.db"))
    conn = mem._get_connection()
    with pytest.raises(ValueError, match="not allowed"):
        mem._purge_matching(conn, "person_op_log", ["user_1"])
