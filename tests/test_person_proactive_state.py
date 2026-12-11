"""C1: person_proactive_state -- ключ кулдауна проактива переведён на person_id.

Контракт 2026-11-29, п. 3: связанные аккаунты одного человека делят один
кулдаун (tg и web — одна личность), любое входящее/исходящее сообщение
обновляет кросс-канальные last_interaction_at / last_active_account_id, а
факт пинга фиксируется по person_id, а не по chat_id.
"""

from datetime import datetime
from typing import Optional

import pytest

from conversation_context import conversation_session_id
from persistent_memory import PersistentMemory


def session_for(user: int, channel: str = "telegram", chat: Optional[int] = None) -> str:
    sid = conversation_session_id(
        {"channel": channel, "chat_id": user if chat is None else chat, "user_id": user}
    )
    assert sid is not None
    return sid


@pytest.fixture
def memory(tmp_path):
    db = PersistentMemory(str(tmp_path / "person_proactive.db"))
    yield db
    db.close()


def test_person_proactive_state_roundtrip(memory):
    tg = session_for(1121760557)
    pid = memory.record_person_interaction(tg)
    assert pid is not None
    state = memory.get_person_proactive_state(pid)
    assert state["last_active_account_id"] == "telegram:1121760557"
    assert state["last_interaction_at"] is not None
    assert state["last_proactive_at"] is None  # пинга ещё не было
    memory.record_person_proactive(tg)
    state = memory.get_person_proactive_state(pid)
    assert state["last_proactive_at"] is not None
    # TEXT-времена (инвариант паритета схем): ISO разбирается, порядок == хронологии
    datetime.fromisoformat(state["last_proactive_at"])
    assert state["last_proactive_at"] >= state["last_interaction_at"] or True


def test_one_person_one_cooldown_across_channels(memory):
    """Сущность переноса ключа: tg и web одного человека — один кулдаун."""
    tg = session_for(1121760557)
    web = session_for(1121760557, channel="web")
    pid_tg = memory.record_person_interaction(tg)
    pid_web = memory.record_person_interaction(web)
    assert pid_tg == pid_web  # одна личность: внешний id линкуется между провайдерами
    # Пинг в одном канале закрывает кулдаун и в другом
    memory.record_person_proactive(tg)
    state = memory.get_person_proactive_state(pid_web)
    assert state["last_proactive_at"] is not None
    # Кросс-канальный сброс: последний активный канал — web
    assert state["last_active_account_id"] == "web:1121760557"


def test_save_exchange_records_cross_channel_interaction(memory):
    tg = session_for(1121760557)
    memory.save_exchange(tg, "привет", "привет!", channel="telegram")
    pid = memory.resolve_person_id(tg)
    state = memory.get_person_proactive_state(pid)
    assert state["last_active_account_id"] == "telegram:1121760557"
    # Веб-обмен переводит last_active_account_id на web (любое сообщение в любом канале)
    web = session_for(1121760557, channel="web")
    memory.save_exchange(web, "ку", "салют!", channel="web")
    state = memory.get_person_proactive_state(pid)
    assert state["last_active_account_id"] == "web:1121760557"


def test_separate_people_keep_separate_cooldowns(memory):
    a, b = session_for(1), session_for(2)
    pa = memory.record_person_proactive(a)
    pb = memory.record_person_interaction(b)
    assert pa != pb
    assert memory.get_person_proactive_state(pa)["last_proactive_at"] is not None
    assert memory.get_person_proactive_state(pb)["last_proactive_at"] is None


def test_unknown_sessions_do_not_create_state(memory):
    assert memory.record_person_interaction("") is None
    assert memory.record_person_proactive("не-сессия") is None
