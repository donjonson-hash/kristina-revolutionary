"""Moving Kristina's state from the legacy brain into BrainEngine (ADR-0002, phase 3)."""

import asyncio
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dialogue_state import empty_state
from emotional_core import EmotionalCore
from identity_scope import SOMA_SCOPE
from scripts.migrate_legacy_brain_state import MigrationError, main, migrate, verify

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _session(user_id: int, chat_id: int | None = None) -> str:
    return json.dumps(["telegram", chat_id or user_id, user_id])


@pytest.fixture
def legacy(tmp_path, persistent_memory):
    """Real legacy stores: EmotionalCore (+ its 12 modes) and PersistentMemory dialogues."""
    state_db = tmp_path / "kristina_state.db"
    core = EmotionalCore(state_db, clock=lambda: NOW - timedelta(minutes=5))
    core.evolve({"user_message": False})  # persists emotional_state + kristina_modes
    with sqlite3.connect(state_db) as conn:
        conn.execute("UPDATE kristina_modes SET amplitude = 0.77 WHERE name = 'crisis_957'")
    memory = persistent_memory
    conn = memory._get_connection()
    sessions = {
        "alice_dm": _session(101),
        "alice_group": _session(101, chat_id=-5001),
        "bob_dm": _session(202),
    }
    for sid in sessions.values():
        memory.resolve_person_id(sid)

    def put(sid, **fields):
        state = empty_state()
        state.pop("delivery", None)
        state.update(fields)
        conn.execute(
            "INSERT OR REPLACE INTO dialogue_states (session_id, state_json) VALUES (?, ?)",
            (sid, json.dumps(state)),
        )

    put(sessions["alice_dm"], last_user_at=(NOW - timedelta(hours=3)).isoformat(),
        last_proactive_at=(NOW - timedelta(hours=1)).isoformat(), proactive_since_user=2)
    put(sessions["alice_group"], last_user_at=(NOW - timedelta(hours=1)).isoformat())
    put(sessions["bob_dm"], last_user_at=(NOW - timedelta(days=3)).isoformat(),
        last_proactive_at=(NOW - timedelta(days=2)).isoformat(), proactive_since_user=1)
    put('["telegram", 9, ""]', last_user_at=NOW.isoformat())  # anonymous: never migrated
    conn.commit()
    return {
        "state_db": state_db,
        "memory_db": Path(memory.db_path),
        "engine_db": tmp_path / "kristina_engine.db",
        "core": core,
        "person": {name: memory.resolve_person_id(sid) for name, sid in sessions.items()},
    }


def _run(legacy, **kw):
    return asyncio.run(migrate(legacy["state_db"], legacy["memory_db"], legacy["engine_db"], now=NOW, **kw))


async def _engine_store(path):
    from kristina_brain import AsyncSQLiteStateStore

    store = AsyncSQLiteStateStore(str(path))
    await store.initialize()
    return store


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_soul_and_relationships_are_moved(legacy):
    report = _run(legacy)
    assert report.dry_run is False and report.persons == 2

    async def check():
        store = await _engine_store(legacy["engine_db"])
        try:
            fast = await store.load_fast_state(SOMA_SCOPE)
            assert fast["state"] == pytest.approx(legacy["core"].state)
            modes = await store.load_modes(SOMA_SCOPE)
            assert len(modes) == 12 and modes["crisis_957"]["amplitude"] == pytest.approx(0.77)
            alice = await store.get_proactive_schedule(f"person:{legacy['person']['alice_dm']}")
            # the latest contact over all of a person's chats
            assert alice.last_user_activity == NOW - timedelta(hours=1)
            assert alice.last_proactive_at == NOW - timedelta(hours=1)
            assert alice.proactive_count_24h == 2
            bob = await store.get_proactive_schedule(f"person:{legacy['person']['bob_dm']}")
            assert bob.proactive_count_24h == 0  # last proactive older than 24 h
            soul = await store.get_proactive_schedule(SOMA_SCOPE)
            assert soul.last_user_activity == NOW - timedelta(hours=1)  # last contact with anyone
        finally:
            await store.close()

    asyncio.run(check())


