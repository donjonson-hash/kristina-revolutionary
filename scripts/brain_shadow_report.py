"""
Shadow report for the BrainEngine migration (ADR-0002, phase 4).

Reads ``kristina_brain_shadow`` from the engine database read-only and answers:
how often does the engine agree with the legacy brain on "write first or stay
silent", where does it disagree and why (the engine's reason), and how far do the
soul's emotions drift between the two brains.

Usage (on the server, from the app directory):

    sudo -u kristina venv/bin/python scripts/brain_shadow_report.py
    sudo -u kristina venv/bin/python scripts/brain_shadow_report.py --since-hours 24 --json

Notes for reading it:
- "legacy->engine" counts decisions as legacy action -> engine action.
- Scopes are hashed in the table; "people" counts distinct hashes.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def build_report(engine_db: Path, *, now: Optional[datetime] = None, since_hours: Optional[float] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=since_hours) if since_hours else None
    report: dict[str, Any] = {"window": {"since": since.isoformat() if since else None, "until": now.isoformat()}}
    engine_db = Path(engine_db)
    if not engine_db.exists():
        report["status"] = "no engine database"
        return report
    with _ro(engine_db) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kristina_brain_shadow'"
        ).fetchone()
        rows = [] if not has_table else [dict(r) for r in conn.execute(
            "SELECT kind, scope_sha256, observed_at, legacy_action, legacy_reason, engine_action,"
            " engine_reason, agree, detail_json FROM kristina_brain_shadow ORDER BY id"
        )]
    if since is not None:
        rows = [r for r in rows if datetime.fromisoformat(r["observed_at"]) >= since]
    if not rows:
        report["status"] = "no shadow observations yet"
        return report
    report["status"] = "ok"

    decisions = [r for r in rows if r["kind"] == "decision"]
    available = [r for r in decisions if r["engine_action"] is not None]
    agree = sum(1 for r in available if r["agree"])
    matrix = Counter(f"{r['legacy_action']}->{r['engine_action']}" for r in available)
    disagreements = [r for r in available if not r["agree"]]
    report["decisions"] = {
        "total": len(decisions),
        "engine_unavailable": len(decisions) - len(available),
        "agree": agree,
        "agreement_rate": (agree / len(available)) if available else None,
        "matrix": dict(matrix),
        "legacy_messages": sum(1 for r in available if r["legacy_action"] == "message"),
        "engine_messages": sum(1 for r in available if r["engine_action"] == "message"),
        "disagreement_engine_reasons": dict(Counter(r["engine_reason"] for r in disagreements).most_common()),
        "disagreement_legacy_reasons": dict(Counter(r["legacy_reason"] for r in disagreements).most_common()),
        "people": len({r["scope_sha256"] for r in decisions}),
    }

    emotions = [r for r in rows if r["kind"] == "emotion"]
    sums: dict[str, float] = defaultdict(float)
    peaks: dict[str, float] = defaultdict(float)
    counted = 0
    for r in emotions:
        deltas = json.loads(r["detail_json"] or "{}").get("deltas") or {}
        if not deltas:
            continue
        counted += 1
        for axis, value in deltas.items():
            sums[axis] += abs(float(value))
            peaks[axis] = max(peaks[axis], abs(float(value)))
    report["emotions"] = {
        "total": len(emotions),
        "within_0_1": sum(1 for r in emotions if r["agree"]),
        "mean_abs_delta": {k: round(v / counted, 4) for k, v in sorted(sums.items())} if counted else {},
        "max_abs_delta": {k: round(v, 4) for k, v in sorted(peaks.items())},
    }
    return report


def _text(report: dict[str, Any]) -> str:
    w = report["window"]
    lines = [f"window: {w['since'] or 'all'} .. {w['until']}", f"status: {report['status']}"]
    if report["status"] != "ok":
        return "\n".join(lines)
    d = report["decisions"]
    rate = "n/a" if d["agreement_rate"] is None else f"{d['agreement_rate']:.0%}"
    lines += [
        "",
        f"decisions: {d['total']} ({d['people']} people), engine unavailable: {d['engine_unavailable']}",
        f"agreement (write/silent): {d['agree']} = {rate}",
        f"would write: legacy {d['legacy_messages']}, engine {d['engine_messages']}",
        "legacy->engine: " + ", ".join(f"{k} {v}" for k, v in sorted(d["matrix"].items())),
        "engine reasons when disagreeing: "
        + (", ".join(f"{k} {v}" for k, v in d["disagreement_engine_reasons"].items()) or "-"),
        "legacy reasons when disagreeing: "
        + (", ".join(f"{k} {v}" for k, v in d["disagreement_legacy_reasons"].items()) or "-"),
    ]
    e = report["emotions"]
    lines += [
        "",
        f"emotion turns: {e['total']}, all axes within 0.1: {e['within_0_1']}",
        "mean |engine - legacy|: " + (", ".join(f"{k} {v}" for k, v in e["mean_abs_delta"].items()) or "-"),
        "max  |engine - legacy|: " + (", ".join(f"{k} {v}" for k, v in e["max_abs_delta"].items()) or "-"),
    ]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    from brain_adapter import engine_db_path

    parser = argparse.ArgumentParser(description="BrainEngine shadow report (read-only)")
    parser.add_argument("--engine-db", default=None, help="default: brain_adapter.engine_db_path()")
    parser.add_argument("--since-hours", type=float, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = build_report(Path(args.engine_db or engine_db_path()), since_hours=args.since_hours)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else _text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
