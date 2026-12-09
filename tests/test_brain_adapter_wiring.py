"""Persona and heartbeat honour KRISTINA_BRAIN_BACKEND (legacy / shadow / engine)."""

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.router import AgentRouter
from brain_adapter import DecisionView, TurnView
from brain_integration import BrainBridge
from cognitive_appraisal import Appraisal
from emotional_core import EmotionalCore
from mood_engine import MoodEngine

DAY = datetime(2026, 9, 12, 12, tzinfo=timezone.utc)
MESSAGE = "спасибо тебе"
APPRAISAL = Appraisal("warmth", 0.7, "спасибо", "keep", "", "")
ENGINE_STATE = {"energy": 0.123, "happiness": 0.5, "curiosity": 0.5, "anxiety": 0.2,
                "loneliness": 0.3, "creativity": 0.5, "irritation": 0.1}


class FakeBrain:
    def __init__(self, *, turn=True, decision=None):
        self.turn = turn
        self.decision = decision
        self.calls = []

    async def process_message(self, **kw):
        self.calls.append(("process_message", kw))
        if not self.turn:
            return None
        emotion = {"state": dict(ENGINE_STATE), "is_night": False, "updated_at": DAY.isoformat(), "mood": "calm"}
        return TurnView(event_applied=True, emotion=emotion, raw={})

    async def record_emotion_shadow(self, **kw):
        self.calls.append(("record_emotion_shadow", kw))

    async def decide(self, **kw):
        self.calls.append(("decide", kw))
        return self.decision

    async def record_decision_shadow(self, **kw):
        self.calls.append(("record_decision_shadow", kw))

    async def record_delivery(self, **kw):
        self.calls.append(("record_delivery", kw))
        return {"proactive_count_24h": 1}

    def names(self):
        return [c[0] for c in self.calls]


_SEQ = iter(range(1, 10_000))


def conversation():
    # Telegram turns carry event_id = "telegram:{message_id}" (conversation_context.py)
    return {"user_id": 1, "chat_id": 1, "channel": "telegram", "agent_id": "kristina",
            "event_id": f"telegram:{next(_SEQ)}"}


