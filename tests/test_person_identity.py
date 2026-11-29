"""Person identity model: persons / accounts / session_persons.

Regression for the 2026-11-29 «Крис/Иван» incident: two telegram accounts
shared one memory block and their names/topics merged («Нет, Иван... Мы с
тобой два дня обсуждали хинкал» — хинкал был в чужом чате). Model and
rules: docs/memory-identity.md.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.router import AgentRouter
from conversation_context import conversation_session_id
from persistent_memory import PersistentMemory, parse_account


def conversation(user=1, chat=None):
    return {"user_id": user, "chat_id": user if chat is None else chat,
            "channel": "telegram", "agent_id": "kristina"}


def session_for(user=1, chat=None) -> str:
    sid = conversation_session_id(conversation(user, chat))
    assert sid is not None
    return sid


KRIS = 1121760557
IVAN = 1326334555


@pytest.fixture
def memory(tmp_path):
    db = PersistentMemory(str(tmp_path / "person_identity.db"))
    yield db
    db.close()


# ─── parse_account ───────────────────────────────────────────────

def test_parse_account_reads_user_slot_and_legacy():
    assert parse_account(session_for(7)) == ("telegram", "7")
    assert parse_account('["telegram", "-100500", "7"]') == ("telegram", "7")
    assert parse_account("user_1121760557") == ("web", "1121760557")
    assert parse_account(None) is None
    assert parse_account("") is None
    assert parse_account("garbage-xyz") is None
    assert parse_account('["telegram", "1", ""]') is None


# ─── persons / accounts ─────────────────────────────────────────

def test_same_numeric_id_across_providers_is_one_person(memory):
    memory.save_message("user_" + str(KRIS), "user", "привет из веба", channel="web")
    memory.save_exchange(session_for(KRIS), "Привет", "Здравствуй")
    conn = memory._get_connection()
    ids = {r[0] for r in conn.execute("SELECT person_id FROM session_persons").fetchall()}
    assert len(ids) == 1


def test_different_telegram_ids_are_different_people(memory):
    memory.save_exchange(session_for(KRIS), "Привет", "Здравствуй")
    memory.save_exchange(session_for(IVAN), "Иван из Томска на связи", "Добрый день")
    conn = memory._get_connection()
    ids = {r[0] for r in conn.execute("SELECT person_id FROM session_persons").fetchall()}
    assert len(ids) == 2


def test_resolve_person_id_is_idempotent(memory):
    a = memory.resolve_person_id(session_for(KRIS))
    b = memory.resolve_person_id(session_for(KRIS))
    c = memory.resolve_person_id("user_" + str(KRIS))
    assert a == b == c


def test_two_chats_of_one_person_share_one_person_id(memory):
    memory.save_exchange(session_for(KRIS, chat=10), "Привет", "Здравствуй")
    memory.save_exchange(session_for(KRIS, chat=20), "Снова привет", "И снова здравствуй")
    conn = memory._get_connection()
    ids = {r[0] for r in conn.execute("SELECT person_id FROM session_persons").fetchall()}
    assert len(ids) == 1


# ─── миграция существующих баз ───────────────────────────────────

def test_migration_backfills_existing_sessions(tmp_path):
    path = str(tmp_path / "legacy.db")
    db = PersistentMemory(path)
    db.save_message(session_for(KRIS), "user", "до миграции")
    db.save_message("user_" + str(KRIS), "user", "и веб-сессия тоже")
    conn = db._get_connection()
    conn.execute("DELETE FROM session_persons")
    conn.execute("DELETE FROM person_accounts")
    conn.execute("DELETE FROM persons")
    conn.commit()
    db.close()
    db2 = PersistentMemory(path)  # _init_db запускает _migrate_identity
    conn2 = db2._get_connection()
    assert conn2.execute("SELECT COUNT(*) FROM session_persons").fetchone()[0] == 2
    ids = {r[0] for r in conn2.execute("SELECT person_id FROM session_persons").fetchall()}
    assert len(ids) == 1
    db2.close()


# ─── регресс инцидента «Крис/Иван» ──────────────────────────────

def test_incident_kris_ivan_identity_separation(memory):
    kris_chat = session_for(KRIS)
    ivan_chat = session_for(IVAN)
    memory.save_exchange(ivan_chat, "Иван из Томска на связи", "Иван, добрый день")
    memory.save_exchange(ivan_chat, "И хинкал аварский", "Хинкал я вечно путаю")
    memory.save_exchange(ivan_chat, "Нет, я приехал сюда три месяца назад",
                         "Три месяца — это как раз когда город ещё пахнет")
    memory.save_exchange(kris_chat, "Привет, Кристи. Как погода?", "Привет 😄")
    memory.save_exchange(kris_chat, "Хочешь меня?", "Ого, с места в карьер 😄")

    shared = memory.get_shared_context(kris_chat)
    joined = " ".join(m["content"] for m in shared["messages"])
    assert "хинкал" not in joined
    assert "три месяца назад" not in joined
    assert "Иван из Томска" not in joined

    # межличностный lookup по имени продолжает работать
    hits = memory.search_cross_chat_speakers("Иван", kris_chat)
    assert any("Иван из Томска" in h["content"] for h in hits)


async def test_prompt_never_borrows_third_party_identity(monkeypatch, memory):
    """End-to-end: имя и темы чужого чата не попадают в промпт собеседника,
    гарды ТЕКУЩИЙ СОБЕСЕДНИК и «третьи лица» на месте."""
    import agents.kristina_persona as persona

    generate = AsyncMock(return_value="Принято.")
    monkeypatch.setattr(persona, "ai", SimpleNamespace(generate=generate))
    monkeypatch.setattr(persona, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    from emotional_core import EmotionalCore
    from mood_engine import MoodEngine
    core = EmotionalCore(clock=lambda: datetime(2026, 11, 29, 10, tzinfo=timezone.utc))
    monkeypatch.setattr(persona, "mood_engine", MoodEngine(core))
    bridge = SimpleNamespace(process_signal=AsyncMock(return_value={}))
    monkeypatch.setattr(persona, "get_brain_bridge", lambda: bridge)
    agent = persona.KristinaPersonaAgent()
    agent.use_brain_integration = True
    router = AgentRouter(memory=memory)
    router.register_agent(agent, is_default=True)

    memory.save_exchange(session_for(IVAN), "Иван из Томска на связи", "Иван, добрый день")
    memory.save_exchange(session_for(IVAN), "И хинкал аварский", "Хинкал я вечно путаю")
    memory.save_exchange(session_for(IVAN), "Нет, я приехал сюда три месяца назад",
                         "Три месяца — это как раз")

    await router.process("Привет, как погода?", conversation(KRIS))
    prompt = generate.call_args.kwargs["prompt"]
    assert "хинкал" not in prompt
    assert "Иван из Томска" not in prompt
    assert "три месяца назад" not in prompt
    assert "ТЕКУЩИЙ СОБЕСЕДНИК" in prompt
    assert "третьи лица" in prompt
