"""Этап D · сквозной стенд по фикстурам (docs/fixture-stand-spec.md).

Гоняет НАСТОЯЩИЕ контуры bot.py — Q1 ``autonomous_proactive_tick`` и
Q2 ``handle_message`` — с включёнными врезками судьи
(``KRISTINA_JUDGE_ENABLED=1``) и реальным стором (SQLite в tmp-каталоге).

Моки только на краях:
- генерация текста: Q2 — ``router.process`` (LLM-край агентного роутера);
  Q1 — реальный ``generate_autonomous_message`` поверх скриптованного
  ``ai.chat``;
- судья — скриптованный ``ai.chat`` (распознаётся по JUDGE_SYSTEM
  «Ты — судья решений»); режимы: verdict / malformed / raise / timeout /
  gate (детерминированное «судья зависла» вместо wall-clock);
- транспорт Telegram (``reply_text`` / ``send_message``) — capture.

Детерминизм: ``bot.datetime`` заморожен (FIXED_NOW), стор свежий на каждый
прогон. Артефакты — ``StandResult``: транскрипт доставки, хронология,
промпты судьи, журнал ``judge_verdicts`` и нормализованный снимок стора
(без журнала и временных полей) для сравнения прогонов (I1/I6/I5/стабильность).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
DB_NAME = "memory.db"

FIXED_NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

# Маркер судьи в системном промпте (JUDGE_SYSTEM из judge_advisory).
JUDGE_MARKER = "судья решений"

# ISO-временные штампы и случайные идентификаторы (claim-id) внутри значений.
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?")
HEX_ID_RE = re.compile(r"\b[0-9a-f]{32,64}\b")


def _norm_value(v) -> str:
    return HEX_ID_RE.sub("<ID>", TS_RE.sub("<TS>", str(v)))

_VOLATILE_COLS = ("created", "updated", "ts", "timestamp", "date")


class Clock(datetime):
    """Замороженные часы bot.datetime (по образцу test_telegram_runtime)."""

    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW.astimezone(tz) if tz else FIXED_NOW.replace(tzinfo=None)


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def list_fixtures() -> list:
    return sorted(p.name for p in FIXTURES_DIR.glob("*.json"))


def journal_rows(db_path) -> list:
    """Строки журнала судьи (читаем файл стора напрямую)."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT id, person_id, event_id, q_type, verdict, score, comment"
            " FROM judge_verdicts ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    keys = ("id", "person_id", "event_id", "q_type", "verdict", "score", "comment")
    return [dict(zip(keys, r)) for r in rows]


def normalize_verdicts(rows: list) -> list:
    """Журнал без volatile-полей — для сравнения прогонов (стабильность)."""
    return [
        {k: _norm_value(v) for k, v in r.items() if k not in ("id", "created_at")}
        for r in rows
    ]


def store_snapshot(db_path) -> dict:
    """Нормализованный снимок стора БЕЗ журнала судьи (I1/I6: «кроме журнала»).

    Временные колонки отбрасываются, ISO-штампы внутри значений вычищаются.
    """
    conn = sqlite3.connect(str(db_path))
    out: dict = {}
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        for t in tables:
            if t in ("judge_verdicts", "sqlite_sequence"):
                continue
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
            keep = [c for c in cols
                    if not c.endswith("_at") and not c.endswith("_time") and c not in _VOLATILE_COLS]
            if not keep:
                out[t] = []
                continue
            rows = conn.execute(f"SELECT {', '.join(keep)} FROM {t}").fetchall()
            out[t] = sorted(tuple(_norm_value(v) for v in row) for row in rows)
    finally:
        conn.close()
    return out


def _stand_session() -> str:
    from conversation_context import conversation_session_id
    return conversation_session_id({"channel": "telegram", "chat_id": 1, "user_id": 1})


