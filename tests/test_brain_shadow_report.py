"""Shadow report: how often BrainEngine agrees with the legacy brain, and why it does not."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from brain_adapter import _SHADOW_DDL
from scripts.brain_shadow_report import build_report, main

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def _db(tmp_path, rows):
    path = tmp_path / "kristina_engine.db"
    with sqlite3.connect(path) as conn:
        conn.execute(_SHADOW_DDL)
        conn.executemany(
            "INSERT INTO kristina_brain_shadow (kind, scope_sha256, observed_at, legacy_action, legacy_reason,"
            " engine_action, engine_reason, agree, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return path


def _decision(hours_ago, legacy, engine, engine_reason, scope="a"):
    agree = int(engine is not None and legacy == engine)
    return ("decision", scope, (NOW - timedelta(hours=hours_ago)).isoformat(), legacy, "legacy_r",
            engine, engine_reason, agree, json.dumps({"engine_available": engine is not None}))


def _emotion(hours_ago, deltas):
    agree = int(all(abs(d) <= 0.1 for d in deltas.values()))
    return ("emotion", "a", (NOW - timedelta(hours=hours_ago)).isoformat(), None, None, None, None, agree,
            json.dumps({"deltas": deltas, "engine_available": True}))


@pytest.fixture
def db(tmp_path):
    return _db(tmp_path, [
        _decision(1, "none", "none", "quiet_hours"),
        _decision(2, "none", "none", "cooldown"),
        _decision(3, "message", "message", "strong_internal_impulse", scope="b"),
        _decision(4, "none", "message", "strong_internal_impulse"),
        _decision(5, "message", "none", "urgent_escalation_hold", scope="b"),
        _decision(6, "none", None, None),  # engine unavailable
        _decision(80, "none", "message", "strong_internal_impulse"),  # outside a 72 h window
        _emotion(1, {"energy": 0.02, "irritation": -0.05}),
        _emotion(2, {"energy": 0.30, "irritation": 0.0}),
    ])


def test_decision_agreement_and_disagreement_reasons(db):
    r = build_report(db, now=NOW)
    d = r["decisions"]
    assert d["total"] == 7 and d["engine_unavailable"] == 1
    assert d["agree"] == 3 and d["agreement_rate"] == pytest.approx(3 / 6)
    assert d["matrix"]["none->message"] == 2 and d["matrix"]["message->none"] == 1
    assert d["disagreement_engine_reasons"]["strong_internal_impulse"] == 2
    assert d["disagreement_engine_reasons"]["urgent_escalation_hold"] == 1
    assert d["engine_messages"] == 3 and d["legacy_messages"] == 2
    assert d["people"] == 2


def test_window_limits_the_observations(db):
    r = build_report(db, now=NOW, since_hours=72)
    assert r["decisions"]["total"] == 6
    assert r["window"]["since"] == (NOW - timedelta(hours=72)).isoformat()


def test_emotion_drift(db):
    e = build_report(db, now=NOW)["emotions"]
    assert e["total"] == 2 and e["within_0_1"] == 1
    assert e["mean_abs_delta"]["energy"] == pytest.approx(0.16)
    assert e["max_abs_delta"]["energy"] == pytest.approx(0.30)


def test_empty_or_missing_shadow(tmp_path):
    missing = build_report(tmp_path / "nope.db", now=NOW)
    assert missing["status"] == "no engine database"
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    assert build_report(path, now=NOW)["status"] == "no shadow observations yet"


def test_report_opens_the_database_read_only(db):
    before = db.read_bytes()
    build_report(db, now=NOW)
    assert db.read_bytes() == before


def test_cli_text_and_json(db, capsys):
    assert main(["--engine-db", str(db)]) == 0
    out = capsys.readouterr().out
    assert "agreement" in out and "strong_internal_impulse" in out
    assert main(["--engine-db", str(db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["decisions"]["total"] == 7
