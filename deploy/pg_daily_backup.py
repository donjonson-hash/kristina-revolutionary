"""Daily PostgreSQL backup of Kristina's memory (run by kristina-pg-backup.timer).

Uses the same verified dump as the pre-deploy backup (deploy/backup_state.py):
pg_dump custom format, checked with pg_restore --list, mode 0600, password via
PGPASSWORD. Dumps go to backups/pg-daily/ and are kept for --keep-days (14);
the newest dump is never removed, and a failed run removes nothing old.
A failure exits 1, so systemd marks the unit failed (systemctl --failed).
"""

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import dotenv_values  # noqa: E402

from deploy.backup_state import _dump_postgres, _postgres_dsn  # noqa: E402

PREFIX = "memory-"
SUFFIX = ".pgdump"


def _prune(root: Path, *, keep_days: int, now: float, keep: Path) -> list:
    removed = []
    for path in root.glob(f"{PREFIX}*{SUFFIX}"):
        if path == keep:
            continue
        if now - path.stat().st_mtime > keep_days * 86400:
            path.unlink()
            removed.append(path)
    return removed


def daily_backup(app_dir: Path, *, keep_days: int = 14, now: Optional[float] = None) -> Path:
    app_dir = Path(app_dir)
    dsn = _postgres_dsn(dotenv_values(app_dir / ".env"))
    if not dsn:
        raise LookupError("PostgreSQL memory is not configured")
    root = app_dir / "backups" / "pg-daily"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = root / f"{PREFIX}{stamp}{SUFFIX}"
    try:
        _dump_postgres(dsn, target)
    except BaseException:
        target.unlink(missing_ok=True)  # never leave a half-written dump that looks valid
        raise
    for path in _prune(root, keep_days=keep_days, now=time.time() if now is None else now, keep=target):
        print(f"Removed old dump: {path}")
    print(f"PostgreSQL daily backup: {target} ({target.stat().st_size} bytes)")
    return target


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
