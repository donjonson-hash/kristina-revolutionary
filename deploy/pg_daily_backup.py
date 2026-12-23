"""Daily backup of Kristina's memory and the BrainEngine cloud (kristina-pg-backup.timer).

The BrainEngine cloud DB (brain_cloud.db, ADR-0004: tenants and their NPCs) is
snapshotted alongside with the SQLite backup API as brain_cloud-<stamp>.db.


Uses the same verified dump as the pre-deploy backup (deploy/backup_state.py):
pg_dump custom format, checked with pg_restore --list, mode 0600, password via
PGPASSWORD. Dumps go to backups/pg-daily/ and are kept for --keep-days (14);
the newest dump is never removed, and a failed run removes nothing old.
A failure exits 1, so systemd marks the unit failed (systemctl --failed).
"""

import argparse
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import dotenv_values  # noqa: E402

from deploy.backup_state import _dump_postgres, _postgres_dsn  # noqa: E402

PREFIX = "memory-"
SUFFIX = ".pgdump"
CLOUD_PREFIX = "brain_cloud-"
CLOUD_SUFFIX = ".db"


def _prune(root: Path, pattern: str, *, keep_days: int, now: float, keep: Path) -> list:
    removed = []
    for path in root.glob(pattern):
        if path == keep:
            continue
        if now - path.stat().st_mtime > keep_days * 86400:
            path.unlink()
            removed.append(path)
    return removed


def _cloud_path(app_dir: Path) -> Path:
    path = Path(os.environ.get("KRISTINA_CLOUD_DB") or app_dir / "brain_cloud.db")
    return path if path.is_absolute() else app_dir / path


def _snapshot_sqlite(source: Path, target: Path) -> None:
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with (
        closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RuntimeError("Cloud DB snapshot failed integrity check")


def daily_backup(app_dir: Path, *, keep_days: int = 14, now: Optional[float] = None) -> Path:
    app_dir = Path(app_dir)
    dsn = _postgres_dsn(dotenv_values(app_dir / ".env"))
    cloud = _cloud_path(app_dir)
    if not dsn and not cloud.exists():
        raise LookupError("PostgreSQL memory and the BrainEngine cloud DB are not configured")
    root = app_dir / "backups" / "pg-daily"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    clock = time.time() if now is None else now
    made: list = []
    jobs = []
    if dsn:
        jobs.append((root / f"{PREFIX}{stamp}{SUFFIX}", lambda t: _dump_postgres(dsn, t), f"{PREFIX}*{SUFFIX}"))
    if cloud.exists():
        jobs.append((root / f"{CLOUD_PREFIX}{stamp}{CLOUD_SUFFIX}", lambda t: _snapshot_sqlite(cloud, t),
                     f"{CLOUD_PREFIX}*{CLOUD_SUFFIX}"))
    for target, run, pattern in jobs:
        try:
            run(target)
        except BaseException:
            target.unlink(missing_ok=True)  # never leave a half-written backup that looks valid
            raise
        for path in _prune(root, pattern, keep_days=keep_days, now=clock, keep=target):
            print(f"Removed old backup: {path}")
        print(f"Daily backup: {target} ({target.stat().st_size} bytes)")
        made.append(target)
    return made[0]


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description="Daily PostgreSQL backup of Kristina's memory")
    parser.add_argument("--app-dir", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--keep-days", type=int, default=14)
    args = parser.parse_args(argv)
    try:
        daily_backup(Path(args.app_dir), keep_days=args.keep_days)
    except LookupError as exc:
        print(f"Skipped: {exc}")
        return 0
    except Exception as exc:  # noqa: BLE001 — reported and exits non-zero for systemd
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