@pytest.fixture
def pipeline(persistent_memory, monkeypatch, tmp_path):
    import cognitive_appraisal
    import agents.kristina_persona as persona
    core = EmotionalCore(tmp_path / "emotions.db", clock=lambda: DAY)
    bridge = BrainBridge(emotional=core, memory=persistent_memory)
    monkeypatch.setattr(cognitive_appraisal, "assess_event", AsyncMock(return_value=APPRAISAL))
    monkeypatch.setattr(persona, "get_brain_bridge", lambda: bridge)
    monkeypatch.setattr(persona, "mood_engine", MoodEngine(core))
    generate = AsyncMock(return_value="Спасибо тебе.")
    monkeypatch.setattr(persona, "ai", SimpleNamespace(generate=generate))
    monkeypatch.setattr(persona, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    agent = persona.KristinaPersonaAgent()
    agent.use_brain_integration = True
    router = AgentRouter(memory=persistent_memory)
    router.register_agent(agent, is_default=True)
    return SimpleNamespace(router=router, core=core, generate=generate, persona=persona, memory=persistent_memory)


def _use(monkeypatch, pipeline, backend, brain):
    monkeypatch.setenv("KRISTINA_BRAIN_BACKEND", backend)
    monkeypatch.setattr(pipeline.persona, "get_kristina_brain", lambda: brain)


async def test_legacy_backend_never_touches_the_engine(pipeline, monkeypatch):
    brain = FakeBrain()
    _use(monkeypatch, pipeline, "legacy", brain)
    await pipeline.router.process(MESSAGE, conversation())
    assert brain.calls == []
    assert "0.123" not in pipeline.generate.call_args.kwargs["prompt"]


async def test_shadow_feeds_the_engine_but_replies_from_the_old_brain(pipeline, monkeypatch):
    brain = FakeBrain()
    _use(monkeypatch, pipeline, "shadow", brain)
    await pipeline.router.process(MESSAGE, conversation())
    assert brain.names() == ["process_message", "record_emotion_shadow"]
    kw = brain.calls[0][1]
    assert kw["person_scope"].startswith("person:") and kw["appraisal"] is not None
    assert "0.123" not in pipeline.generate.call_args.kwargs["prompt"]
    assert brain.calls[1][1]["engine_state"]["energy"] == 0.123


async def test_engine_backend_replies_from_the_engine_emotion(pipeline, monkeypatch):
    brain = FakeBrain()
    _use(monkeypatch, pipeline, "engine", brain)
    await pipeline.router.process(MESSAGE, conversation())
    assert brain.names() == ["process_message"]
    assert "0.123" in pipeline.generate.call_args.kwargs["prompt"]


async def test_engine_failure_falls_back_to_the_old_brain(pipeline, monkeypatch):
    brain = FakeBrain(turn=False)
    _use(monkeypatch, pipeline, "engine", brain)
    reply = await pipeline.router.process(MESSAGE, conversation())
    assert reply is not None
    assert "0.123" not in pipeline.generate.call_args.kwargs["prompt"]


# -- heartbeat ----------------------------------------------------------------------------


def _bot(monkeypatch, pipeline, backend, brain, legacy_action):
    monkeypatch.setenv("KRISTINA_TELEGRAM_TOKEN", "12345:test-not-a-real-token")
    monkeypatch.setenv("KRISTINA_BRAIN_BACKEND", backend)
    import bot
    import brain_adapter
    monkeypatch.setattr(brain_adapter, "get_kristina_brain", lambda: brain)
    monkeypatch.setattr(bot, "router", pipeline.router)
    monkeypatch.setattr(bot, "emotional_core", pipeline.core)
    monkeypatch.setattr(bot, "active_chat_ids", {1})
    monkeypatch.setattr(bot, "last_user_activity", {})
    monkeypatch.setattr(bot, "last_proactive", {})
    monkeypatch.setattr(bot, "recent_proactive", defaultdict(lambda: deque(maxlen=6)))
    monkeypatch.setattr(bot, "user_context", {})
    monkeypatch.setattr(bot, "next_proactive_opportunity", {1: datetime.now(timezone.utc) - timedelta(minutes=1)})
    monkeypatch.setattr(bot, "is_v4_physics_enabled", lambda: False)
    monkeypatch.setattr(bot, "decision_engine", SimpleNamespace(decide=lambda *a, **k: SimpleNamespace(
        action=legacy_action, intention="share" if legacy_action == "message" else None, score=0.9, reason="legacy")))
    chat = AsyncMock(return_value="Вернулась к своей мысли.")
    monkeypatch.setattr(bot, "ai", SimpleNamespace(chat=chat))
    return bot, chat


def _engine_decision(action):
    return DecisionView(action=action, intention="talk" if action == "message" else None, score=0.8,
                        reason="engine", emotion={"state": dict(ENGINE_STATE), "is_night": False,
                                                  "updated_at": DAY.isoformat()})


async def test_shadow_heartbeat_records_and_keeps_the_legacy_decision(pipeline, monkeypatch):
    brain = FakeBrain(decision=_engine_decision("message"))
    bot, _ = _bot(monkeypatch, pipeline, "shadow", brain, legacy_action="none")
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    assert brain.names() == ["decide", "record_decision_shadow"]
    rec = brain.calls[1][1]
    assert rec["legacy"].action == "none" and rec["engine"].action == "message"
    delivery.bot.send_message.assert_not_awaited()


async def test_engine_heartbeat_decides_and_commits_after_delivery(pipeline, monkeypatch):
    brain = FakeBrain(decision=_engine_decision("message"))
    bot, chat = _bot(monkeypatch, pipeline, "engine", brain, legacy_action="none")
    await pipeline.router.process("Привет", conversation())
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_awaited_once()
    assert brain.names()[-2:] == ["decide", "record_delivery"]
    assert brain.calls[-1][1]["intention"] == "talk"
    assert "Энергия: 0.12;" in str(chat.call_args)  # the message is written from the engine's emotion


async def test_engine_silence_sends_nothing(pipeline, monkeypatch):
    brain = FakeBrain(decision=_engine_decision("none"))
    bot, _ = _bot(monkeypatch, pipeline, "engine", brain, legacy_action="message")
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_not_awaited()
    assert "record_delivery" not in brain.names()


async def test_shadow_records_the_legacy_delivery_in_the_engine(pipeline, monkeypatch):
    """The old brain sent: the engine must know (cooldown, daily cap, reply outcome)."""
    brain = FakeBrain(decision=_engine_decision("none"))
    bot, _ = _bot(monkeypatch, pipeline, "shadow", brain, legacy_action="message")
    await pipeline.router.process("Привет", conversation())
    delivery = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.autonomous_proactive_tick(delivery)
    delivery.bot.send_message.assert_awaited_once()
    assert brain.names()[-3:] == ["decide", "record_decision_shadow", "record_delivery"]
    assert brain.calls[-1][1]["intention"] == "share"  # the legacy intention that was delivered
