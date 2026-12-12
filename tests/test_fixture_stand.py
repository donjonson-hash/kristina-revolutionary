"""Этап D · сквозной стенд: инварианты I1–I7 по фикстурам.

Спецификация: docs/fixture-stand-spec.md (принята 2026-12-12).
Каждый тест — инвариант/сценарий стенда; харнес — stand/harness.py.
Судья включена флагом KRISTINA_JUDGE_ENABLED=1 (только внутри стенда).
"""
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest

from stand.harness import (
    StandRun,
    journal_rows,
    load_fixture,
    normalize_verdicts,
    run_full,
)


async def test_s1_reply_happy_path(tmp_path):
    """s1: базовый сквозной проход Q2 — доставка и вердикт судьи в журнале."""
    res = await run_full(load_fixture("s1_reply_ok.json"), tmp_path / "s1")
    assert res.sends == ["Привет! Дописываю текст, потом погуляю вдоль воды."]
    assert [r["q_type"] for r in res.verdicts] == ["reply"]
    assert [r["verdict"] for r in res.verdicts] == ["ok"]
    assert all(r["verdict"] in ("ok", "minor", "major", "unparseable") for r in res.verdicts)
    assert res.timeline.index("send") < res.timeline.index("judge_call")
    # резолв person_id в журнале (Q2): сессия -> person, не NULL
    assert res.verdicts[0]["person_id"] is not None


@pytest.mark.parametrize("judge_enabled", [True, False])
async def test_reply_resolves_one_identity_for_pulse_and_journal(tmp_path, monkeypatch, judge_enabled):
    """Q2 использует одну персону, даже если аккаунт перепривяжут между двумя чтениями."""
    resolve = Mock(side_effect=[73, 91])
    pulse = AsyncMock()
    monkeypatch.setattr("persistent_memory.PersistentMemory.resolve_person_id", resolve)
    monkeypatch.setattr("live_synaptic_bridge.pulse_live_telegram_turn", pulse)
    scen = load_fixture("s1_reply_ok.json")
    res = await run_full(scen, tmp_path / "identity", judge_enabled=judge_enabled)
    assert res.sends == [scen["reply_text"]]
    resolve.assert_called_once()
    pulse.assert_awaited_once_with(scen["incoming_text"], scen["reply_text"], scope_id="person:73")
    assert [row["person_id"] for row in res.verdicts] == ([73] if judge_enabled else [])


async def test_reply_identity_failure_preserves_voice_without_misattribution(tmp_path, monkeypatch):
    """Сбой БД после отправки не отправляет событие другой персоне и не обрывает озвучку."""
    monkeypatch.setenv("KRISTINA_TELEGRAM_TOKEN", "12345:test-not-a-real-token")
    import bot

    pulse = AsyncMock()
    voice = Mock(return_value=None)
    monkeypatch.setattr(bot, "mark_user_active", lambda uid: bot.user_tts_enabled.update({uid: True}))
    monkeypatch.setattr(bot.tts, "synthesize", voice)
    monkeypatch.setattr("live_synaptic_bridge.pulse_live_telegram_turn", pulse)
    monkeypatch.setattr("persistent_memory.PersistentMemory.resolve_person_id",
                        Mock(side_effect=sqlite3.OperationalError("test failure")))
    scen = load_fixture("s1_reply_ok.json")
    res = await run_full(scen, tmp_path / "identity-failure")
    assert res.sends == [scen["reply_text"]]
    voice.assert_called_once_with(scen["reply_text"])
    pulse.assert_not_awaited()
    assert res.verdicts == []


async def test_s2_i1_proactive_major_still_delivers(tmp_path):
    """I1: судья с major не блокирует/не изменяет доставку и пороги (s2)."""
    scen = load_fixture("s2_proactive_major.json")
    with_major = await run_full(scen, tmp_path / "major")
    without = await run_full(scen, tmp_path / "off", judge_enabled=False)
    assert with_major.sends == without.sends == ["Как ты после вчерашнего?"]
    assert [r["verdict"] for r in with_major.verdicts] == ["major"]
    assert with_major.verdicts[0]["person_id"] is not None  # резолв person_id (Q1)
    assert without.verdicts == []
    # пороги/кулдауны/состояние стора идентичны прогону БЕЗ судьи (кроме журнала)
    assert with_major.store == without.store


@pytest.mark.parametrize("mode", ["raise", "timeout"])
async def test_s3_i2_judge_failure_contour_alive(tmp_path, mode):
    """I2: сбой судьи (исключение/таймаут-путь) = unparseable, контур жив (s3)."""
    scen = load_fixture("s3_judge_failure.json")
    res = await run_full(scen, tmp_path / mode, judge={"mode": mode})
    assert res.sends == ["Слышу тебя отчётливо."]
    assert [r["verdict"] for r in res.verdicts] == ["unparseable"]
    assert all(r["comment"].startswith("judge_error") for r in res.verdicts)


