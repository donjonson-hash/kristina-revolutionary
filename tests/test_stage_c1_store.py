"""Stage C1 tests (kristina-revolutionary): 16/16 store tables on live PG16.

- creative_diary: CRUD + published_at update через общий стор;
- telegram_proactive_history: upsert/чтение через общий стор;
- person_op_log: чтение пустой/заполненной таблицы через
  PostgresIdentityGraphReader из kristina-brain-core v1.5.2 — 0 WARNING.
"""

from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pg_support import require_dsn, reset_schema  # noqa: E402


@pytest.fixture
def pg_memory(monkeypatch, tmp_path):
    """PersistentMemory на живом PG16 (через KRISTINA_DATABASE_URL)."""
    dsn = require_dsn()
    reset_schema(dsn)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", dsn)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from persistent_memory import PersistentMemory
    return PersistentMemory(db_path=str(tmp_path / "unused-sqlite.db"))


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


# ─── creative_diary на живом PG16 ───────────────────────────────────────


def test_creative_diary_crud_and_publish_on_pg(pg_memory):
    from creative_life import CreativeDiary

    diary = CreativeDiary(pg_memory)
    first = diary.record(
        created_at=NOW,
        theme="утро и кофе",
        thought="Первая запись дневника на PostgreSQL.",
        emotional_state={"mood_description": "спокойно", "state": {"creativity": 0.6}},
    )
    second = diary.record(
        created_at=NOW.replace(hour=13),
        theme="вечер и вода",
        thought="Вторая запись дневника на PostgreSQL.",
        emotional_state={"mood_description": "тепло", "state": {"creativity": 0.5}},
    )
    assert second > first  # BIGSERIAL продолжается, не переиспользует id

    rows = diary.recent(limit=10)
    assert [r["id"] for r in rows] == [second, first]  # ORDER BY id DESC
    assert rows[1]["theme"] == "утро и кофе"
    assert '"creativity": 0.6' in rows[1]["state_json"]
    assert rows[1]["published_at"] is None
    assert diary.last_created_at() == NOW.replace(hour=13)

    # published_at: первая публикация проходит, повторная — нет (IS NULL guard)
    assert diary.mark_published(first, at=NOW.replace(hour=18), target="telegram_channel")
    assert not diary.mark_published(first, at=NOW.replace(hour=19), target="telegram_channel")
    published = next(r for r in diary.recent() if r["id"] == first)
    assert published["published_at"] == NOW.replace(hour=18).isoformat()
    assert published["publish_target"] == "telegram_channel"

    # SEQUENCE выровнен: вставка после миграции получает MAX+1
    third = diary.record(
        created_at=NOW.replace(hour=20),
        theme="ночь",
        thought="Третья запись проверяет SEQUENCE.",
        emotional_state={"state": {}},
    )
    assert third == second + 1


# ─── telegram_proactive_history на живом PG16 ───────────────────────────


def test_telegram_proactive_history_upsert_on_pg(pg_memory):
    from brain_core_runtime import load_proactive_history, save_proactive_delivery

    save_proactive_delivery(pg_memory, 501, NOW, ["первое сообщение"])
    save_proactive_delivery(
        pg_memory,
        501,
        NOW.replace(minute=30),
        ["обновлённое сообщение", "ещё одно"],
    )
    save_proactive_delivery(pg_memory, 502, NOW, ["другой чат"])

    history = load_proactive_history(pg_memory)
    assert set(history) == {501, 502}
    # апсерт по chat_id: последняя запись побеждает, старая не дублируется
    assert history[501]["last_proactive"] == NOW.replace(minute=30)
    assert list(history[501]["recent"]) == ["обновлённое сообщение", "ещё одно"]
    assert list(history[502]["recent"]) == ["другой чат"]

    # повторное чтение после пересоздания объекта — данные в сторе, не в RAM
    history2 = load_proactive_history(pg_memory)
    assert history2[501]["last_proactive"] == NOW.replace(minute=30)


# ─── person_op_log: контракт IdentityGraphReader без WARNING ────────────


def test_person_op_log_reader_contract_without_warnings(pg_memory, caplog):
    import logging

    from kristina_brain.identity_graph import PostgresIdentityGraphReader

    dsn = require_dsn()
    caplog.set_level(logging.WARNING, logger="kristina_brain.identity_graph")

    # 1) пустая таблица: нули, без единого WARNING (нет UndefinedTable)
    reader = PostgresIdentityGraphReader(dsn)
    try:
        counters = reader.public_counters()
        assert counters == {
            "total_persons": 0,
            "linked_accounts_count": 0,
            "active_persons_24h": 0,
            "ttl_compactions_count": 0,
        }
        assert reader.operator_snapshot() == {"persons": [], "op_log": []}
    finally:
        reader.close()
    assert [r for r in caplog.records if r.name == "kristina_brain.identity_graph"] == []

    # 2) заполненная таблица: счётчики и журнал читаются, всё ещё без WARNING
    conn = pg_memory._get_connection()
    with conn:
        conn.execute(
            "INSERT INTO persons (person_id, display_name, created_at)"
            " VALUES (1, 'Крис', '2026-11-30 10:00:00')"
        )
        conn.execute(
            "INSERT INTO person_accounts (provider, external_id, person_id, created_at)"
            " VALUES ('telegram', '1121760557', 1, '2026-11-30 10:00:00')"
        )
        conn.execute(
            "INSERT INTO person_op_log (person_id, op, created_at)"
            " VALUES (1, 'link', '2026-11-30 10:05:00')"
        )
        conn.execute(
            "INSERT INTO person_op_log (person_id, op, created_at)"
            " VALUES (1, 'ttl_compact', '2026-11-30 11:00:00')"
        )

    reader = PostgresIdentityGraphReader(dsn)
    try:
        counters = reader.public_counters()
        assert counters["total_persons"] == 1
        assert counters["ttl_compactions_count"] == 1
        snap = reader.operator_snapshot()
        assert [o["op"] for o in snap["op_log"]] == ["ttl_compact", "link"]  # ORDER BY id DESC
        assert snap["op_log"][0]["person_id"] == 1
        assert snap["persons"][0]["display_name"] == "Крис"
    finally:
        reader.close()
    assert [r for r in caplog.records if r.name == "kristina_brain.identity_graph"] == []
