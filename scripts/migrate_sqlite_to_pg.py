#!/usr/bin/env python3
"""Migrate ``kristina_memory.db`` (SQLite) -> PostgreSQL (Stage B, PR 2).

Invariants (review 2026-11-30):
- Every table is exported ``ORDER BY rowid ASC`` and, when the PG schema
  carries a serial ``rowid`` column (``dialogue_proactive_claims``), the
  explicit SQLite rowid values are copied — so ``ORDER BY rowid`` reads stay
  identical after the move.
- Explicit primary-key values are copied (message ids are cross-referenced).
  Afterwards every serial column discovered via ``pg_get_serial_sequence``
  (``id``, ``person_id``, ``rowid``) is realigned with ``setval`` so future
  inserts get ``MAX + 1``.
- Canonical SHA-256 digests cover ONLY the real SQLite schema columns —
  the synthetic PG ``rowid`` never enters the digest (no false mismatches).
- ``INSERT ... ON CONFLICT DO UPDATE`` keeps re-runs idempotent.
- Tables are copied in FK-topological order (declared FKs + the logical
  identity graph of docs/memory-identity.md).
- Reconciliation line: ``table | rows | sqlite_sha256 | pg_sha256 | MATCH``;
  any mismatch exits non-zero. ``--dry-run`` writes nothing.

- ``--tables t1,t2`` limits the run to an exact subset of store tables
  (validated against the schema). Stage C safety invariant: on production
  the Stage-B tables already live in PG and are AHEAD of the SQLite file,
  while creative_diary / telegram_proactive_history kept writing to SQLite —
  a full run would overwrite live PG rows through ON CONFLICT DO UPDATE.
  The filtered run copies/verifies ONLY the named tables, runs setval only
  for their serial columns, and never touches rows of the others.

Usage:
    python scripts/migrate_sqlite_to_pg.py --dry-run
    python scripts/migrate_sqlite_to_pg.py
    python scripts/migrate_sqlite_to_pg.py --verify-only
    python scripts/migrate_sqlite_to_pg.py --tables creative_diary,telegram_proactive_history
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from database import dialect  # noqa: E402
from database.pg_sync_facade import PGSyncFacade  # noqa: E402
from database.schema_pg import create_all, store_tables  # noqa: E402

# Logical FK edges absent from the SQLite DDL (no REFERENCES declared there).
LOGICAL_FK: Dict[str, Sequence[str]] = {
    "person_accounts": ("persons",),
    "session_persons": ("persons",),
    "cognitive_interests": ("messages",),
    "dialogue_events": ("messages",),
    "person_op_log": ("persons",),
    "messages_archive": ("messages",),
}

_TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(\.\d+)?$")


def canonical_value(value: Any) -> str:
    """Normalize one cell identically for both engines before hashing."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        stamp = _TIMESTAMP.match(value)
        if stamp:
            return f"{stamp.group(1)}T{stamp.group(2)}{stamp.group(3) or ''}"
        if value[:1] in ("{", "["):
            try:
                return json.dumps(json.loads(value), sort_keys=True,
                                  ensure_ascii=False, separators=(",", ":"))
            except (ValueError, TypeError):
                return value
        return value
    return repr(value)


