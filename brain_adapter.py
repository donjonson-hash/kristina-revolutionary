"""
Kristina's single entry point into BrainEngine (ADR-0002).

Kristina is one soul with many relationships: the 7 fast emotions and 12 slow
modes live in the shared affect scope ``kristina:core``; the proactive schedule,
world anchor, dialogue, synapses, homeostasis and learning stay per person
(``person:{id}``).

The backend is chosen by ``KRISTINA_BRAIN_BACKEND``:

- ``legacy`` (default): the old in-repo brain decides; the engine is not touched.
- ``shadow``: the old brain decides; the engine receives the same turns and
  heartbeats, and its decisions are only recorded (``kristina_brain_shadow``).
- ``engine``: the engine's emotions and decisions are used. The old brain keeps
  receiving turns so a rollback finds a warm state.

In both non-legacy modes every real proactive delivery is recorded in the engine
(``record_delivery``), whoever decided it, so its cooldown, daily cap and learning
loop see what Kristina actually did.

Every engine call is contained: a failure is logged and returns ``None``, so the
caller falls back to the old brain instead of losing a reply.

The engine keeps its state in its own database (``KRISTINA_ENGINE_DB``) so that
its tables never collide with the old brain's tables of the same name.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from identity_scope import SOMA_SCOPE

logger = logging.getLogger(__name__)

BACKENDS = ("legacy", "shadow", "engine")
_SHADOW_DDL = """
CREATE TABLE IF NOT EXISTS kristina_brain_shadow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    scope_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    legacy_action TEXT,
    legacy_reason TEXT,
    engine_action TEXT,
    engine_reason TEXT,
    agree INTEGER NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
)
"""


def brain_backend() -> str:
    """Active backend; anything unknown falls back to the old brain (fail-safe)."""
    raw = (os.getenv("KRISTINA_BRAIN_BACKEND") or "legacy").strip().lower()
    if raw not in BACKENDS:
        logger.warning("Unknown KRISTINA_BRAIN_BACKEND=%r, using legacy", raw)
        return "legacy"
    return raw


def kristina_engine_profile() -> Any:
    """Kristina as the engine sees her: production calibration plus every wired department."""
    from autonomy_decision import PROACTIVE_THRESHOLD
    from kristina_profile import KRISTINA_PROFILE

    return dataclasses.replace(
        KRISTINA_PROFILE,
        night_hours=(23, 8),
        counterparty_night_hours=(23, 8),
        proactive_threshold=float(PROACTIVE_THRESHOLD),
        proactive_cooldown_seconds=7200,
        enable_slow_modes_in_decisions=True,
        adaptive_learning=True,
        neural_gates_in_decisions=True,
        homeostasis_in_decisions=True,
    )


def to_engine_appraisal(appraisal: Any) -> Any:
    """The bot's appraisal (with its dialogue model) -> the engine's emotional appraisal."""
    if appraisal is None:
        return None
    from kristina_brain.appraisal import Appraisal as EngineAppraisal

    return EngineAppraisal(
        reaction=str(appraisal.reaction),
        intensity=float(appraisal.intensity),
        source_quote=str(appraisal.source_quote),
        interest_action=str(appraisal.interest_action),
        topic=str(appraisal.topic),
        reflection=str(appraisal.reflection),
    )


def _emotion_view(fast_state: Mapping[str, Any], mood: Optional[str]) -> dict[str, Any]:
    """Engine fast state in the shape the persona already reads (state/is_night/updated_at)."""
    view = dict(fast_state)
    view["state"] = dict(fast_state.get("state", {}))
    view["is_night"] = bool(fast_state.get("is_night", False))
    view["updated_at"] = str(fast_state.get("updated_at", ""))
    if mood is not None:
        view["mood"] = mood
    return view


@dataclass(frozen=True)
class TurnView:
    event_applied: bool
    emotion: dict[str, Any]
    raw: dict[str, Any]


@dataclass(frozen=True)
class DecisionView:
    """Same fields as autonomy_decision.AutonomousDecision, plus the emotion it was made from."""

    action: str
    intention: Optional[str]
    score: float
    reason: str
    emotion: dict[str, Any]


class KristinaBrain:
    def __init__(self, engine: Any, db_path: Path, *, affect_scope: str = SOMA_SCOPE) -> None:
        self.engine = engine
        self.db_path = Path(db_path)
        self.affect_scope = affect_scope
        self._started = False
        self._start_lock = asyncio.Lock()

    @classmethod
    def create(cls, db_path: str | Path, *, clock: Any = None) -> "KristinaBrain":
        from kristina_brain import AsyncSQLiteStateStore, BrainEngine

        path = Path(db_path).expanduser().resolve()
        engine = BrainEngine(AsyncSQLiteStateStore(str(path)), profile=kristina_engine_profile(), clock=clock)
        return cls(engine, path)

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            await self.engine.start()
            await asyncio.to_thread(self._ensure_shadow_table)
            self._started = True

    async def close(self) -> None:
        if self._started:
            await self.engine.shutdown()
            self._started = False

    async def wipe_person_scope(self, person_scope: str) -> dict[str, int]:
        """Hard Wipe (C2): стирает состояние мозга персоны person:{id}.

        Удаляет строки таблиц с колонкой scope_id по скоупу и журнал событий
        по хешу скоупа (session_sha256). Соматический скоуп kristina:core
        не затрагивается — стирается только реляционный уровень персоны.
        """
        return await asyncio.to_thread(_wipe_scope_sync, self.db_path, person_scope)

    # -- turns --------------------------------------------------------------------------

    async def process_message(
        self, *, person_scope: str, event_id: str, user_input: str, appraisal: Any
    ) -> Optional[TurnView]:
        try:
            await self.start()
            res = await self.engine.ingest_message(
                scope_id=person_scope,
                event_id=event_id,
                user_input=user_input,
                explicit_appraisal=to_engine_appraisal(appraisal),
                affect_scope=self.affect_scope,
            )
            pacing = res.get("response_pacing") or {}
            return TurnView(
                event_applied=bool(res.get("event_applied", False)),
                emotion=_emotion_view(res.get("fast_state") or {}, pacing.get("mood")),
                raw=res,
            )
        except Exception as exc:  # contained: the old brain still answers
            logger.error("BrainEngine ingest failed scope=%s error=%s", _scope_hash(person_scope)[:12], type(exc).__name__)
            return None

    async def decide(self, *, person_scope: str) -> Optional[DecisionView]:
        return await self._heartbeat(person_scope, commit=False)

    async def record_delivery(self, *, person_scope: str, intention: Optional[str]) -> Optional[dict[str, Any]]:
        """Call after a proactive message was actually delivered, whoever decided it.

        Starts the engine's cooldown, counts toward the daily cap and makes the next
        reply a learning outcome (BrainEngine.record_external_proactive, 1.8.1+).
        """
        try:
            await self.start()
            result: dict[str, Any] = await self.engine.record_external_proactive(
                person_scope, intention=intention, affect_scope=self.affect_scope
            )
            return result
        except Exception as exc:
            logger.error("BrainEngine delivery record failed scope=%s error=%s", _scope_hash(person_scope)[:12], type(exc).__name__)
            return None

    async def _heartbeat(self, person_scope: str, *, commit: bool = False) -> Optional[DecisionView]:
        try:
            await self.start()
            hb = await self.engine.heartbeat_tick(
                person_scope, commit_proactive_send=commit, affect_scope=self.affect_scope
            )
            dec = hb["effective_decision"]
            fast = await self.engine.emotions.get_emotional_state(self.affect_scope)
            return DecisionView(
                action=str(dec["action"]),
                intention=dec.get("intention"),
                score=float(dec.get("score", 0.0)),
                reason=str(dec.get("reason", "")),
                emotion=_emotion_view(fast, hb.get("mood")),
            )
        except Exception as exc:
            logger.error("BrainEngine heartbeat failed scope=%s error=%s", _scope_hash(person_scope)[:12], type(exc).__name__)
            return None

    async def soul_sleep(self) -> Optional[dict[str, Any]]:
        """Nightly sleep of the soul itself: mode drift and the dream seed."""
        try:
            await self.start()
            report: dict[str, Any] = await self.engine.run_sleep_consolidation(self.affect_scope)
            return report
        except Exception as exc:
            logger.error("BrainEngine soul sleep failed error=%s", type(exc).__name__)
            return None

    # -- shadow evidence ----------------------------------------------------------------

    async def record_decision_shadow(
        self, *, person_scope: str, legacy: Any, engine: Optional[DecisionView], observed_at: datetime
    ) -> None:
        detail = {
            "legacy_intention": getattr(legacy, "intention", None),
            "legacy_score": getattr(legacy, "score", None),
            "engine_intention": engine.intention if engine else None,
            "engine_score": engine.score if engine else None,
            "engine_available": engine is not None,
        }
        await self._record(
            kind="decision",
            person_scope=person_scope,
            observed_at=observed_at,
            legacy_action=str(getattr(legacy, "action", "")),
            legacy_reason=str(getattr(legacy, "reason", "")),
            engine_action=engine.action if engine else None,
            engine_reason=engine.reason if engine else None,
            agree=engine is not None and engine.action == getattr(legacy, "action", None),
            detail=detail,
        )

    async def record_emotion_shadow(
        self,
        *,
        person_scope: str,
        legacy_state: Mapping[str, float],
        engine_state: Optional[Mapping[str, float]],
        observed_at: datetime,
    ) -> None:
        deltas = (
            {k: round(float(engine_state[k]) - float(v), 4) for k, v in legacy_state.items() if k in engine_state}
            if engine_state is not None
            else {}
        )
        await self._record(
            kind="emotion",
            person_scope=person_scope,
            observed_at=observed_at,
            legacy_action=None,
            legacy_reason=None,
            engine_action=None,
            engine_reason=None,
            agree=engine_state is not None and all(abs(d) <= 0.1 for d in deltas.values()),
            detail={"deltas": deltas, "engine_available": engine_state is not None},
        )

    async def _record(self, *, kind: str, person_scope: str, observed_at: datetime, legacy_action: Optional[str],
                      legacy_reason: Optional[str], engine_action: Optional[str], engine_reason: Optional[str],
                      agree: bool, detail: Mapping[str, Any]) -> None:
        row = (
            kind,
            _scope_hash(person_scope),
            observed_at.astimezone(timezone.utc).isoformat(),
            legacy_action,
            legacy_reason,
            engine_action,
            engine_reason,
            1 if agree else 0,
            json.dumps(detail, ensure_ascii=False, sort_keys=True),
        )

        def _write() -> None:
            with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute(_SHADOW_DDL)
                conn.execute(
                    "INSERT INTO kristina_brain_shadow (kind, scope_sha256, observed_at, legacy_action, legacy_reason,"
                    " engine_action, engine_reason, agree, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )

        try:
            await asyncio.to_thread(_write)
        except Exception as exc:  # telemetry must never break a turn
            logger.warning("Brain shadow telemetry unavailable kind=%s error=%s", kind, type(exc).__name__)

    def _ensure_shadow_table(self) -> None:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute(_SHADOW_DDL)


def _scope_hash(scope: str) -> str:
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


def _wipe_scope_sync(db_path: Path, person_scope: str) -> dict[str, int]:
    """Синхронное стирание скоупа из brain-БД (для wipe_person_scope, C2).

    Динамически находит таблицы по колонкам: scope_id — прямой ключ скоупа,
    session_sha256 — журнал событий (хеш того же скоупа).
    """
    import sqlite3

    key = _scope_hash(person_scope)
    deleted: dict[str, int] = {}
    con = sqlite3.connect(str(db_path))
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            if "scope_id" in cols:
                n = con.execute(f"DELETE FROM {table} WHERE scope_id = ?", (person_scope,)).rowcount
            elif "session_sha256" in cols:
                n = con.execute(f"DELETE FROM {table} WHERE session_sha256 = ?", (key,)).rowcount
            else:
                continue
            if n:
                deleted[table] = n
        con.commit()
    finally:
        con.close()
    return deleted


_kristina_brain: Optional[KristinaBrain] = None


def engine_db_path() -> str:
    """Separate from KRISTINA_STATE_DB: the engine's tables share names with the old brain's."""
    explicit = os.getenv("KRISTINA_ENGINE_DB")
    if explicit:
        return explicit
    state_db = os.getenv("KRISTINA_STATE_DB", "kristina_state.db")
    base = Path(state_db).expanduser().resolve().parent
    return str(base / "kristina_engine.db")


def get_kristina_brain() -> KristinaBrain:
    global _kristina_brain
    if _kristina_brain is None:
        _kristina_brain = KristinaBrain.create(engine_db_path())
    return _kristina_brain
