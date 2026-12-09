"""Care after the 2026-12-09 dialogue: repair, meaning-making, durable alarm, caring follow-up.

- «И что тебе меня не жалко. Вот так вот холодно» — a reproach aimed at Kristina: she
  owns her previous reply instead of defending herself.
- «зачем-то я ещё нужен этой Вселенной» — meaning-making after a near-death, not
  esotericism: she supports it instead of «без философии».
- The alarm survives a restart, and hours later she checks in on her own.
"""

import json
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import wakefulness
from agents.router import AgentRouter
from brain_integration import BrainBridge
from cognitive_appraisal import Appraisal, AppraisalValidationError
from emotional_core import EmotionalCore
from mood_engine import MoodEngine
from night_mode import night_mode
from wakefulness import AlarmStore, REPAIR_PROMPT

DAWN = datetime(2026, 12, 9, 6, 22, tzinfo=timezone.utc)  # 07:22 Stockholm, waking phase
NIGHT_TEXTS = night_mode.response_modifiers()


@pytest.fixture(autouse=True)
def state_db(tmp_path, monkeypatch):
    path = tmp_path / "kristina_state.db"
    monkeypatch.setenv("KRISTINA_STATE_DB", str(path))
    return path


# -- appraisal: reproach aimed at Kristina -------------------------------------------------


def _raw(**extra):
    base = {"reaction": "frustration", "intensity": 0.6, "source_quote": "тебе меня не жалко",
            "interest_action": "keep", "topic": "", "reflection": ""}
    base.update(extra)
    return json.dumps(base, ensure_ascii=False)


def test_about_me_is_parsed_and_optional():
    text = "И что тебе меня не жалко. Вот так вот холодно"
    assert Appraisal.parse(_raw(about_me=True), text).about_me is True
    assert Appraisal.parse(_raw(), text).about_me is False  # older outputs stay valid
    with pytest.raises(AppraisalValidationError):
        Appraisal.parse(_raw(about_me="yes"), text)


def test_appraisal_prompt_asks_for_about_me():
    import inspect

    import cognitive_appraisal
    assert "about_me" in inspect.getsource(cognitive_appraisal.assess_event)


# -- durable alarm and follow-up ---------------------------------------------------------


def test_alarm_survives_a_restart(state_db):
    AlarmStore(state_db).record("s1", DAWN, "чуть не утонул")
    fresh = AlarmStore(state_db)  # a new process after a deploy
    assert wakefulness.alarm_active("s1", DAWN + timedelta(minutes=30), alarming=False) is True
    assert fresh.last_alarm("s1") == DAWN


def test_follow_up_is_due_after_six_hours_and_only_once(state_db):
    store = AlarmStore(state_db)
    store.record("s1", DAWN, "чуть не утонул")
    assert store.due_followup("s1", DAWN + timedelta(hours=5), last_user_at=DAWN) is None
    due = store.due_followup("s1", DAWN + timedelta(hours=6, minutes=1), last_user_at=DAWN)
    assert due is not None and due["quote"] == "чуть не утонул"
    store.complete_followup("s1", DAWN + timedelta(hours=6, minutes=2))
    assert store.due_followup("s1", DAWN + timedelta(hours=7), last_user_at=DAWN) is None


def test_no_follow_up_mid_conversation_or_a_day_later(state_db):
    store = AlarmStore(state_db)
    store.record("s1", DAWN, "чуть не утонул")
    talking = DAWN + timedelta(hours=6, minutes=30)
    assert store.due_followup("s1", talking, last_user_at=talking - timedelta(minutes=10)) is None
    assert store.due_followup("s1", DAWN + timedelta(hours=25), last_user_at=DAWN) is None


# -- persona: repair and meaning ----------------------------------------------------------