def canonical_digest(columns: Sequence[str], pk_names: Sequence[str],
                     rows: Sequence[Sequence[Any]]) -> str:
    """SHA-256 over PK-sorted rows; only real schema columns are hashed."""
    pk_names = list(pk_names) or list(columns)
    pk_index = [columns.index(name) for name in pk_names]

    def sort_key(row: Sequence[Any]) -> Tuple[str, ...]:
        return tuple(canonical_value(row[i]) for i in pk_index)

    lines = []
    for row in sorted(rows, key=sort_key):
        lines.append("\x1f".join(
            f"{column}={canonical_value(value)}"
            for column, value in zip(columns, row)))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def sqlite_tables(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [row[0] for row in rows]


def table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def pk_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    rows = [row for row in conn.execute(f'PRAGMA table_info("{table}")') if row[5]]
    rows.sort(key=lambda row: row[5])
    return [row[1] for row in rows]


def topo_order(conn: sqlite3.Connection) -> List[str]:
    """FK-topological table order: parents before children, ties alphabetical."""
    tables = sqlite_tables(conn)
    parents: Dict[str, set] = {table: set() for table in tables}
    for table in tables:
        for row in conn.execute(f'PRAGMA foreign_key_list("{table}")'):
            parent = row[2]
            if parent in parents:
                parents[table].add(parent)
        for parent in LOGICAL_FK.get(table, ()):
            if parent in parents:
                parents[table].add(parent)
    order: List[str] = []
    remaining = set(tables)
    while remaining:
        ready = sorted(table for table in remaining if parents[table] <= set(order))
        if not ready:
            raise RuntimeError(f"FK cycle among tables: {sorted(remaining)}")
        for table in ready:
            order.append(table)
            remaining.discard(table)
    return order


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _pg_columns(conn: Any, table: str) -> List[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'public' AND table_name = ? ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [row[0] for row in rows]


def _copy_table(facade: PGSyncFacade, table: str, columns: Sequence[str],
                pk: Sequence[str], rows: Sequence[Sequence[Any]],
                extra_columns: Sequence[str]) -> None:
    insert_columns = list(columns)
    if "rowid" in extra_columns:
        insert_columns = ["rowid"] + insert_columns
    update_columns = [column for column in insert_columns if column not in pk]
    conflict = (
        f" ON CONFLICT ({', '.join(_quote(c) for c in pk)}) DO UPDATE SET "
        + ", ".join(f"{_quote(c)} = excluded.{_quote(c)}" for c in update_columns)
        if update_columns else ""
    )
    statement = (
        f"INSERT INTO {_quote(table)} ({', '.join(_quote(c) for c in insert_columns)}) "
        f"VALUES ({', '.join('?' for _ in insert_columns)}){conflict}"
    )
    with facade.transaction() as conn:
        for row in rows:
            conn.execute(statement, tuple(row))


def _reset_serials(facade: PGSyncFacade,
                   only: Optional[set] = None) -> List[str]:
    """setval every serial column (id, person_id, rowid) to MAX + 1.

    ``only`` narrows the reset to the given tables: a ``--tables`` run must
    not realign sequences of tables it did not migrate.
    """
    reset: List[str] = []
    with facade.transaction() as conn:
        serials = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND column_default LIKE 'nextval(%'"
        ).fetchall()
        for row in serials:
            table, column = row[0], row[1]
            if only is not None and table not in only:
                continue
            conn.execute(
                f"SELECT setval(pg_get_serial_sequence(?, ?), "
                f"(SELECT COALESCE(MAX({_quote(column)}), 0) + 1 FROM {_quote(table)}), false)",
                (table, column),
            )
            reset.append(f"{table}.{column}")
    return reset


def run(sqlite_path: str, dsn: str, *, dry_run: bool = False,
        verify_only: bool = False,
        tables: Optional[Sequence[str]] = None,
        ) -> Tuple[List[Tuple[str, int, str, str, str]], bool]:
    """Copy/verify all (or the selected) tables; returns (report rows, ok).

    ``tables`` restricts the run to an exact subset of store tables and is
    validated against the schema; the report and setval then cover strictly
    that subset and no row outside it is written.
    """
    src = sqlite3.connect(sqlite_path)
    report: List[Tuple[str, int, str, str, str]] = []
    ok = True
    try:
        order = topo_order(src)
        owned = set(store_tables())
        selected: Optional[List[str]] = None
        if tables is not None:
            selected = list(dict.fromkeys(tables))
            unknown = [name for name in selected if name not in owned]
            if unknown:
                raise ValueError(
                    f"unknown tables: {sorted(unknown)}; "
                    f"known store tables: {sorted(owned)}")
        if selected is not None:
            wanted = set(selected)
            order = [table for table in order if table in wanted]
            skipped: List[str] = []
        else:
            skipped = [table for table in order if table not in owned]
            order = [table for table in order if table in owned]
        facade: Optional[PGSyncFacade] = None
        if not dry_run:
            facade = PGSyncFacade(dsn)
            facade.open(wait=True)
        try:
            if facade is not None and not verify_only:
                with facade.transaction() as conn:
                    create_all(conn)
            for table in order:
                columns = table_columns(src, table)
                pk = pk_columns(src, table)
                extra_columns: List[str] = []
                select_rowid = False
                if facade is not None and not verify_only:
                    extra_columns = [
                        column for column in _pg_columns(facade.connection(), table)
                        if column not in columns
                    ]
                    select_rowid = "rowid" in extra_columns
                select = (", ".join(["rowid"] + [_quote(c) for c in columns])
                          if select_rowid else ", ".join(_quote(c) for c in columns))
                rows = [
                    (tuple(row[1:]) if select_rowid else tuple(row))
                    for row in src.execute(
                        f"SELECT {select} FROM {_quote(table)} ORDER BY rowid ASC")
                ]
                rowid_values = (
                    [row[0] for row in src.execute(
                        f"SELECT rowid FROM {_quote(table)} ORDER BY rowid ASC")]
                    if select_rowid else []
                )
                sqlite_digest = canonical_digest(columns, pk, rows)
                if dry_run:
                    report.append((table, len(rows), sqlite_digest, "-", "DRY"))
                    continue
                if not verify_only:
                    assert facade is not None
                    copy_rows = (
                        [tuple([rid] + list(row)) for rid, row in zip(rowid_values, rows)]
                        if select_rowid else rows
                    )
                    _copy_table(facade, table, columns, pk, copy_rows, extra_columns)
                assert facade is not None
                with facade.transaction() as conn:
                    pg_rows = conn.execute(
                        f"SELECT {', '.join(_quote(c) for c in columns)} FROM {_quote(table)}"
                    ).fetchall()
                pg_tuples = [tuple(row[i] for i in range(len(columns))) for row in pg_rows]
                pg_digest = canonical_digest(columns, pk, pg_tuples)
                match = "MATCH" if pg_digest == sqlite_digest else "MISMATCH"
                ok = ok and match == "MATCH"
                report.append((table, len(rows), sqlite_digest, pg_digest, match))
            if facade is not None and not verify_only:
                only = set(selected) if selected is not None else None
                for entry in _reset_serials(facade, only=only):
                    report.append(("*setval " + entry, 0, "-", "-", "DONE"))
        finally:
            if facade is not None:
                facade.close()
    finally:
        src.close()
    # таблицы вне схемы стора пишутся raw-sqlite3-модулями и остаются на SQLite
    for table in skipped:
        probe = sqlite3.connect(sqlite_path)
        try:
            count = probe.execute(
                f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0]
        finally:
            probe.close()
        report.append((table + " (skipped: sqlite-side feature)", count,
                       "-", "-", "SKIPPED"))
    return report, ok


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate kristina_memory.db (SQLite) to PostgreSQL (Stage B)")
    parser.add_argument("--sqlite", default="kristina_memory.db")
    parser.add_argument("--dsn", default=os.getenv("KRISTINA_DATABASE_URL")
                        or os.getenv("DATABASE_URL") or "")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument(
        "--tables", default=None,
        help="comma-separated subset of store tables to migrate/verify "
             "(e.g. creative_diary,telegram_proactive_history)")
    args = parser.parse_args(argv)
    if not args.dsn:
        print("ERROR: no DSN (KRISTINA_DATABASE_URL / DATABASE_URL or --dsn)")
        return 2
    tables = (
        [name.strip() for name in args.tables.split(",") if name.strip()]
        if args.tables else None
    )
    try:
        report, ok = run(args.sqlite, args.dsn, dry_run=args.dry_run,
                         verify_only=args.verify_only, tables=tables)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 2
    print("table | rows | sqlite_sha256 | pg_sha256 | result")
    for table, rows, left, right, result in report:
        print(f"{table} | {rows} | {left} | {right} | {result}")
    print(f"RESULT: {'OK' if ok else 'MISMATCH'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
