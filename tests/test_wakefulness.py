"""Alarming news wakes Kristina up; early morning is waking, not bedtime.

Regression for the 2026-12-09 dialogue: at 06:5x Stockholm a friend wrote he had
nearly drowned, and the night modifier made her answer "без философии. Спокойной
ночи." A person woken by such news is fully awake and stays in the conversation.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import wakefulness
from agents.router import AgentRouter
from brain_integration import BrainBridge
from cognitive_appraisal import Appraisal
from emotional_core import EmotionalCore
from mood_engine import MoodEngine
from night_mode import night_mode
from wakefulness import ALARM_PROMPT, MORNING_MODIFIERS, is_alarming, night_phase

# 2026-12-09 05:52 UTC = 06:52 Europe/Stockholm, inside the legacy night window (23-08)
MORNING = datetime(2026, 12, 9, 5, 52, tzinfo=timezone.utc)
DEEP_NIGHT = datetime(2026, 12, 9, 0, 30, tzinfo=timezone.utc)  # 01:30 Stockholm
DROWNING = "Ты представляешь я сегодня чуть не утонул, меня спасли спасатели"
NIGHT_TEXTS = night_mode.response_modifiers()


def _stockholm(utc: datetime) -> datetime:
    from zoneinfo import ZoneInfo
    return utc.astimezone(ZoneInfo("Europe/Stockholm"))


# -- pure rules ---------------------------------------------------------------------------


@pytest.mark.parametrize(("utc", "phase"), [
    (DEEP_NIGHT, "falling_asleep"),
    (datetime(2026, 12, 8, 22, 30, tzinfo=timezone.utc), "falling_asleep"),  # 23:30
    (MORNING, "waking"),
    (datetime(2026, 12, 9, 4, 0, tzinfo=timezone.utc), "waking"),  # 05:00
    (datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc), None),  # noon
])
def test_night_phase(utc, phase):
    assert night_phase(_stockholm(utc)) == phase


@pytest.mark.parametrize(("reaction", "intensity", "alarm"), [
    ("concern", 0.85, True),
    ("frustration", 0.7, True),
    ("concern", 0.5, False),
    ("warmth", 0.95, False),
    ("curiosity", 0.9, False),
])
def test_alarm_from_appraisal(reaction, intensity, alarm):
    appraisal = SimpleNamespace(reaction=reaction, intensity=intensity)
    assert is_alarming(appraisal) is alarm


def test_alarm_from_the_engine_crisis_gate():
    turn = SimpleNamespace(raw={"neural_pulse": {"opened_motor_gates": ["gate_urgent_escalation"]}})
    calm = SimpleNamespace(raw={"neural_pulse": {"opened_motor_gates": []}})
    assert is_alarming(None, engine_turn=turn) is True
    assert is_alarming(None, engine_turn=calm) is False


def test_morning_never_says_good_night():
    for text in MORNING_MODIFIERS:
        assert "спокойной ночи" not in text.lower() or "не желай" in text.lower()


# -- persona: the 2026-12-09 dialogue ------------------------------------------------------


@pytest.fixture
def persona_at(persistent_memory, monkeypatch, tmp_path):
    import cognitive_appraisal
    import agents.kristina_persona as persona

    wakefulness.reset()
    monkeypatch.setenv("KRISTINA_STATE_DB", str(tmp_path / "kristina_state.db"))
    monkeypatch.delenv("KRISTINA_BRAIN_BACKEND", raising=False)
    seq = iter(range(1, 1000))

    def build(at: datetime, appraisal):
        clock = {"now": at}
        core = EmotionalCore(tmp_path / f"emotions-{at.hour}.db", clock=lambda: clock["now"])
        bridge = BrainBridge(emotional=core, memory=persistent_memory)
        assess = AsyncMock(return_value=appraisal)
        monkeypatch.setattr(cognitive_appraisal, "assess_event", assess)
        monkeypatch.setattr(persona, "get_brain_bridge", lambda: bridge)
        monkeypatch.setattr(persona, "mood_engine", MoodEngine(core))
        generate = AsyncMock(return_value="ответ")
        monkeypatch.setattr(persona, "ai", SimpleNamespace(generate=generate))
        sleep = AsyncMock()
        monkeypatch.setattr(persona, "asyncio", SimpleNamespace(sleep=sleep))
        agent = persona.KristinaPersonaAgent()
        agent.use_brain_integration = True
        router = AgentRouter(memory=persistent_memory)
        router.register_agent(agent, is_default=True)

        async def say(text, *, appraisal_now=None, advance=timedelta(0)):
            clock["now"] += advance
            if appraisal_now is not None:
                assess.return_value = appraisal_now
            await router.process(text, {"user_id": 7, "chat_id": 7, "channel": "telegram",
                                        "agent_id": "kristina", "event_id": f"telegram:{next(seq)}"})
            return generate.call_args.kwargs["prompt"], sleep.await_args.args[0]

        return say

    return build


def _concern(quote: str, intensity: float = 0.85) -> Appraisal:
    return Appraisal("concern", intensity, quote, "keep", "", "")


async def test_near_drowning_at_dawn_wakes_her_up(persona_at):
    say = persona_at(MORNING, _concern("чуть не утонул"))
    prompt, delay = await say(DROWNING)
    assert ALARM_PROMPT in prompt
    assert not any(text in prompt for text in NIGHT_TEXTS)
    assert "давай продолжим завтра" not in prompt
    assert delay <= 20  # alarming news is answered quickly


async def test_she_stays_awake_for_the_rest_of_that_conversation(persona_at):
    say = persona_at(MORNING, _concern("чуть не утонул"))
    await say(DROWNING)
    prompt, _ = await say("ну это была почти старуха с косой", advance=timedelta(minutes=4),
                          appraisal_now=Appraisal("neutral", 0.0, "", "keep", "", ""))
    assert ALARM_PROMPT in prompt
    assert not any(text in prompt for text in NIGHT_TEXTS)


async def test_alarm_fades_after_an_hour(persona_at):
    say = persona_at(MORNING, _concern("чуть не утонул"))
    await say(DROWNING)
    prompt, _ = await say("привет снова", advance=timedelta(minutes=61),
                          appraisal_now=Appraisal("neutral", 0.0, "", "keep", "", ""))
    assert ALARM_PROMPT not in prompt


async def test_dawn_without_alarm_is_waking_not_bedtime(persona_at):
    say = persona_at(MORNING, Appraisal("warmth", 0.6, "просыпайся", "keep", "", ""))
    prompt, _ = await say("Кристина, просыпайся")
    assert any(text in prompt for text in MORNING_MODIFIERS)
    assert not any(text in prompt for text in NIGHT_TEXTS)


async def test_deep_night_keeps_the_falling_asleep_voice(persona_at):
    say = persona_at(DEEP_NIGHT, Appraisal("warmth", 0.6, "не спишь", "keep", "", ""))
    prompt, _ = await say("ты не спишь?")
    assert any(text in prompt for text in NIGHT_TEXTS)
    assert ALARM_PROMPT not in prompt


async def test_alarm_overrides_deep_night_too(persona_at):
    say = persona_at(DEEP_NIGHT, _concern("в больнице", 0.9))
    prompt, _ = await say("я в больнице, мне страшно")
    assert ALARM_PROMPT in prompt
    assert not any(text in prompt for text in NIGHT_TEXTS)
