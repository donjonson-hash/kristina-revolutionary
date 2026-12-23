"""C2 · TTL-дистилляция (режим 1): person_semantic_digest + стирание сырья.

Инварианты спеки docs/ttl-two-mode-spec.md: I1 (дайджест до стирания),
I2 (лимит и без цитат), I3 (идентичность цела), I4 (сбой LLM ничего не
стирает), I7 (идемпотентность). Плюс I5-часть: wipe скоупа мозга.

Запуск из корня репозитория: python -m pytest tests/test_ttl_distiller.py
"""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from ai_client import AIClient, AIClientHTTPError
from brain_adapter import _scope_hash, _wipe_scope_sync
from conversation_context import conversation_session_id
from persistent_memory import PersistentMemory
from ttl_distiller import (
    DIGEST_MAX_CHARS,
    DISTILL_SYSTEM,
    MAX_DISTILL_ENTRIES,
    build_user_payload,
    clamp_digest,
    run_ttl_distillation,
)

OLD_TS = "2026-01-01T00:00:00+00:00"
FRESH_TS = "2030-01-01T00:00:00+00:00"
DIGEST = "Выжимка: собеседник любит утренний кофе. Граница: не беспокоить поздно вечером."


def session_for(user: int = 1121760557) -> str:
    conv = {"user_id": user, "chat_id": user, "channel": "telegram", "agent_id": "kristina"}
    sid = conversation_session_id(conv)
    assert sid is not None
    return sid


@pytest.fixture
def memory(tmp_path):
    db = PersistentMemory(str(tmp_path / "ttl.db"))
    yield db
    db.close()


class FakeLLM:
    def __init__(self, reply: "str | Exception" = DIGEST) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def seed(memory, sid: str, text: str, ts: str, *, table: str = "messages") -> None:
    conn = memory._get_connection()
    with conn:
        conn.execute(
            f"INSERT INTO {table} (session_id, role, content, timestamp) VALUES (?, 'user', ?, ?)",
            (sid, text, ts),
        )
    memory.resolve_person_id(sid)


def count_rows(memory, table: str) -> int:
    conn = memory._get_connection()
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def op_count(memory) -> int:
    conn = memory._get_connection()
    return conn.execute("SELECT COUNT(*) FROM person_op_log").fetchone()[0]


# ─── I2: лимит и форма выжимки ───────────────────────────────────

def test_clamp_digest_enforces_limit_and_prompt_forbids_quotes():
    long_text = "Очень длинное предложение про кофе и границы общения. " * 100
    clamped = clamp_digest(long_text)
    assert len(clamped) <= DIGEST_MAX_CHARS
    assert clamped.endswith(".")  # обрезка по границе предложения
    assert clamp_digest("  Много   пробелов.  ") == "Много пробелов."
    assert "дословных цитат" in DISTILL_SYSTEM
    payload = build_user_payload("прежняя выжимка", [("2026-01-01", "user", "текст " * 200)])
    assert "прежняя выжимка" in payload and "текст" in payload
    assert len(payload.splitlines()) <= 2 + 200  # лимит записей держится


# ─── I1/I3: выжимка до стирания, идентичность цела ───────────────