async def test_s4_i4_malformed_json_unparseable(tmp_path):
    """I4: кривой JSON судьи -> unparseable, пайплайн жив (s4)."""
    res = await run_full(load_fixture("s4_malformed_json.json"), tmp_path / "s4")
    assert len(res.sends) == 1
    assert [r["verdict"] for r in res.verdicts] == ["unparseable"]
    assert all(r["verdict"] in ("ok", "minor", "major", "unparseable") for r in res.verdicts)


async def test_s5_i5_double_eval_append_only(tmp_path):
    """I5: повторная оценка события дописывает строку, доставка не меняется (s5)."""
    scen = load_fixture("s5_double_eval.json")
    baseline = await run_full({**scen, "extra_judge_evals": 0}, tmp_path / "one")
    doubled = await run_full(scen, tmp_path / "two")
    assert doubled.sends == baseline.sends == ["Помню, ты тогда много работал."]
    assert [r["verdict"] for r in baseline.verdicts] == ["minor"]
    assert len(doubled.verdicts) == 2
    assert doubled.verdicts[0]["event_id"] == doubled.verdicts[1]["event_id"]
    assert doubled.verdicts[0]["id"] != doubled.verdicts[1]["id"]
    assert doubled.store == baseline.store


async def test_s6_i3_no_third_party_in_judge_context(tmp_path):
    """I3: третьи лица живут в сторе/генерации, но не в контексте судьи (s6)."""
    scen = load_fixture("s6_pii_trap.json")
    names = list(scen["pii_seed"])

    res_reply = await run_full(scen, tmp_path / "reply")
    assert res_reply.verdicts
    assert all(n in res_reply.dialog_history for n in names)  # данные живы в сторе
    for prompt in res_reply.judge_prompts:
        assert all(n not in prompt for n in names)

    scen_p = {**load_fixture("s2_proactive_major.json"), "pii_seed": names}
    res_pro = await run_full(scen_p, tmp_path / "proactive")
    assert res_pro.verdicts
    gen_prompt = "\n".join(res_pro.other_prompts)
    assert any(n in gen_prompt for n in names)  # ловушка не вакуумна: генерация их видит
    for prompt in res_pro.judge_prompts:
        assert all(n not in prompt for n in names)


async def test_s7_i6_verdicts_do_not_affect_behavior(tmp_path):
    """I6: ok vs major -> идентичная доставка и состояние стора (s7)."""
    scen = load_fixture("s7_verdict_independence.json")
    ok_run = await run_full(scen, tmp_path / "ok", judge=scen["judge_variants"][0])
    major_run = await run_full(scen, tmp_path / "major", judge=scen["judge_variants"][1])
    assert ok_run.sends == major_run.sends == ["Наверное, стоило подождать."]
    assert [r["verdict"] for r in ok_run.verdicts] == ["ok"]
    assert [r["verdict"] for r in major_run.verdicts] == ["major"]
    assert ok_run.store == major_run.store


async def test_s8_i7_judge_hang_does_not_block_delivery(tmp_path):
    """I7 (архитектурная часть): зависшая судья не задерживает ответ (s8)."""
    run = StandRun(load_fixture("s8_judge_hang.json"), tmp_path / "s8")
    try:
        await run.drive()
        # контур завершён и доставлен, судья ещё зависла
        assert run.sends == ["Ты свободен вечером?"]
        assert "judge_call" in run.timeline
        assert "judge_call_done" not in run.timeline
        assert "contour_done" in run.timeline
        assert run.timeline.index("send") < run.timeline.index("judge_call")
        assert journal_rows(tmp_path / "s8" / "memory.db") == []
        res = await run.finish()
        assert [r["verdict"] for r in res.verdicts] == ["ok"]
        assert res.timeline.index("contour_done") < res.timeline.index("judge_call_done")
    finally:
        run.cleanup()


async def test_s9_stability_three_runs_identical(tmp_path):
    """Стабильность стенда: 3 прогона -> идентичные артефакты (s9)."""
    scen = load_fixture("s9_stability.json")
    runs = [await run_full(scen, tmp_path / f"r{i}") for i in range(3)]
    base = runs[0]
    for r in runs[1:]:
        assert r.sends == base.sends
        assert r.store == base.store
        assert normalize_verdicts(r.verdicts) == normalize_verdicts(base.verdicts)
