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
3. When the person reproaches Kristina herself (appraisal ``about_me``), she owns
   her previous reply (REPAIR_PROMPT) instead of defending herself.
4. The alarm is durable (table ``wakefulness_alarms`` in KRISTINA_STATE_DB, so a
   restart does not forget it), and FOLLOWUP_DELAY later she checks in on her own,
   unless they are talking right now; hard limits (night, cooldown, daily cap,
   awaiting an answer) still apply.
"""

from __future__ import annotations

import os
import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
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
FOLLOWUP_DELAY = timedelta(hours=6)  # same as BrainEngine's urgent hold: space first, then check in
FOLLOWUP_EXPIRES = timedelta(hours=24)
FOLLOWUP_QUIET_AFTER_USER = timedelta(minutes=60)  # not in the middle of a live conversation
# Decision reasons a caring check-in may override: she simply had no strong impulse.
SOFT_SILENCE = frozenset({"impulse_too_weak", "no_desire", "wants_space"})
REPAIR_REACTIONS = frozenset({"frustration", "concern"})

REPAIR_PROMPT = (
    "Собеседник упрекает именно тебя: твой прошлый ответ задел его — показался холодным, "
    "равнодушным или отмахивающимся. Сначала просто и честно признай это и извинись — "
    "без оправданий, без «ты серьёзно?», без ссылок на сон и усталость. Покажи, что тебе "
    "не всё равно, и вернись к тому, что для него было важно."
)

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

_DDL = """CREATE TABLE IF NOT EXISTS wakefulness_alarms (
    session_id TEXT PRIMARY KEY,
    alarmed_at TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    followup_due_at TEXT NOT NULL,
    followup_done_at TEXT
)"""


def _ts(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


class AlarmStore:
    """Durable alarms and caring follow-ups, one row per conversation."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = str(path)
        with self._connect() as conn:
            conn.execute(_DDL)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction. ``with conn`` alone would leave the file open."""
        with closing(sqlite3.connect(self.path, timeout=5.0)) as conn, conn:
            conn.execute("PRAGMA busy_timeout = 5000")
            yield conn

    def record(self, session_id: str, at: datetime, quote: str = "") -> None:
        """A new alarm restarts the follow-up clock."""
        at = at.astimezone(timezone.utc)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO wakefulness_alarms (session_id, alarmed_at, quote, followup_due_at, followup_done_at)"
                " VALUES (?, ?, ?, ?, NULL) ON CONFLICT(session_id) DO UPDATE SET"
                " alarmed_at=excluded.alarmed_at, quote=excluded.quote,"
                " followup_due_at=excluded.followup_due_at, followup_done_at=NULL",
                (session_id, at.isoformat(), (quote or "")[:160], (at + FOLLOWUP_DELAY).isoformat()),
            )

    def last_alarm(self, session_id: str) -> Optional[datetime]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT alarmed_at FROM wakefulness_alarms WHERE session_id = ?", (session_id,)
            ).fetchone()
        return _ts(row[0]) if row else None

    def due_followup(self, session_id: str, now: datetime, *, last_user_at: Optional[datetime]) -> Optional[dict]:
        now = now.astimezone(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT alarmed_at, quote, followup_due_at, followup_done_at FROM wakefulness_alarms"
                " WHERE session_id = ?", (session_id,),
            ).fetchone()
        if not row or row[3] is not None:
            return None
        alarmed_at, due_at = _ts(row[0]), _ts(row[2])
        if now < due_at or now - alarmed_at > FOLLOWUP_EXPIRES:
            return None
        if last_user_at is not None and now - last_user_at.astimezone(timezone.utc) < FOLLOWUP_QUIET_AFTER_USER:
            return None
        return {"alarmed_at": alarmed_at, "quote": row[1]}

    def complete_followup(self, session_id: str, now: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE wakefulness_alarms SET followup_done_at = ? WHERE session_id = ?",
                (now.astimezone(timezone.utc).isoformat(), session_id),
            )


_memory_alarms: dict[str, datetime] = {}


def store() -> Optional[AlarmStore]:
    """The durable store next to the emotional state, or None for in-memory setups."""
    path = os.getenv("KRISTINA_STATE_DB", "kristina_state.db")
    if not path or path == ":memory:":
        return None
    return AlarmStore(path)


def reset() -> None:
    """Forget in-memory alarms (tests). Durable alarms live in KRISTINA_STATE_DB."""
    _memory_alarms.clear()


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


def alarm_active(session_id: Optional[str], now: datetime, *, alarming: bool, quote: str = "") -> bool:
    """Remember an alarm for ALARM_WINDOW per conversation (durably); True while it lasts."""
    now = now.astimezone(timezone.utc)
    durable = store() if session_id else None
    if alarming:
        if session_id:
            if durable is not None:
                durable.record(session_id, now, quote)
            else:
                _memory_alarms[session_id] = now
        return True
    if not session_id:
        return False
    started = durable.last_alarm(session_id) if durable is not None else _memory_alarms.get(session_id)
    return started is not None and timedelta(0) <= now - started < ALARM_WINDOW


def is_reproach(appraisal: Any) -> bool:
    """The person reproaches Kristina herself (her words, tone, coldness)."""
    return bool(getattr(appraisal, "about_me", False)) and getattr(appraisal, "reaction", None) in REPAIR_REACTIONS


def followup_context(followup: Optional[dict]) -> str:
    if not followup:
        return ""
    quote = followup.get("quote") or ""
    told = f": «{quote}»" if quote else ""
    return (
        "\n\nЗАБОТЛИВОЕ ВОЗВРАЩЕНИЕ. Несколько часов назад он рассказал тебе тревожное" + told + ". "
        "Ты о нём помнишь и волнуешься. Напиши первой, тепло и просто спроси, как он сейчас, "
        "без пафоса и без повторного пересказа случившегося."
    )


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