async def test_distill_merges_digest_erases_raw_and_keeps_identity(memory):
    sid = session_for()
    seed(memory, sid, "старая реплика про кофе", OLD_TS)
    seed(memory, sid, "ещё старая реплика про вечер", OLD_TS)
    seed(memory, sid, "архивная реплика", OLD_TS, table="messages_archive")
    seed(memory, sid, "свежая реплика", FRESH_TS)
    memory.update_person_digest(1, "Прежняя выжимка: любит кофе.")
    person_id = memory.resolve_person_id(sid)

    llm = FakeLLM()
    report = await run_ttl_distillation(memory, llm.complete, days=30)

    assert report == {"persons": 1, "distilled": 1, "erased": 3, "failed": 0}
    # выжимка записана и merge со старой виден в запросе
    assert memory.get_person_digest(person_id) == DIGEST
    assert "Прежняя выжимка: любит кофе." in llm.calls[0][1]
    assert "старая реплика про кофе" in llm.calls[0][1]
    # сырьё стёрто из обоих мест, свежее цело
    conn = memory._get_connection()
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    assert count_rows(memory, "messages_archive") == 0
    # I3: person_id / линки / профиль целы
    assert conn.execute("SELECT COUNT(*) FROM persons WHERE person_id = ?", (person_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM person_accounts WHERE person_id = ?", (person_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM session_persons WHERE person_id = ?", (person_id,)).fetchone()[0] == 1


# ─── I4/I1: сбои не стирают сырьё ────────────────────────────────

async def test_llm_failure_keeps_raw_logs(memory):
    sid = session_for()
    seed(memory, sid, "старая реплика", OLD_TS)
    report = await run_ttl_distillation(memory, FakeLLM(RuntimeError("llm down")).complete, days=30)
    assert report["failed"] == 1 and report["erased"] == 0
    assert count_rows(memory, "messages") == 1
    assert memory.person_digest(sid) == ""


async def test_provider_error_at_startup_keeps_raw_logs_and_old_digest(memory, monkeypatch):
    """2026-12-23: a 402 became the phrase "что-то с интернетом", saved as the digest."""
    import bot

    sid = session_for()
    seed(memory, sid, "старая реплика", OLD_TS)
    memory.update_person_digest(memory.resolve_person_id(sid), DIGEST)

    async def insufficient_balance(self, messages, **kwargs):
        raise AIClientHTTPError(402, "Insufficient Balance")

    monkeypatch.setattr(AIClient, "chat_strict", insufficient_balance)
    monkeypatch.setattr(bot, "ai", AIClient(), raising=False)
    monkeypatch.setattr(bot, "router", SimpleNamespace(memory=memory), raising=False)
    monkeypatch.setenv("KRISTINA_TTL_DISTILL", "1")
    monkeypatch.setenv("KRISTINA_MEMORY_TTL_DAYS", "30")
    before = asyncio.all_tasks()
    await bot._post_init(None)
    await asyncio.gather(*(asyncio.all_tasks() - before))

    assert memory.person_digest(sid) == DIGEST
    assert count_rows(memory, "messages") == 1


async def test_everything_erased_was_distilled_first(memory):
    sid = session_for()
    total = MAX_DISTILL_ENTRIES * 2 + 1
    for i in range(total):
        seed(memory, sid, f"реплика-{i:04d}", f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00")
    llm = FakeLLM()
    report = await run_ttl_distillation(memory, llm.complete, days=30)
    assert report == {"persons": 1, "distilled": 1, "erased": total, "failed": 0}
    sent = "".join(user for _, user in llm.calls)
    assert all(sent.count(f"реплика-{i:04d}") == 1 for i in range(total))
    # Каждая следующая часть дополняет выжимку предыдущей.
    assert len(llm.calls) == 3 and all(DIGEST in user for _, user in llm.calls[1:])


async def test_failure_in_a_later_part_keeps_everything(memory):
    sid = session_for()
    for i in range(MAX_DISTILL_ENTRIES + 1):
        seed(memory, sid, f"реплика {i}", OLD_TS)
    calls = []

    async def complete(system, user):
        calls.append(user)
        if len(calls) == 2:
            raise RuntimeError("llm down")
        return DIGEST

    report = await run_ttl_distillation(memory, complete, days=30)
    assert len(calls) == 2 and report["failed"] == 1 and report["erased"] == 0
    assert count_rows(memory, "messages") == MAX_DISTILL_ENTRIES + 1
    assert memory.person_digest(sid) == ""


async def test_digest_write_failure_keeps_raw_logs(memory, monkeypatch):
    sid = session_for()
    seed(memory, sid, "старая реплика", OLD_TS)

    def boom(person_id, digest):
        raise OSError("disk full")

    monkeypatch.setattr(memory, "update_person_digest", boom)
    report = await run_ttl_distillation(memory, FakeLLM().complete, days=30)
    # I1: сбой записи выжимки -> 0 стёртых строк
    assert report["failed"] == 1 and report["erased"] == 0
    assert count_rows(memory, "messages") == 1


# ─── I7: идемпотентность ─────────────────────────────────────────

async def test_second_run_without_expired_raw_is_a_noop(memory):
    sid = session_for()
    seed(memory, sid, "старая реплика", OLD_TS)
    await run_ttl_distillation(memory, FakeLLM().complete, days=30)
    ops_before = op_count(memory)

    llm = FakeLLM("Не должна вызываться")
    report = await run_ttl_distillation(memory, llm.complete, days=30)
    assert report == {"persons": 0, "distilled": 0, "erased": 0, "failed": 0}
    assert llm.calls == []  # без сырья LLM не трогается
    assert op_count(memory) == ops_before  # повторно op не пишется
    assert memory.person_digest(sid) == DIGEST  # выжимка прежняя


# ─── I5: wipe скоупа мозга person:{id} ───────────────────────────

def test_wipe_scope_sync_erases_person_scope_and_keeps_soma(tmp_path):
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE brain_emotional_state (scope_id TEXT PRIMARY KEY, payload TEXT)")
    con.execute("CREATE TABLE emotional_message_events (session_sha256 TEXT, event_id TEXT)")
    con.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute("INSERT INTO brain_emotional_state VALUES ('person:1', 'a')")
    con.execute("INSERT INTO brain_emotional_state VALUES ('person:2', 'b')")
    con.execute("INSERT INTO brain_emotional_state VALUES ('kristina:core', 'soma')")
    con.execute("INSERT INTO emotional_message_events VALUES (?, 'e1')", (_scope_hash("person:1"),))
    con.execute("INSERT INTO emotional_message_events VALUES (?, 'e2')", (_scope_hash("person:2"),))
    con.execute("INSERT INTO unrelated VALUES (1, 'kept')")
    con.commit()
    con.close()

    deleted = _wipe_scope_sync(db, "person:1")
    assert deleted == {"brain_emotional_state": 1, "emotional_message_events": 1}

    con = sqlite3.connect(db)
    scopes = {r[0] for r in con.execute("SELECT scope_id FROM brain_emotional_state")}
    events = con.execute("SELECT COUNT(*) FROM emotional_message_events").fetchone()[0]
    unrelated = con.execute("SELECT COUNT(*) FROM unrelated").fetchone()[0]
    con.close()
    assert scopes == {"person:2", "kristina:core"}  # сома и чужой person целы
    assert events == 1 and unrelated == 1