@pytest.fixture
def say(persistent_memory, monkeypatch, tmp_path):
    import cognitive_appraisal
    import agents.kristina_persona as persona

    core = EmotionalCore(tmp_path / "emotions.db", clock=lambda: DAWN)
    bridge = BrainBridge(emotional=core, memory=persistent_memory)
    assess = AsyncMock()
    monkeypatch.setattr(cognitive_appraisal, "assess_event", assess)
    monkeypatch.setattr(persona, "get_brain_bridge", lambda: bridge)
    monkeypatch.setattr(persona, "mood_engine", MoodEngine(core))
    generate = AsyncMock(return_value="ответ")
    monkeypatch.setattr(persona, "ai", SimpleNamespace(generate=generate))
    sleep = AsyncMock()
    monkeypatch.setattr(persona, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.delenv("KRISTINA_BRAIN_BACKEND", raising=False)
    agent = persona.KristinaPersonaAgent()
    agent.use_brain_integration = True
    router = AgentRouter(memory=persistent_memory)
    router.register_agent(agent, is_default=True)
    seq = iter(range(1, 1000))

    async def run(text, appraisal):
        assess.return_value = appraisal
        await router.process(text, {"user_id": 7, "chat_id": 7, "channel": "telegram",
                                    "agent_id": "kristina", "event_id": f"telegram:{next(seq)}"})
        return generate.call_args.kwargs["prompt"], sleep.await_args.args[0]

    return run


async def test_reproach_is_answered_with_repair_not_defence(say):
    prompt, delay = await say(
        "И что тебе меня не жалко. Вот так вот холодно, что спать хочется",
        Appraisal("frustration", 0.6, "тебе меня не жалко", "keep", "", "", about_me=True),
    )
    assert REPAIR_PROMPT in prompt
    assert not any(text in prompt for text in NIGHT_TEXTS)
    assert "давай продолжим завтра" not in prompt
    assert delay <= 20


async def test_frustration_about_the_world_is_not_a_reproach(say):
    prompt, _ = await say(
        "Опять этот банк заблокировал карту, бесит",
        Appraisal("frustration", 0.6, "бесит", "keep", "", "", about_me=False),
    )
    assert REPAIR_PROMPT not in prompt


async def test_meaning_making_is_welcome(say):
    prompt, _ = await say(
        "зачем-то я еще нужен этой Вселенной",
        Appraisal("concern", 0.5, "нужен этой Вселенной", "keep", "", ""),
    )
    assert "Никакой эзотерики и искусственной философской глубины" not in prompt
    assert "осмысляет пережитое" in prompt


# -- the bot checks in hours later ---------------------------------------------------------


def _bot(monkeypatch, persistent_memory, tmp_path, *, reason, last_user_hours_ago=3):
    monkeypatch.setenv("KRISTINA_TELEGRAM_TOKEN", "12345:test-not-a-real-token")
    monkeypatch.delenv("KRISTINA_BRAIN_BACKEND", raising=False)
    import bot
    core = EmotionalCore(tmp_path / "emotions-bot.db")
    router = AgentRouter(memory=persistent_memory)
    monkeypatch.setattr(bot, "router", router)
    monkeypatch.setattr(bot, "emotional_core", core)
    monkeypatch.setattr(bot, "active_chat_ids", {1})
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(bot, "last_user_activity", {1: now - timedelta(hours=last_user_hours_ago)})
    monkeypatch.setattr(bot, "last_proactive", {})
    monkeypatch.setattr(bot, "recent_proactive", defaultdict(lambda: deque(maxlen=6)))
    monkeypatch.setattr(bot, "user_context", {})
    monkeypatch.setattr(bot, "next_proactive_opportunity", {1: now - timedelta(minutes=1)})
    monkeypatch.setattr(bot, "is_v4_physics_enabled", lambda: False)
    monkeypatch.setattr(bot, "decision_engine", SimpleNamespace(decide=lambda *a, **k: SimpleNamespace(
        action="none", intention=None, score=0.3, reason=reason)))
    chat = AsyncMock(return_value="Как ты после вчерашнего?")
    monkeypatch.setattr(bot, "ai", SimpleNamespace(chat=chat))
    session = bot.conversation_session_id({"channel": "telegram", "chat_id": 1, "user_id": 1})
    return bot, chat, session, now


async def test_she_checks_in_hours_after_the_scare(monkeypatch, persistent_memory, tmp_path, state_db):
    bot, chat, session, now = _bot(monkeypatch, persistent_memory, tmp_path, reason="impulse_too_weak")
    AlarmStore(state_db).record(session, now - timedelta(hours=7), "чуть не утонул")
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_awaited_once()
    assert "чуть не утонул" in str(chat.call_args)
    assert AlarmStore(state_db).due_followup(session, now + timedelta(minutes=1), last_user_at=None) is None


async def test_follow_up_respects_hard_limits(monkeypatch, persistent_memory, tmp_path, state_db):
    bot, _, session, now = _bot(monkeypatch, persistent_memory, tmp_path, reason="cooldown")
    AlarmStore(state_db).record(session, now - timedelta(hours=7), "чуть не утонул")
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_not_awaited()


async def test_no_follow_up_while_they_are_talking(monkeypatch, persistent_memory, tmp_path, state_db):
    bot, _, session, now = _bot(monkeypatch, persistent_memory, tmp_path, reason="impulse_too_weak",
                                last_user_hours_ago=0.1)
    AlarmStore(state_db).record(session, now - timedelta(hours=7), "чуть не утонул")
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_not_awaited()
