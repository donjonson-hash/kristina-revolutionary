"""Deployment snapshots must include committed WAL and preserve the old schema."""

import sqlite3
from pathlib import Path

import pytest

from deploy.backup_state import backup_state


def test_backup_includes_live_wal_and_configured_state_path(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    state = tmp_path / "state with spaces.db"
    (tmp_path / ".env").write_text('KRISTINA_STATE_DB="state with spaces.db"\n')
    connections = []
    try:
        for path, value in ((tmp_path / "kristina_memory.db", "conversation"), (state, "v1")):
            conn = sqlite3.connect(path)
            connections.append(conn)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE snapshot(value TEXT)")
            conn.execute("INSERT INTO snapshot VALUES (?)", (value,))
            conn.commit()
        saved = backup_state(tmp_path)
        assert {path.name for path in saved} == {"conversation.db", "emotional_state.db", "env"}
        assert saved[0].parent.stat().st_mode & 0o777 == 0o700
        for path in saved:
            assert path.stat().st_mode & 0o777 == 0o600
        env_copy = next(path for path in saved if path.name == "env")
        assert env_copy.read_text() == 'KRISTINA_STATE_DB="state with spaces.db"\n'
        for path in saved:
            if path.name == "env":
                continue
            with sqlite3.connect(path) as conn:
                value = conn.execute("SELECT value FROM snapshot").fetchone()[0]
                assert value == ("v1" if path.name == "emotional_state.db" else "conversation")
        connections[1].execute("UPDATE snapshot SET value='v2'")
        connections[1].commit()
        with sqlite3.connect(saved[1]) as conn:
            assert conn.execute("SELECT value FROM snapshot").fetchone()[0] == "v1"
    finally:
        for conn in connections:
            conn.close()


def test_environment_path_takes_precedence_and_repeated_backups_do_not_overwrite(tmp_path, monkeypatch):
    source = tmp_path / "custom.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE snapshot(value TEXT)")
    (tmp_path / ".env").write_text("KRISTINA_STATE_DB=not-the-active-db.sqlite\n")
    monkeypatch.setenv("KRISTINA_STATE_DB", str(source))
    first = backup_state(tmp_path)
    second = backup_state(tmp_path)
    assert len(first) == len(second) == 2
    assert first[0] != second[0]
    assert first[0].exists() and second[0].exists()


