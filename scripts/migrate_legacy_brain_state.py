"""
Move Kristina's state from the legacy in-repo brain into BrainEngine (ADR-0002, phase 3).

What is moved (one soul, many relationships):

- the soul ``kristina:core``: the 7 fast emotions (``emotional_state``) and the
  12 slow modes (``kristina_modes``) from ``KRISTINA_STATE_DB``;
- every person ``person:{id}``: last message, last proactive message and the
  proactive count of the last 24 h, merged over all of the person's chats
  (``dialogue_states`` + ``person_accounts`` in the memory store: PostgreSQL when
  ``KRISTINA_DATABASE_URL``/``DATABASE_URL`` is a ``postgresql://`` DSN, as in
  production, otherwise the SQLite memory DB);
- the soul's contact log: the last message from anyone.

Not moved, on purpose: synapse graphs (the legacy loop never trained them, so
they are factory weights) and the legacy narrative ``recent_experiences``
(a different format; the engine starts its own).

Safety: the legacy stores are only read (SQLite ``mode=ro``; PostgreSQL SELECTs
in a transaction that is rolled back, without the memory schema bootstrap). Everything is read and
validated before the engine database is created. A second run refuses to
overwrite a soul that already lives in the engine unless ``--force``.

Usage (on the server, from the app directory, with the bot's environment):

    python scripts/migrate_legacy_brain_state.py --dry-run
    python scripts/migrate_legacy_brain_state.py
    python scripts/migrate_legacy_brain_state.py --verify-only

Exit codes: 0 ok, 1 verification found differences, 2 refused or invalid input.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from identity_scope import SOMA_SCOPE, person_scope  # noqa: E402
from persistent_memory import parse_account  # noqa: E402

TOLERANCE = 1e-9


class MigrationError(RuntimeError):
    """Refused or invalid input; nothing was written."""


@dataclass
class LegacySnapshot:
    soul_state: dict[str, float]
    soul_updated_at: str
    modes: list[dict[str, Any]]
    persons: dict[str, dict[str, Any]] = field(default_factory=dict)
    sessions_skipped: int = 0
    last_contact_any: Optional[datetime] = None


@dataclass
class Report:
    dry_run: bool
    persons: int
    sessions_skipped: int
    modes: int
    engine_db: str

    def lines(self) -> list[str]:
        return [
            f"mode: {'dry-run (nothing written)' if self.dry_run else 'migrated'}",
            f"soul: {SOMA_SCOPE} (7 emotions, {self.modes} modes)",
            f"persons: {self.persons}",
            f"sessions skipped (anonymous or unknown person): {self.sessions_skipped}",
            f"engine db: {self.engine_db}",
        ]


def _ro(path: Path) -> sqlite3.Connection:
    if not Path(path).exists():
        raise MigrationError(f"legacy database not found: {path}")
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _postgres_dsn() -> Optional[str]:
    dsn = os.getenv("KRISTINA_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    return dsn if dsn.lower().startswith(("postgresql://", "postgres://")) else None


@contextlib.contextmanager
def _memory(memory_db: Optional[Path], memory_dsn: Optional[str]) -> Iterator[Any]:
    """Read-only connection to the bot's memory store (SQLite file or PostgreSQL)."""
    if memory_dsn:
        from database.pg_sync_facade import PGSyncFacade

        facade = PGSyncFacade(memory_dsn, max_size=1)
        facade.open(wait=True)
        conn = facade.connection()
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.rollback()
            conn.close()
            facade.close()
        return
    if memory_db is None:
        raise MigrationError("no memory store: pass --memory-db or set KRISTINA_DATABASE_URL")
    conn = _ro(memory_db)
    try:
        yield conn
    finally:
        conn.close()


