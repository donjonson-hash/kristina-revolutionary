"""Этап D · Пины LLM-судьи (advisory) — инварианты I2–I6.

Спецификация: docs/judge-advisory-spec.md.
ЖЁСТКОЕ ПРАВИЛО: судья только журналирует; доставка/пороги/обучение его
игнорируют (I6), любая ошибка судьи живёт внутри журнала (I2).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from judge_advisory import (
    JUDGE_SYSTEM,
    UNPARSEABLE,
    build_user_payload,
    parse_verdict,
    run_judge,
)
from persistent_memory import PersistentMemory


class _FakeLLM:
    """complete_fn: фиксированный ответ или исключение."""

    def __init__(self, raw: str | None = None, exc: Exception | None = None, delay: float = 0.0) -> None:
        self.raw = raw
        self.exc = exc
        self.delay = delay
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.raw or ""


class _FakeStore:
    """Только insert_judge_verdict — пин I6 (никаких других обращений)."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[dict[str, Any]] = []
        self.calls: list[str] = []

    def insert_judge_verdict(self, **kwargs: Any) -> int:
        self.calls.append("insert_judge_verdict")
        if self.fail:
            raise RuntimeError("store down")
        self.rows.append(kwargs)
        return len(self.rows)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- I4: контракт формы -------------------------------------------------

def test_parse_verdict_valid() -> None:
    assert parse_verdict('{"verdict": "ok", "score": 0.8, "comment": "уместно"}') == ("ok", 0.8, "уместно")
    assert parse_verdict('{"verdict": "MINOR", "score": 2.0, "comment": ""}')[0] == "minor"
    v, s, _ = parse_verdict('{"verdict": "major", "score": 2.0, "comment": "x"}')
    assert (v, s) == ("major", 1.0)  # score клампится в [0,1]


def test_parse_verdict_unparseable_shapes() -> None:
    for raw in ("мусор без json", '{"verdict": "нет"', "[]", '{"verdict": "ok-ish"}', "{}", None):
        verdict, score, comment = parse_verdict(raw)  # type: ignore[arg-type]
        assert verdict == UNPARSEABLE
        assert score == 0.0
        assert comment


# --- I2: сбой судьи живёт внутри журнала --------------------------------

def test_judge_success_records_verdict() -> None:
    llm = _FakeLLM('{"verdict": "minor", "score": 0.55, "comment": "тон"}')
    store = _FakeStore()
    v = _run(run_judge(llm.complete, q_type="reply", event_id="e1", person_id=7,
                       context_text="КОНТЕКСТ", store=store))
    assert (v.verdict, v.score) == ("minor", 0.55)
    assert store.rows and store.rows[0]["event_id"] == "e1"
    # I3: контекст ушёл судье verbatim (судья ничего не добавляет)
    assert "КОНТЕКСТ" in llm.calls[0][1]
    assert llm.calls[0][0] == JUDGE_SYSTEM


def test_judge_llm_failure_falls_back() -> None:
    llm = _FakeLLM(exc=RuntimeError("провайдер упал"))
    store = _FakeStore()
    v = _run(run_judge(llm.complete, q_type="proactive", event_id="e2", person_id=None,
                       context_text="x", store=store))
    assert v.verdict == UNPARSEABLE
    assert store.rows and store.rows[0]["verdict"] == UNPARSEABLE


def test_judge_timeout_falls_back() -> None:
    llm = _FakeLLM(raw='{"verdict": "ok", "score": 1.0, "comment": ""}', delay=0.4)
    store = _FakeStore()
    v = _run(run_judge(llm.complete, q_type="reply", event_id="e3", person_id=1,
                       context_text="x", store=store, timeout_s=0.05))
    assert v.verdict == UNPARSEABLE
    assert store.rows  # запись в журнал состоялась


def test_judge_store_failure_does_not_raise() -> None:
    llm = _FakeLLM('{"verdict": "major", "score": 0.1, "comment": "выдумка"}')
    store = _FakeStore(fail=True)
    v = _run(run_judge(llm.complete, q_type="reply", event_id="e4", person_id=1,
                       context_text="x", store=store))
    assert v.verdict == "major"  # оценка возвращается, падение стора не роняет вызов
    assert store.calls == ["insert_judge_verdict"]


def test_judge_bad_json_from_llm_is_unparseable() -> None:
    llm = _FakeLLM("думаю, что ответ уместен")
    v = _run(run_judge(llm.complete, q_type="reply", event_id="e5", person_id=1,
                       context_text="x", store=None))
    assert v.verdict == UNPARSEABLE


# --- I5: append-only журнал --------------------------------------------

def test_judge_verdicts_append_only(tmp_path: Path) -> None:
    mem = PersistentMemory(db_path=str(tmp_path / "mem.db"))
    llm = _FakeLLM('{"verdict": "ok", "score": 0.9, "comment": "хорошо"}')
    _run(run_judge(llm.complete, q_type="reply", event_id="dup", person_id=3,
                   context_text="x", store=mem))
    _run(run_judge(llm.complete, q_type="reply", event_id="dup", person_id=3,
                   context_text="x", store=mem))
    rows = mem.get_judge_verdicts("dup")
    assert len(rows) == 2  # повторная оценка дописывает, ничего не переписывает
    assert rows[0]["id"] != rows[1]["id"]
    assert all(r["verdict"] == "ok" for r in rows)


def test_judge_verdict_schema_parity_sqlite(tmp_path: Path) -> None:
    """DDL-паритет: колонки совпадают с PG-схемой (schema_pg.py)."""
    mem = PersistentMemory(db_path=str(tmp_path / "mem.db"))
    conn = mem._get_connection()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(judge_verdicts)")}
    assert {"id", "person_id", "event_id", "q_type", "verdict", "score",
            "comment", "created_at"} <= cols


# --- I3/I6: контекст и границы влияния ---------------------------------

def test_user_payload_passthrough_no_pii_added() -> None:
    ctx = "person:77 сказал «привет»; ответ: «доброе утро»"
    payload = build_user_payload("reply", ctx)
    assert ctx in payload  # контекст передаётся verbatim, судья ничего не добавляет
    # I6-контракт: судья вызывается только через run_judge и пишет только журнал
    store = _FakeStore()
    llm = _FakeLLM('{"verdict": "ok", "score": 1.0, "comment": ""}')
    _run(run_judge(llm.complete, q_type="reply", event_id="e6", person_id=77,
                   context_text=ctx, store=store))
    assert store.calls == ["insert_judge_verdict"]


def test_judge_system_treats_templateness_as_weighted_defect() -> None:
    """Шаблонность — явный дефект с весом (слепая зона пилота: шаблон -> ok 0.8)."""
    assert "ШАБЛОННОСТЬ" in JUDGE_SYSTEM
    assert "минимум minor" in JUDGE_SYSTEM
    assert "minor — шероховатость или шаблонность" in JUDGE_SYSTEM
    assert "полная шаблонность" in JUDGE_SYSTEM
