"""PersistentMemory and store modules over PostgreSQL (integration smoke).

The same app-level SQL paths run on the PGSyncFacade adapter: upserts,
BEGIN IMMEDIATE blocks, RETURNING/lastrowid, PRAGMA shim, dict(row) reads.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_support import require_dsn, reset_schema  # noqa: E402


@pytest.fixture
def pg_memory(pg_dsn_env):
    from persistent_memory import PersistentMemory
    memory = PersistentMemory(db_path="ignored-for-pg")
    yield memory
    memory.close()


@pytest.fixture
def pg_dsn_env(monkeypatch):
    dsn = require_dsn()
    reset_schema(dsn)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", dsn)
    return dsn


def test_save_exchange_roundtrip_and_replay(pg_memory):
    session = '["telegram", "200", "601"]'
    receipt = pg_memory.save_exchange(session, "привет", "здравствуй!",
                                      channel="telegram", event_id="evt-1")
    assert receipt["user_message_id"] and receipt["assistant_message_id"]
    recent = pg_memory.get_recent_messages(session, limit=5)
    assert [m["role"] for m in recent] == ["user", "assistant"]
    assert recent[0]["content"] == "привет"
    # реплей того же event_id не плодит новые строки
    replay = pg_memory.get_exchange(session, "evt-1", "привет")
    assert replay["response"] == "здравствуй!"
    assert pg_memory.get_stats()["total_messages"] == 2


def test_person_resolution_is_idempotent(pg_memory):
    session = '["telegram", "200", "602"]'
    first = pg_memory.resolve_person_id(session)
    second = pg_memory.resolve_person_id(session)
    assert first == second and first is not None
    anon = pg_memory.resolve_person_id("unparseable")
    assert anon is None


def test_expired_raw_by_person_sees_dict_rows_on_pg(pg_memory):
    """C2: dict-подобные строки PG-фасада не должны терять сырьё (замерено 2026-12-13)."""
    session = '["telegram", "200", "603"]'
    pg_memory.save_exchange(session, "старая реплика", "ответ", channel="telegram")
    pg_memory.resolve_person_id(session)
    conn = pg_memory._get_connection()
    conn.execute("UPDATE messages SET timestamp = '2026-01-01T00:00:00+00:00'")
    person_id = pg_memory.resolve_person_id(session)

    batches = pg_memory.expired_raw_by_person(30)
    assert person_id in batches  # на PG-фасаде строки не должны отсеваться
    assert len(batches[person_id]["entries"]) == 2

    pg_memory.update_person_digest(person_id, "Выжимка.")
    assert pg_memory.get_person_digest(person_id) == "Выжимка."
    erased = pg_memory.erase_expired_raw(
        person_id, batches[person_id]["sessions"], batches[person_id]["cutoff"])
    assert erased == 2
    assert pg_memory.get_stats()["total_messages"] == 0


def test_known_people_and_forget(pg_memory):
    a = '["telegram", "200", "603"]'
    b = '["telegram", "200", "604"]'
    pg_memory.save_exchange(a, "меня зовут Иван", "привет, Иван", channel="telegram")
    pg_memory.save_exchange(b, "меня зовут Ольга", "привет, Ольга", channel="telegram")
    people = pg_memory.known_people(exclude_session_id=a)
    labels = {p["label"] for p in people}
    assert "Иван" not in labels and "Ольга" in labels
    result = pg_memory.forget_person(b, confirmed=True)
    assert result["status"] == "forgotten"
    assert result["deleted"]["messages"] == 2


def test_dialogue_claims_lifecycle(pg_memory):
    from dialogue_state import DialogueStore
    store = DialogueStore(pg_memory)
    session = '["telegram", "200", "605"]'
    pg_memory.save_exchange(session, "тест", "ответ", channel="telegram")
    token = store.claim_proactive(session, now=datetime(2026, 11, 30, 12, tzinfo=timezone.utc))
    assert token
    assert store.mark_sending(token, now=datetime(2026, 11, 30, 12, tzinfo=timezone.utc))
    assert store.finish_proactive(token, "доброе утро!",
                                  now=datetime(2026, 11, 30, 12, 1, tzinfo=timezone.utc))
    assert pg_memory.get_recent_messages(session, limit=1)[0]["content"] == "доброе утро!"


def test_telegram_preferences_upsert(pg_memory):
    from telegram_runtime import TelegramRuntimeStore
    telegram = TelegramRuntimeStore(pg_memory)
    telegram.set_tts(606, True)
    telegram.set_tts(606, False)
    now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    chat = telegram.touch_private(606, now=now, first_due=now + timedelta(hours=2))
    assert chat["chat_id"] == 606
    # повторный touch не двигает last_user_at назад
    chat2 = telegram.touch_private(606, now=now + timedelta(hours=3),
                                   first_due=now + timedelta(hours=5))
    assert chat2["last_user_at"] == now + timedelta(hours=3)
    restored = telegram.restore(now + timedelta(hours=6), lambda: 60)
    assert restored["users"][606] is False


def _seed_completed_intention(memory, session, intention_id="itest-1"):
    from datetime import datetime, timezone
    now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    memory.save_exchange(session, "сохрани интерес", "запомню", channel="telegram")
    conn = memory._get_connection()
    row = conn.execute("SELECT id FROM messages WHERE session_id = ? AND role = 'user'",
                       (session,)).fetchone()
    conn.execute(
        "INSERT INTO agent_intentions (id, session_id, source_message_id,"
        " research_source_message_id, status, created_at, due_at, updated_at)"
        " VALUES (?, ?, ?, 0, 'completed', ?, ?, ?)",
        (intention_id, session, row[0], now.isoformat(), now.isoformat(),
         now.isoformat()))
    conn.commit()
    return intention_id


def test_pending_emotion_both_branches(pg_memory):
    """42P18-регресс: оба ветвления pending_emotion живы на PG (ревью #106)."""
    from intention_cycle import IntentionStore
    identifier = _seed_completed_intention(pg_memory, '["telegram", "200", "608"]')
    store = IntentionStore(pg_memory)
    found = store.pending_emotion()
    assert found is not None and found["id"] == identifier
    found2 = store.pending_emotion(identifier)
    assert found2 is not None and found2["id"] == identifier
    assert store.pending_emotion("no-such-id") is None


def test_pending_emotion_sqlite_twin(tmp_path):
    """Тот же контракт на SQLite: ветвление не должно зависеть от бэкенда."""
    from intention_cycle import IntentionStore
    from persistent_memory import PersistentMemory
    memory = PersistentMemory(db_path=str(tmp_path / "memory.db"))
    try:
        identifier = _seed_completed_intention(memory, '["telegram", "200", "609"]')
        store = IntentionStore(memory)
        assert (store.pending_emotion() or {})["id"] == identifier
        assert (store.pending_emotion(identifier) or {})["id"] == identifier
        assert store.pending_emotion("no-such-id") is None
    finally:
        memory.close()


def test_intention_claim_and_work_budget(pg_memory):
    from intention_cycle import IntentionStore
    now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    old = now - timedelta(hours=7)
    session = '["telegram", "200", "607"]'
    pg_memory.save_exchange(session, "интересуюсь реками", "запомню", channel="telegram")
    conn = pg_memory._get_connection()
    row = conn.execute("SELECT id FROM messages WHERE session_id = ? AND role = 'user'",
                       (session,)).fetchone()
    conn.execute(
        "INSERT INTO cognitive_interests (session_id, topic, reflection, source_quote,"
        " source_message_id, updated_at) VALUES (?, 'реки', 'гость спрашивает',"
        " 'интересуюсь реками', ?, ?)",
        (session, row[0], now.isoformat()))
    # бюджет старый: окно PLANNING_INTERVAL пройдено, планирование разрешено
    conn.execute("INSERT INTO agent_work_budget (id, last_started) VALUES (1, ?)"
                 " ON CONFLICT (id) DO UPDATE SET last_started = excluded.last_started",
                 (old.isoformat(),))
    conn.commit()
    store = IntentionStore(pg_memory)
    store.claim(now)
    active = conn.execute(
        "SELECT COUNT(*) FROM agent_intentions WHERE status = 'planning'").fetchone()[0]
    assert active == 1
    # апсерт бюджета работает на обоих бэкендах
    conn.execute("INSERT INTO agent_work_budget (id, last_started) VALUES (1, ?)"
                 " ON CONFLICT (id) DO UPDATE SET last_started = excluded.last_started",
                 (now.isoformat(),))
    conn.commit()
    store.maintain(now)