def _ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    dt = datetime.fromisoformat(str(value))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def read_legacy(
    state_db: Path, memory_db: Optional[Path], *, now: datetime, memory_dsn: Optional[str] = None
) -> LegacySnapshot:
    from kristina_brain.emotions import FAST_STATE_KEYS
    from kristina_brain.modes import DEFAULT_MODE_DEFINITIONS

    with _ro(state_db) as conn:
        row = conn.execute("SELECT payload FROM emotional_state WHERE id = 1").fetchone()
        if row is None:
            raise MigrationError("legacy emotional_state is empty: nothing to migrate")
        payload = json.loads(row["payload"])
        state = {k: float(v) for k, v in payload["state"].items()}
        if set(state) != set(FAST_STATE_KEYS):
            raise MigrationError(
                f"legacy emotion axes {sorted(state)} differ from the engine's {sorted(FAST_STATE_KEYS)}"
            )
        modes = [dict(r) for r in conn.execute(
            "SELECT name, baseline, amplitude, phase, half_life_hours, updated_at FROM kristina_modes"
        )]
    unknown = sorted({m["name"] for m in modes} - set(DEFAULT_MODE_DEFINITIONS))
    if unknown:
        raise MigrationError(f"legacy modes unknown to the engine: {unknown}")

    snap = LegacySnapshot(soul_state=state, soul_updated_at=str(payload["last_update"]), modes=modes)
    with _memory(memory_db, memory_dsn) as conn:
        for row in conn.execute("SELECT session_id, state_json FROM dialogue_states").fetchall():
            account = parse_account(row["session_id"])
            found = None
            if account is not None:
                found = conn.execute(
                    "SELECT person_id FROM person_accounts WHERE provider = ? AND external_id = ?",
                    account,
                ).fetchone()
            if found is None:
                snap.sessions_skipped += 1
                continue
            dialogue = json.loads(row["state_json"])
            scope = person_scope(int(found["person_id"]))
            agg = snap.persons.setdefault(
                scope, {"last_user_activity": None, "last_proactive_at": None, "proactive_count_24h": 0}
            )
            user_at = _ts(dialogue.get("last_user_at"))
            proactive_at = _ts(dialogue.get("last_proactive_at"))
            if user_at and (agg["last_user_activity"] is None or user_at > agg["last_user_activity"]):
                agg["last_user_activity"] = user_at
            if proactive_at and (agg["last_proactive_at"] is None or proactive_at > agg["last_proactive_at"]):
                agg["last_proactive_at"] = proactive_at
            if proactive_at and now - proactive_at < timedelta(hours=24):
                agg["proactive_count_24h"] += int(dialogue.get("proactive_since_user") or 0)
    contacts = [p["last_user_activity"] for p in snap.persons.values() if p["last_user_activity"]]
    snap.last_contact_any = max(contacts) if contacts else None
    return snap


def _path(value: Optional[Path]) -> Optional[Path]:
    return Path(value) if value is not None else None


async def _open_engine(engine_db: Path) -> Any:
    from kristina_brain import AsyncSQLiteStateStore

    store = AsyncSQLiteStateStore(str(engine_db))
    await store.initialize()
    return store


async def migrate(
    state_db: Path, memory_db: Optional[Path], engine_db: Path, *, now: Optional[datetime] = None,
    dry_run: bool = False, force: bool = False, memory_dsn: Optional[str] = None,
) -> Report:
    from kristina_brain.state_store import ProactiveScheduleRecord

    now = now or datetime.now(timezone.utc)
    # validate before touching the engine
    snap = read_legacy(Path(state_db), _path(memory_db), now=now, memory_dsn=memory_dsn)
    report = Report(dry_run=dry_run, persons=len(snap.persons), sessions_skipped=snap.sessions_skipped,
                    modes=len(snap.modes), engine_db=str(engine_db))
    if dry_run:
        return report

    store = await _open_engine(Path(engine_db))
    try:
        if not force and await store.load_fast_state(SOMA_SCOPE) is not None:
            raise MigrationError(
                f"the engine already has a soul in {SOMA_SCOPE}; it may have lived since. Use --force to overwrite."
            )
        await store.save_fast_state_atomic(
            SOMA_SCOPE,
            {"state": snap.soul_state, "updated_at": snap.soul_updated_at, "recent_experiences": []},
        )
        await store.upsert_modes_atomic(SOMA_SCOPE, snap.modes)
        for scope, p in snap.persons.items():
            await store.upsert_proactive_schedule(ProactiveScheduleRecord(
                scope_id=scope,
                last_user_activity=p["last_user_activity"],
                last_proactive_at=p["last_proactive_at"],
                next_opportunity_at=None,
                proactive_count_24h=p["proactive_count_24h"],
            ))
        soul = await store.get_proactive_schedule(SOMA_SCOPE)
        await store.upsert_proactive_schedule(ProactiveScheduleRecord(
            scope_id=SOMA_SCOPE,
            last_user_activity=snap.last_contact_any,
            last_proactive_at=soul.last_proactive_at,
            next_opportunity_at=soul.next_opportunity_at,
            proactive_count_24h=soul.proactive_count_24h,
        ))
    finally:
        await store.close()
    return report