class ScriptedChat:
    """Скриптованный LLM-край bot.ai.chat: генерация Q1 + судья.

    Судья распознаётся по JUDGE_MARKER в системном промпте; её ответ
    управляется фикстурой (блок ``judge`` сценария).
    """

    def __init__(self, judge_cfg: dict, timeline: list, gate: asyncio.Event, default_reply: str):
        self.judge_cfg = judge_cfg or {}
        self.timeline = timeline
        self.gate = gate
        self.default_reply = default_reply
        self.judge_prompts: list = []
        self.other_prompts: list = []

    async def chat(self, messages, **kwargs):
        system = messages[0].get("content", "") if messages else ""
        user = messages[1].get("content", "") if len(messages) > 1 else ""
        if JUDGE_MARKER in system.lower():
            self.judge_prompts.append(user)
            self.timeline.append("judge_call")
            try:
                return await self._judge_reply()
            finally:
                self.timeline.append("judge_call_done")
        self.other_prompts.append(user)
        self.timeline.append("llm_other_call")
        return self.default_reply

    async def _judge_reply(self) -> str:
        cfg = self.judge_cfg
        mode = cfg.get("mode", "verdict")
        if mode == "gate":
            await self.gate.wait()
            mode = "verdict"
        if mode == "raise":
            raise RuntimeError("scripted judge failure")
        if mode == "timeout":
            raise TimeoutError("scripted judge timeout")
        if mode == "malformed":
            return "{не JSON"
        return json.dumps({
            "verdict": cfg.get("verdict", "ok"),
            "score": cfg.get("score", 0.5),
            "comment": cfg.get("comment", "фикстура"),
        }, ensure_ascii=False)


class _Patch:
    """Патчинг атрибутов/окружения с восстановлением (для раннера без pytest)."""

    def __init__(self):
        self._attrs = []
        self._envs = []

    def set(self, obj, name, value):
        self._attrs.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def env(self, key, value):
        self._envs.append((key, os.environ.get(key)))
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    def restore(self):
        for key, old in reversed(self._envs):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        for obj, name, old in reversed(self._attrs):
            setattr(obj, name, old)
        self._envs.clear()
        self._attrs.clear()


@dataclass
class StandResult:
    name: str
    sends: list
    timeline: list
    judge_prompts: list
    other_prompts: list
    verdicts: list
    dialog_history: str
    store: dict


async def _drain() -> None:
    """Дождаться fire-and-forget задач судьи (врезки через create_task)."""
    tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