def test_configuration_is_backed_up_even_without_databases(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    (tmp_path / ".env").write_text("KRISTINA_TELEGRAM_TOKEN=secret\nKRISTINA_CHANNEL_ID=-100123\n")
    saved = backup_state(tmp_path)
    assert [path.name for path in saved] == ["env"]
    assert saved[0].stat().st_mode & 0o777 == 0o600
    assert "KRISTINA_CHANNEL_ID=-100123" in saved[0].read_text()


def test_unreadable_database_fails_and_first_start_is_allowed(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    assert backup_state(tmp_path) == []
    source = tmp_path / "kristina_state.db"
    source.write_text("not sqlite")
    with pytest.raises(sqlite3.DatabaseError):
        backup_state(tmp_path)
    assert source.read_text() == "not sqlite"


def test_old_snapshots_are_pruned_but_the_newest_survives(tmp_path):
    import os
    import time
    from deploy.backup_state import prune_old_backups

    root = tmp_path / "backups"
    root.mkdir()
    now = time.time()
    ages_days = {"pre-deploy-a": 45, "pre-deploy-b": 40, "pre-deploy-c": 3}
    for name, age in ages_days.items():
        path = root / name
        path.mkdir()
        (path / "env").write_text("x")
        os.utime(path, (now - age * 86400, now - age * 86400))
    (root / "unrelated").mkdir()
    os.utime(root / "unrelated", (now - 400 * 86400, now - 400 * 86400))

    removed = prune_old_backups(root, keep_days=30, now=now)
    assert {path.name for path in removed} == {"pre-deploy-a", "pre-deploy-b"}
    assert sorted(path.name for path in root.iterdir()) == ["pre-deploy-c", "unrelated"]

    # A single ancient snapshot is never removed: it may be the only copy of .env.
    lone = root / "pre-deploy-old"
    lone.mkdir()
    os.utime(lone, (now - 400 * 86400, now - 400 * 86400))
    import shutil
    shutil.rmtree(root / "pre-deploy-c")
    assert prune_old_backups(root, keep_days=30, now=now) == []
    assert lone.exists()


def test_brainengine_database_is_backed_up_next_to_the_state_db(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.delenv("KRISTINA_ENGINE_DB", raising=False)
    for name in ("kristina_state.db", "kristina_engine.db"):
        with sqlite3.connect(tmp_path / name) as conn:
            conn.execute("CREATE TABLE snapshot(value TEXT)")
            conn.execute("INSERT INTO snapshot VALUES (?)", (name,))
    saved = backup_state(tmp_path)
    engine = next(path for path in saved if path.name == "brainengine_state.db")
    with sqlite3.connect(engine) as conn:
        assert conn.execute("SELECT value FROM snapshot").fetchone()[0] == "kristina_engine.db"


def test_configured_brainengine_database_path_is_used(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    custom = tmp_path / "engine custom.db"
    with sqlite3.connect(custom) as conn:
        conn.execute("CREATE TABLE snapshot(value TEXT)")
    monkeypatch.setenv("KRISTINA_ENGINE_DB", str(custom))
    saved = backup_state(tmp_path)
    assert "brainengine_state.db" in {path.name for path in saved}


# -- PostgreSQL memory (production: KRISTINA_DATABASE_URL) -------------------------------


def test_postgres_memory_is_dumped_with_the_password_outside_argv(tmp_path, monkeypatch):
    import subprocess

    from deploy import backup_state as mod

    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://kristina:s3cret@localhost:5432/kristina_memory")
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if cmd[0] == "pg_dump":
            target = cmd[cmd.index("--file") + 1]
            Path(target).write_bytes(b"PGDMP-fake")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "TABLE DATA public messages\n", "")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    saved = mod.backup_state(tmp_path)
    dump = next(path for path in saved if path.name == "memory.pgdump")
    assert dump.stat().st_mode & 0o777 == 0o600
    pg_dump, kw = calls[0]
    assert pg_dump[0] == "pg_dump" and "--format=custom" in pg_dump
    assert all("s3cret" not in part for part in pg_dump)  # never in the process list
    assert kw["env"]["PGPASSWORD"] == "s3cret"
    assert "postgresql://kristina@localhost:5432/kristina_memory" in pg_dump
    assert calls[1][0][0] == "pg_restore"  # the dump is verified


def test_failed_postgres_dump_stops_the_deploy(tmp_path, monkeypatch):
    import subprocess

    from deploy import backup_state as mod

    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "connection refused"))
    with pytest.raises(RuntimeError, match="PostgreSQL backup failed"):
        mod.backup_state(tmp_path)


def test_sqlite_only_setups_do_not_call_pg_dump(tmp_path, monkeypatch):
    from deploy import backup_state as mod

    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.delenv("KRISTINA_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("pg_dump must not run"))
    (tmp_path / ".env").write_text("X=1\n")
    assert {p.name for p in mod.backup_state(tmp_path)} == {"env"}


def test_real_pg_dump_roundtrip(tmp_path, monkeypatch):
    """Integration (CI postgres:16): the dump restores its table list."""
    import shutil

    from tests.pg_support import require_dsn

    dsn = require_dsn()
    if shutil.which("pg_dump") is None:
        pytest.skip("pg_dump not installed")
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS backup_probe (v text)")
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.setenv("KRISTINA_DATABASE_URL", dsn)
    from deploy.backup_state import backup_state

    saved = backup_state(tmp_path)
    assert any(path.name == "memory.pgdump" and path.stat().st_size > 0 for path in saved)


# -- BrainEngine cloud DB (ADR-0004: brain_cloud.db, separate from the bot's state) --------


def _sqlite_with(path, value):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE snapshot(value TEXT)")
        conn.execute("INSERT INTO snapshot VALUES (?)", (value,))


def test_cloud_db_is_backed_up_before_deploy(tmp_path, monkeypatch):
    for name in ("KRISTINA_STATE_DB", "KRISTINA_CLOUD_DB", "KRISTINA_DATABASE_URL", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    _sqlite_with(tmp_path / "brain_cloud.db", "tenants")
    saved = backup_state(tmp_path)
    cloud = next(path for path in saved if path.name == "brainengine_cloud.db")
    with sqlite3.connect(cloud) as conn:
        assert conn.execute("SELECT value FROM snapshot").fetchone()[0] == "tenants"
    assert cloud.stat().st_mode & 0o777 == 0o600


def test_cloud_db_path_can_be_overridden(tmp_path, monkeypatch):
    for name in ("KRISTINA_STATE_DB", "KRISTINA_DATABASE_URL", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    custom = tmp_path / "custom cloud.db"
    _sqlite_with(custom, "x")
    monkeypatch.setenv("KRISTINA_CLOUD_DB", str(custom))
    assert "brainengine_cloud.db" in {path.name for path in backup_state(tmp_path)}