async def verify(
    state_db: Path, memory_db: Optional[Path], engine_db: Path, *, now: Optional[datetime] = None,
    memory_dsn: Optional[str] = None,
) -> list[str]:
    """Differences between the legacy state and the engine (empty list = identical)."""
    now = now or datetime.now(timezone.utc)
    if not Path(engine_db).exists():
        return [f"engine db not found: {engine_db}"]
    snap = read_legacy(Path(state_db), _path(memory_db), now=now, memory_dsn=memory_dsn)
    problems: list[str] = []
    store = await _open_engine(Path(engine_db))
    try:
        fast = await store.load_fast_state(SOMA_SCOPE)
        if fast is None:
            return [f"no soul in {SOMA_SCOPE}"]
        for axis, value in snap.soul_state.items():
            got = float(fast["state"].get(axis, float("nan")))
            if not abs(got - value) <= TOLERANCE:
                problems.append(f"emotion {axis}: legacy {value} engine {got}")
        modes = await store.load_modes(SOMA_SCOPE)
        for m in snap.modes:
            row = modes.get(m["name"])
            for key in ("baseline", "amplitude"):
                if row is None or not abs(float(row[key]) - float(m[key])) <= TOLERANCE:
                    problems.append(f"mode {m['name']}.{key}: legacy {m[key]} engine {row and row[key]}")
        for scope, p in snap.persons.items():
            rec = await store.get_proactive_schedule(scope)
            for key in ("last_user_activity", "last_proactive_at", "proactive_count_24h"):
                if getattr(rec, key) != p[key]:
                    problems.append(f"{scope}.{key}: legacy {p[key]} engine {getattr(rec, key)}")
        soul = await store.get_proactive_schedule(SOMA_SCOPE)
        if soul.last_user_activity != snap.last_contact_any:
            problems.append(f"{SOMA_SCOPE}.last_user_activity: legacy {snap.last_contact_any} engine {soul.last_user_activity}")
    finally:
        await store.close()
    return problems


def main(argv: Optional[list[str]] = None) -> int:
    from brain_adapter import engine_db_path

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--state-db", default=os.getenv("KRISTINA_STATE_DB", "kristina_state.db"))
    parser.add_argument("--memory-db", default=None,
                        help="SQLite memory DB; default: PostgreSQL from KRISTINA_DATABASE_URL, else kristina_memory.db")
    parser.add_argument("--engine-db", default=None, help="default: brain_adapter.engine_db_path()")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="read and validate only; write nothing")
    mode.add_argument("--verify-only", action="store_true", help="compare the engine with the legacy state")
    parser.add_argument("--force", action="store_true", help="overwrite a soul that already lives in the engine")
    args = parser.parse_args(argv)
    engine_db = Path(args.engine_db or engine_db_path())
    memory_dsn = None if args.memory_db else _postgres_dsn()
    memory_db = Path(args.memory_db) if args.memory_db else (None if memory_dsn else Path("kristina_memory.db"))
    print(f"memory store: {'postgresql (read-only)' if memory_dsn else memory_db}")
    try:
        if args.verify_only:
            problems = asyncio.run(verify(Path(args.state_db), memory_db, engine_db, memory_dsn=memory_dsn))
            for line in problems:
                print(f"DIFF {line}")
            print("RESULT: OK" if not problems else f"RESULT: {len(problems)} differences")
            return 0 if not problems else 1
        report = asyncio.run(migrate(Path(args.state_db), memory_db, engine_db,
                                     dry_run=args.dry_run, force=args.force, memory_dsn=memory_dsn))
        print("\n".join(report.lines()))
        return 0
    except MigrationError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
