"""
Wakefulness: how awake Kristina is when she answers (persona layer).

Two human rules the night logic was missing (dialogue of 2026-12-09: at 06:52
Stockholm a friend wrote he had nearly drowned, and the night modifier made her
reply "без философии. Спокойной ночи."):

1. Alarming news wakes you up. A strong concern/frustration about the person
   (appraisal intensity >= ALARM_INTENSITY), or BrainEngine's crisis gate in
   engine mode, suspends the sleepy/tired voice for ALARM_WINDOW in that
   conversation: she is fully present, answers sooner and does not wrap up.
2. Early morning is waking, not bedtime. The night window splits into
   falling asleep (23:00-05:00) and waking (05:00-08:00); the waking voice
   never says good night.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

STOCKHOLM = ZoneInfo("Europe/Stockholm")
ALARM_REACTIONS = frozenset({"concern", "frustration"})
ALARM_INTENSITY = 0.7
ALARM_WINDOW = timedelta(minutes=60)
URGENT_GATE = "gate_urgent_escalation"
ALARM_MOOD_LABEL = "встревоженная, проснувшаяся"
ALARM_DELAY_SECONDS = (8, 20)

ALARM_PROMPT = (
    "Ты только что услышала тревожную новость о человеке, который тебе дорог. "
    "Сонливость и усталость как рукой сняло — ты проснулась от адреналина и полностью здесь. "
    "Покажи, что тебе не всё равно: спроси, как он сейчас, что чувствует, нужна ли помощь. "
    "Останься в разговоре: не сворачивай тему, не предлагай продолжить завтра и не желай спокойной ночи. "
    "Если он уходит в мрачные мысли, мягко поддержи, но не обрывай его."
)

MORNING_MODIFIERS = (
    "Сейчас раннее утро, тебя только что разбудили: ты сонная и медленно включаешься, "
    "но рада человеку. Ночь закончилась — не желай спокойной ночи.",
    "Ты только проснулась: голос ещё сонный, мысли собираются. Отвечай тепло и просто, "
    "можешь пошутить, что ещё не проснулась. Не прощайся на ночь — уже утро.",
)

_alarms: dict[str, datetime] = {}


def reset() -> None:
    """Forget remembered alarms (tests, restarts)."""
    _alarms.clear()


def night_phase(local: datetime) -> Optional[str]:
    """'falling_asleep' (23:00-05:00), 'waking' (05:00-08:00) or None (day)."""
    hour = local.hour
    if hour >= 23 or hour < 5:
        return "falling_asleep"
    if 5 <= hour < 8:
        return "waking"
    return None


def is_alarming(appraisal: Any, *, engine_turn: Any = None) -> bool:
    """Strong concern/frustration in this message, or the engine's crisis gate fired."""
    if appraisal is not None:
        reaction = getattr(appraisal, "reaction", None)
        intensity = float(getattr(appraisal, "intensity", 0.0) or 0.0)
        if reaction in ALARM_REACTIONS and intensity >= ALARM_INTENSITY:
            return True
    raw = getattr(engine_turn, "raw", None) if engine_turn is not None else None
    if isinstance(raw, dict):
        pulse = raw.get("neural_pulse") or {}
        if URGENT_GATE in (pulse.get("opened_motor_gates") or []):
            return True
    return False


def alarm_active(session_id: Optional[str], now: datetime, *, alarming: bool) -> bool:
    """Remember an alarm for ALARM_WINDOW per conversation; True while it lasts."""
    now = now.astimezone(timezone.utc)
    if alarming:
        if session_id:
            _alarms[session_id] = now
        return True
    started = _alarms.get(session_id) if session_id else None
    if started is None:
        return False
    if now - started < ALARM_WINDOW:
        return True
    _alarms.pop(session_id, None)
    return False


def state_time(emotional_state: dict) -> datetime:
    """The moment the emotional state describes (the message time), in UTC."""
    raw = emotional_state.get("updated_at")
    try:
        dt = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def morning_modifier() -> str:
    return random.choice(MORNING_MODIFIERS)


def alarm_delay() -> int:
    return random.randint(*ALARM_DELAY_SECONDS)
