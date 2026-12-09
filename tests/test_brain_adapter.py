"""Contract of brain_adapter: Kristina's single entry point into BrainEngine (ADR-0002)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import brain_adapter
from brain_adapter import (
    KristinaBrain,
    brain_backend,
    kristina_engine_profile,
    to_engine_appraisal,
)
from cognitive_appraisal import Appraisal as BotAppraisal
from identity_scope import SOMA_SCOPE

AXES = {"energy", "happiness", "curiosity", "anxiety", "loneliness", "creativity", "irritation"}
NOON = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)  # 12:00 Stockholm


def _appraisal(reaction: str = "warmth", intensity: float = 0.8) -> BotAppraisal:
    return BotAppraisal(
        reaction=reaction,
        intensity=intensity,
        source_quote="цитата",
        interest_action="keep",
        topic="тема",
        reflection="мысль",
        dialogue={"state": "open"},
    )


@pytest.fixture
async def brain(tmp_path: Path):
    from kristina_brain import FixedClock

    kb = KristinaBrain.create(tmp_path / "engine.db", clock=FixedClock(NOON, "UTC"))
    await kb.start()
    try:
        yield kb
    finally:
        await kb.close()


# -- configuration ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, "legacy"), ("", "legacy"), ("legacy", "legacy"), ("SHADOW", "shadow"), (" engine ", "engine"), ("x", "legacy")],
)
def test_backend_flag(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str) -> None:
    if raw is None:
        monkeypatch.delenv("KRISTINA_BRAIN_BACKEND", raising=False)
    else:
        monkeypatch.setenv("KRISTINA_BRAIN_BACKEND", raw)
    assert brain_backend() == expected


def test_engine_profile_matches_production_kristina() -> None:
    p = kristina_engine_profile()
    assert p.timezone == "Europe/Stockholm"
    assert p.night_hours == (23, 8) and p.counterparty_night_hours == (23, 8)
    assert p.proactive_threshold == pytest.approx(0.57)
    assert p.proactive_cooldown_seconds == 7200
    # production already lets the 12 modes steer proactivity (v4 path)
    assert p.enable_slow_modes_in_decisions is True
    # every wired department is on
    assert p.adaptive_learning and p.neural_gates_in_decisions and p.homeostasis_in_decisions


def test_appraisal_conversion_keeps_the_emotional_fields() -> None:
    eng = to_engine_appraisal(_appraisal("frustration", 0.9))
    assert (eng.reaction, eng.intensity, eng.topic, eng.interest_action) == ("frustration", 0.9, "тема", "keep")
    assert to_engine_appraisal(None) is None


# -- engine turns -------------------------------------------------------------------------


async def test_message_returns_a_persona_compatible_emotion(brain: KristinaBrain) -> None:
    turn = await brain.process_message(
        person_scope="person:1", event_id="m1", user_input="привет", appraisal=_appraisal()
    )
    assert turn is not None
    emo = turn.emotion
    assert set(emo["state"]) == AXES
    assert isinstance(emo["is_night"], bool) and emo["updated_at"]
    assert emo["mood"] in ("calm", "curious", "tired")
    assert turn.event_applied is True


async def test_one_soul_across_people(brain: KristinaBrain) -> None:
    a = await brain.process_message(person_scope="person:1", event_id="m1", user_input="x", appraisal=_appraisal("frustration", 0.95))
    b = await brain.process_message(person_scope="person:2", event_id="m2", user_input="y", appraisal=_appraisal("neutral", 0.3))
    assert a is not None and b is not None
    assert b.emotion["state"]["irritation"] >= a.emotion["state"]["irritation"] - 0.05
    assert brain.affect_scope == SOMA_SCOPE


async def test_engine_state_lives_in_its_own_database(brain: KristinaBrain, tmp_path: Path) -> None:
    await brain.process_message(person_scope="person:1", event_id="m1", user_input="x", appraisal=_appraisal())
    with sqlite3.connect(tmp_path / "engine.db") as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "brain_emotional_state" in tables
    assert "emotional_state" not in tables  # the legacy table never appears in the engine DB


async def test_decide_and_record_delivery(brain: KristinaBrain) -> None:
    decision = await brain.decide(person_scope="person:1")
    assert decision is not None
    assert decision.action in ("none", "message")
    assert isinstance(decision.reason, str) and decision.emotion["state"]
    recorded = await brain.record_delivery(person_scope="person:1", intention="share")
    assert recorded is not None and recorded["proactive_count_24h"] == 1
    after = await brain.decide(person_scope="person:1")
    assert after is not None and after.action == "none" and after.reason == "cooldown"


async def test_replayed_message_is_not_applied_twice(brain: KristinaBrain) -> None:
    first = await brain.process_message(person_scope="person:1", event_id="m1", user_input="x", appraisal=_appraisal())
    again = await brain.process_message(person_scope="person:1", event_id="m1", user_input="x", appraisal=_appraisal())
    assert first is not None and again is not None
    assert first.event_applied is True and again.event_applied is False


async def test_engine_failure_is_contained(brain: KristinaBrain, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a, **_k):
        raise RuntimeError("engine down")

    monkeypatch.setattr(brain.engine, "ingest_message", boom)
    monkeypatch.setattr(brain.engine, "heartbeat_tick", boom)
    assert await brain.process_message(person_scope="person:1", event_id="m1", user_input="x", appraisal=_appraisal()) is None
    assert await brain.decide(person_scope="person:1") is None
    monkeypatch.setattr(brain.engine, "record_external_proactive", boom)
    assert await brain.record_delivery(person_scope="person:1", intention=None) is None


# -- shadow evidence ----------------------------------------------------------------------


async def test_shadow_observations_are_durable_and_pii_free(brain: KristinaBrain, tmp_path: Path) -> None:
    legacy = brain_adapter.DecisionView(action="message", intention="talk", score=0.7, reason="strong_internal_impulse", emotion={})
    engine = brain_adapter.DecisionView(action="none", intention=None, score=0.0, reason="cooldown", emotion={})
    await brain.record_decision_shadow(person_scope="person:1", legacy=legacy, engine=engine, observed_at=NOON)
    await brain.record_emotion_shadow(
        person_scope="person:1",
        legacy_state={"energy": 0.5},
        engine_state={"energy": 0.6},
        observed_at=NOON,
    )
    with sqlite3.connect(tmp_path / "engine.db") as conn:
        rows = conn.execute(
            "SELECT kind, scope_sha256, legacy_action, engine_action, agree FROM kristina_brain_shadow ORDER BY id"
        ).fetchall()
    assert rows[0][0] == "decision" and rows[0][2:] == ("message", "none", 0)
    assert rows[1][0] == "emotion"
    assert "person:1" not in rows[0][1]  # the scope is hashed


async def test_soul_sleep_runs_on_the_affect_scope(brain: KristinaBrain) -> None:
    report = await brain.soul_sleep()
    assert report is not None and report["scope_id"] == SOMA_SCOPE