def test_dry_run_writes_nothing_and_legacy_is_read_only(legacy):
    before = {k: _digest(legacy[k]) for k in ("state_db", "memory_db")}
    report = _run(legacy, dry_run=True)
    assert report.dry_run is True and report.persons == 2
    assert not legacy["engine_db"].exists()
    _run(legacy)
    assert {k: _digest(legacy[k]) for k in ("state_db", "memory_db")} == before


def test_refuses_to_overwrite_a_living_engine_soul(legacy):
    _run(legacy)
    with pytest.raises(MigrationError, match="already has"):
        _run(legacy)
    assert _run(legacy, force=True).persons == 2


def test_verify_matches_after_migration_and_detects_drift(legacy):
    assert asyncio.run(verify(legacy["state_db"], legacy["memory_db"], legacy["engine_db"], now=NOW)) != []
    _run(legacy)
    assert asyncio.run(verify(legacy["state_db"], legacy["memory_db"], legacy["engine_db"], now=NOW)) == []
    with sqlite3.connect(legacy["state_db"]) as conn:
        conn.execute("UPDATE kristina_modes SET amplitude = 0.10 WHERE name = 'crisis_957'")
    problems = asyncio.run(verify(legacy["state_db"], legacy["memory_db"], legacy["engine_db"], now=NOW))
    assert any("crisis_957" in p for p in problems)


def test_rejects_a_legacy_state_the_engine_cannot_represent(legacy):
    with sqlite3.connect(legacy["state_db"]) as conn:
        payload = json.loads(conn.execute("SELECT payload FROM emotional_state WHERE id = 1").fetchone()[0])
        payload["state"]["mystery_axis"] = 0.5
        conn.execute("UPDATE emotional_state SET payload = ? WHERE id = 1", (json.dumps(payload),))
    with pytest.raises(MigrationError, match="axes"):
        _run(legacy)
    assert not legacy["engine_db"].exists()


def test_cli_exit_codes(legacy, capsys):
    args = ["--state-db", str(legacy["state_db"]), "--memory-db", str(legacy["memory_db"]),
            "--engine-db", str(legacy["engine_db"])]
    assert main(args + ["--dry-run"]) == 0
    assert "persons: 2" in capsys.readouterr().out
    assert main(args + ["--verify-only"]) == 1
    assert main(args) == 0
    assert main(args + ["--verify-only"]) == 0
    assert main(args) == 2  # refuses a second run without --force


def test_reads_the_production_postgres_memory(tmp_path, monkeypatch):
    """Production memory lives in PostgreSQL (KRISTINA_DATABASE_URL); runs in CI."""
    from tests.pg_support import require_dsn, reset_schema

    dsn = require_dsn()
    reset_schema(dsn)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", dsn)
    from persistent_memory import PersistentMemory

    memory = PersistentMemory(db_path="ignored-for-pg")
    try:
        conn = memory._get_connection()
        for user in (301, 302):
            sid = _session(user)
            memory.resolve_person_id(sid)
            state = empty_state()
            state.pop("delivery", None)
            state["last_user_at"] = (NOW - timedelta(hours=2)).isoformat()
            conn.execute("INSERT INTO dialogue_states (session_id, state_json) VALUES (?, ?)", (sid, json.dumps(state)))
        conn.commit()
    finally:
        memory.close()
    state_db = tmp_path / "kristina_state.db"
    EmotionalCore(state_db, clock=lambda: NOW).evolve({"user_message": False})
    engine_db = tmp_path / "kristina_engine.db"
    report = asyncio.run(migrate(state_db, None, engine_db, now=NOW, memory_dsn=dsn))
    assert report.persons == 2
    assert asyncio.run(verify(state_db, None, engine_db, now=NOW, memory_dsn=dsn)) == []
