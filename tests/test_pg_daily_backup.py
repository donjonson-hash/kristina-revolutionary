"""Daily PostgreSQL backup (systemd timer): naming, rotation, failure visibility."""

import os
import time
from configparser import ConfigParser
from pathlib import Path

import pytest

from deploy import pg_daily_backup as mod

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


def _fake_dump(calls):
    def dump(dsn, target):
        calls.append((dsn, target))
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"PGDMP")
        os.close(fd)
    return dump


def test_dumps_into_a_private_daily_directory(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.setattr(mod, "_dump_postgres", _fake_dump(calls))
    target = mod.daily_backup(tmp_path)
    assert target.parent == tmp_path / "backups" / "pg-daily"
    assert target.name.startswith("memory-") and target.suffix == ".pgdump"
    assert target.parent.stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o600
    assert calls[0][0] == "postgresql://k:p@localhost/m"


def test_rotation_keeps_recent_dumps_and_always_the_newest(tmp_path, monkeypatch):
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.setattr(mod, "_dump_postgres", _fake_dump([]))
    root = tmp_path / "backups" / "pg-daily"
    root.mkdir(parents=True)
    now = time.time()
    for days in (20, 15, 3):
        old = root / f"memory-old-{days}.pgdump"
        old.write_bytes(b"x")
        os.utime(old, (now - days * 86400, now - days * 86400))
    unrelated = root / "notes.txt"
    unrelated.write_text("keep me")
    os.utime(unrelated, (now - 90 * 86400, now - 90 * 86400))
    newest = mod.daily_backup(tmp_path, keep_days=14, now=now)
    names = sorted(p.name for p in root.iterdir())
    assert "memory-old-20.pgdump" not in names and "memory-old-15.pgdump" not in names
    assert "memory-old-3.pgdump" in names and newest.name in names and "notes.txt" in names


def test_never_deletes_the_only_dump_even_if_old(tmp_path, monkeypatch):
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")

    def failing(dsn, target):
        raise RuntimeError("PostgreSQL backup failed: boom")

    monkeypatch.setattr(mod, "_dump_postgres", failing)
    root = tmp_path / "backups" / "pg-daily"
    root.mkdir(parents=True)
    only = root / "memory-20260101-000000.pgdump"
    only.write_bytes(b"x")
    os.utime(only, (1, 1))
    with pytest.raises(RuntimeError):
        mod.daily_backup(tmp_path, keep_days=14)
    assert only.exists()  # a failed run prunes nothing


def test_failed_partial_dump_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")

    def partial(dsn, target):
        Path(target).write_bytes(b"half")
        raise RuntimeError("PostgreSQL backup failed: disk full")

    monkeypatch.setattr(mod, "_dump_postgres", partial)
    with pytest.raises(RuntimeError):
        mod.daily_backup(tmp_path)
    assert list((tmp_path / "backups" / "pg-daily").glob("*.pgdump")) == []


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KRISTINA_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert mod.main(["--app-dir", str(tmp_path)]) == 0  # no PostgreSQL: nothing to do
    assert "not configured" in capsys.readouterr().out
    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.setattr(mod, "_dump_postgres", lambda dsn, target: (_ for _ in ()).throw(RuntimeError("boom")))
    assert mod.main(["--app-dir", str(tmp_path)]) == 1  # systemd marks the unit failed


def test_systemd_units_run_unprivileged_and_catch_up_missed_runs():
    service = ConfigParser(strict=False)
    service.read(DEPLOY / "kristina-pg-backup.service")
    assert service["Service"]["User"] == "kristina" and service["Service"]["Type"] == "oneshot"
    assert service["Service"]["UMask"] == "0077"
    assert "deploy/pg_daily_backup.py" in service["Service"]["ExecStart"]
    timer = ConfigParser(strict=False)
    timer.read(DEPLOY / "kristina-pg-backup.timer")
    assert timer["Timer"]["Persistent"] == "true"
    assert timer["Timer"]["OnCalendar"].startswith("*-*-*")
    assert timer["Install"]["WantedBy"] == "timers.target"
    deploy_sh = (DEPLOY / "deploy.sh").read_text()
    assert "kristina-pg-backup.timer" in deploy_sh and "enable --now kristina-pg-backup.timer" in deploy_sh


def test_daily_backup_also_snapshots_the_cloud_db(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.delenv("KRISTINA_CLOUD_DB", raising=False)
    monkeypatch.setattr(mod, "_dump_postgres", _fake_dump([]))
    with sqlite3.connect(tmp_path / "brain_cloud.db") as conn:
        conn.execute("CREATE TABLE brain_tenants(tenant_id TEXT)")
        conn.execute("INSERT INTO brain_tenants VALUES ('studio')")
    mod.daily_backup(tmp_path)
    clouds = list((tmp_path / "backups" / "pg-daily").glob("brain_cloud-*.db"))
    assert len(clouds) == 1 and clouds[0].stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(clouds[0]) as conn:
        assert conn.execute("SELECT tenant_id FROM brain_tenants").fetchone()[0] == "studio"


def test_cloud_snapshots_rotate_like_dumps(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setenv("KRISTINA_DATABASE_URL", "postgresql://k:p@localhost/m")
    monkeypatch.setattr(mod, "_dump_postgres", _fake_dump([]))
    sqlite3.connect(tmp_path / "brain_cloud.db").close()
    root = tmp_path / "backups" / "pg-daily"
    root.mkdir(parents=True)
    old = root / "brain_cloud-20260101-000000.db"
    old.write_bytes(b"x")
    os.utime(old, (1, 1))
    mod.daily_backup(tmp_path, keep_days=14)
    assert not old.exists()
    assert len(list(root.glob("brain_cloud-*.db"))) == 1


def test_daily_cloud_snapshot_without_postgres(tmp_path, monkeypatch, capsys):
    import sqlite3

    monkeypatch.delenv("KRISTINA_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    sqlite3.connect(tmp_path / "brain_cloud.db").close()
    assert mod.main(["--app-dir", str(tmp_path)]) == 0
    assert list((tmp_path / "backups" / "pg-daily").glob("brain_cloud-*.db"))
