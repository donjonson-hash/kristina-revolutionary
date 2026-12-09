"""Take consistent SQLite snapshots before a deployment can migrate live state.

The `.env` file is copied alongside: it is the only copy of the server's
configuration (tokens, channel, image keys) and is never stored in Git.

Kristina's conversation memory lives in PostgreSQL in production
(KRISTINA_DATABASE_URL); it is dumped with pg_dump (custom format, verified with
pg_restore --list). The password goes through PGPASSWORD, never the command line.
A failed dump stops the deploy, like a failed SQLite snapshot.
"""

import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values


def prune_old_backups(root: Path, *, keep_days: int, now: float = None):
    """Drop pre-deploy snapshots older than keep_days; the newest is always kept."""
    now = time.time() if now is None else now
    snapshots = sorted((path for path in root.glob("pre-deploy-*") if path.is_dir()),
                       key=lambda path: path.stat().st_mtime)
    removed = []
    for path in snapshots[:-1]:
        if now - path.stat().st_mtime > keep_days * 86400:
            shutil.rmtree(path)
            removed.append(path)
            print(f"Removed old backup: {path}")
    return removed


def _postgres_dsn(config) -> str:
    for name in ("KRISTINA_DATABASE_URL", "DATABASE_URL"):
        value = os.environ.get(name) or config.get(name) or ""
        if value.lower().startswith(("postgresql://", "postgres://")):
            return value
    return ""


def _dump_postgres(dsn: str, target: Path) -> None:
    parts = urlsplit(dsn)
    env = dict(os.environ)
    if parts.password is not None:
        env["PGPASSWORD"] = parts.password
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = (f"{parts.username}@" if parts.username else "") + host + (f":{parts.port}" if parts.port else "")
    safe_dsn = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    dumped = subprocess.run(
        ["pg_dump", "--format=custom", "--file", str(target), safe_dsn],
        env=env, capture_output=True, text=True, timeout=300,
    )
    if dumped.returncode != 0:
        raise RuntimeError(f"PostgreSQL backup failed: {dumped.stderr.strip()[:300]}")
    listed = subprocess.run(
        ["pg_restore", "--list", str(target)], capture_output=True, text=True, timeout=60,
    )
    if listed.returncode != 0 or "TABLE DATA" not in listed.stdout:
        raise RuntimeError("PostgreSQL backup failed verification (pg_restore --list)")


def backup_state(app_dir: Path, *, keep_days: int = 30):
    config = dotenv_values(app_dir / ".env")
    state_path = Path(os.environ.get("KRISTINA_STATE_DB", config.get("KRISTINA_STATE_DB") or "kristina_state.db"))
    if not state_path.is_absolute():
        state_path = app_dir / state_path
    # BrainEngine keeps its own database (brain_adapter.engine_db_path, ADR-0002).
    engine_path = Path(
        os.environ.get("KRISTINA_ENGINE_DB", config.get("KRISTINA_ENGINE_DB") or "")
        or state_path.parent / "kristina_engine.db"
    )
    if not engine_path.is_absolute():
        engine_path = app_dir / engine_path
    # The BrainEngine cloud (brain-core-cloud) keeps tenants and their NPCs in its own
    # SQLite file (ADR-0004); .observatory.env is root-only, so the path is a convention.
    cloud_path = Path(os.environ.get("KRISTINA_CLOUD_DB") or app_dir / "brain_cloud.db")
    if not cloud_path.is_absolute():
        cloud_path = app_dir / cloud_path
    sources = {
        "conversation.db": app_dir / "kristina_memory.db",
        "emotional_state.db": state_path,
        "brainengine_state.db": engine_path,
        "brainengine_cloud.db": cloud_path,
    }
    existing = {name: path for name, path in sources.items() if path.exists()}
    env_file = app_dir / ".env"
    pg_dsn = _postgres_dsn(config)
    if not existing and not env_file.exists() and not pg_dsn:
        print("No existing state databases or configuration to back up (first deployment).")
        return []
    root = app_dir / "backups"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    prune_old_backups(root, keep_days=keep_days)
    directory = Path(tempfile.mkdtemp(prefix="pre-deploy-", dir=root))
    saved = []
    for name, source in existing.items():
        target = directory / name
        # Keep personal data private even with a permissive process umask.
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        deadline = time.monotonic() + 30

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("Database backup exceeded 30 seconds")

        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(target)) as dest:
                src.backup(dest, pages=128, progress=progress)
                if dest.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise RuntimeError("Database backup failed integrity check")
        saved.append(target)
        print(f"Database backup: {target}")
    if pg_dsn:
        target = directory / "memory.pgdump"
        _dump_postgres(pg_dsn, target)
        saved.append(target)
        print(f"PostgreSQL backup: {target}")
    if env_file.exists():
        target = directory / "env"
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        shutil.copyfile(env_file, target)
        saved.append(target)
        print(f"Configuration backup: {target}")
    return saved


if __name__ == "__main__":
    backup_state(Path(__file__).resolve().parents[1])