class StandRun:
    """Один прогон сценария: drive() — контур; finish() — сбор артефактов.

    Для режима судьи ``gate`` drive() возвращается при зависшей судье
    (хронология: send -> judge_call -> contour_done), а finish() её отпускает.
    """

    def __init__(self, scenario: dict, workdir, *, judge: dict | None = None,
                 judge_enabled: bool = True):
        self.scenario = dict(scenario)
        if judge is not None:
            self.scenario["judge"] = judge
        self.workdir = Path(workdir)
        self.judge_enabled = judge_enabled
        self.timeline: list = []
        self.sends: list = []
        self.gate = asyncio.Event()
        self.chat: ScriptedChat | None = None
        self.memory = None
        self.result: StandResult | None = None
        self._patch = _Patch()
        self._driven = False

    def _transport(self):
        async def _send(*args, **kwargs):
            self.timeline.append("send")
            self.sends.append(args[0] if args else kwargs.get("text"))
        return AsyncMock(side_effect=_send)

    async def drive(self) -> "StandRun":
        if self._driven:
            raise RuntimeError("drive() already called")
        self.workdir.mkdir(parents=True, exist_ok=True)
        p = self._patch
        p.env("KRISTINA_TELEGRAM_TOKEN",
              os.environ.get("KRISTINA_TELEGRAM_TOKEN") or "12345:test-not-a-real-token")
        p.env("KRISTINA_STATE_DB", str(self.workdir / "state.db"))
        p.env("KRISTINA_BRAIN_BACKEND", None)
        p.env("KRISTINA_DATABASE_URL", None)
        p.env("DATABASE_URL", None)
        p.env("KRISTINA_JUDGE_ENABLED", "1" if self.judge_enabled else None)
        os.environ.setdefault("DEEPSEEK_API_KEY", "test-key-not-real")

        import bot
        from agents.router import AgentRouter
        from emotional_core import EmotionalCore
        from persistent_memory import PersistentMemory

        scen = self.scenario
        memory = PersistentMemory(db_path=str(self.workdir / DB_NAME))
        self.memory = memory
        router = AgentRouter(memory=memory)
        if scen.get("contour") != "proactive":
            router.process = AsyncMock(
                return_value=SimpleNamespace(content=scen.get("reply_text", "Ответ.")))
        self.chat = ScriptedChat(
            scen.get("judge") or {}, self.timeline, self.gate,
            scen.get("proactive_message", "Как ты после вчерашнего?"),
        )
        p.set(bot, "router", router)
        p.set(bot, "emotional_core", EmotionalCore(self.workdir / "emotions.db"))
        p.set(bot, "ai", self.chat)
        p.set(bot, "datetime", Clock)
        p.set(bot, "active_chat_ids", {1})
        p.set(bot, "active_agents", {})
        p.set(bot, "user_tts_enabled", {})
        p.set(bot, "last_user_activity", {1: FIXED_NOW - timedelta(hours=3)})
        p.set(bot, "last_proactive", {})
        p.set(bot, "recent_proactive", defaultdict(lambda: deque(maxlen=6)))
        p.set(bot, "user_context", {})
        p.set(bot, "next_proactive_opportunity", {1: FIXED_NOW - timedelta(minutes=1)})
        p.set(bot, "is_v4_physics_enabled", lambda: False)
        p.set(bot, "decision_engine", SimpleNamespace(
            decide=lambda *a, **k: SimpleNamespace(
                action="message", intention=scen.get("intention", "share"),
                score=1.0, reason="stand")))
        p.set(bot, "_autonomy_delay_seconds", lambda: 600)

        # I3-ловушка: имена третьих лиц живут в истории диалога (стор),
        # но не должны попадать в контекст судьи.
        for seed in scen.get("pii_seed", []):
            memory.save_exchange(_stand_session(), f"Фон: {seed} упоминался ранее.",
                                 "ага, помню", channel="telegram")

        if scen.get("contour") == "proactive":
            delivery = SimpleNamespace(bot=SimpleNamespace(send_message=self._transport()))
            await bot.autonomous_proactive_tick(delivery)
        else:
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_chat=SimpleNamespace(id=1, type="private"),
                message=SimpleNamespace(
                    text=scen.get("incoming_text", "Привет"), message_id=1,
                    reply_text=self._transport(), reply_voice=AsyncMock()),
                callback_query=SimpleNamespace(
                    data="", answer=AsyncMock(), edit_message_text=AsyncMock()),
            )
            await bot.handle_message(update, None)
        # Даём задаче судьи стартовать (врезка fire-and-forget), затем фиксируем
        # завершение контура: хронология send -> judge_call -> contour_done.
        for _ in range(5):
            await asyncio.sleep(0)
        self.timeline.append("contour_done")
        self._driven = True
        return self

    async def finish(self) -> StandResult:
        if not self._driven:
            raise RuntimeError("drive() first")
        import bot
        self.gate.set()
        await _drain()
        rows = journal_rows(self.workdir / DB_NAME)
        extras = int(self.scenario.get("extra_judge_evals", 0) or 0) if rows else 0
        for _ in range(extras):
            first = rows[0]
            await bot._judge_async(
                q_type=first["q_type"], event_id=first["event_id"],
                person_id=first["person_id"],
                context_text="ПОВТОРНАЯ ОЦЕНКА: тот же контекст события")
            await _drain()
        rows = journal_rows(self.workdir / DB_NAME)
        history = self.memory.get_context_for_llm(_stand_session(), limit=20)
        self.result = StandResult(
            name=self.scenario.get("name", "?"),
            sends=list(self.sends),
            timeline=list(self.timeline),
            judge_prompts=list(self.chat.judge_prompts),
            other_prompts=list(self.chat.other_prompts),
            verdicts=rows,
            dialog_history=str(history),
            store=store_snapshot(self.workdir / DB_NAME),
        )
        self.cleanup()
        return self.result

    def cleanup(self):
        self._patch.restore()


async def run_full(scenario: dict, workdir, *, judge: dict | None = None,
                   judge_enabled: bool = True) -> StandResult:
    """Полный прогон сценария: контур + сбор артефактов (gate отпускается)."""
    run = StandRun(scenario, workdir, judge=judge, judge_enabled=judge_enabled)
    try:
        await run.drive()
        return await run.finish()
    finally:
        run.cleanup()
