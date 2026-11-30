"""Synchronous psycopg_pool facade for the Kristina memory store (Stage B).

Contract (PR 2):
- ``psycopg_pool.ConnectionPool`` opened with ``open=False`` and later
  ``open(wait=True)`` / ``close()``.
- Per-connection options: ``statement_timeout=5000`` and ``lock_timeout=2000``
  (milliseconds), configurable in the constructor.
- Every transaction rents ONE physical connection for its whole
  ``BEGIN ... COMMIT/ROLLBACK`` — ``Connection`` holds the pooled connection
  from the first write (or explicit ``BEGIN``) until ``commit()`` /
  ``rollback()`` / block exit, mirroring ``sqlite3.Connection`` semantics the
  store code already uses (``with conn:``, ``conn.commit()``,
  ``conn.execute("BEGIN IMMEDIATE")``).

The adapter also absorbs the SQLite surface the store relies on:
- ``?`` placeholders and literal ``%`` via :mod:`database.dialect`;
- ``BEGIN IMMEDIATE`` / ``COMMIT`` / ``ROLLBACK`` as transaction control;
- ``PRAGMA table_info(x)`` answered from ``information_schema``;
- ``cursor.lastrowid`` fed from ``INSERT ... RETURNING``;
- rows readable by index, by name and via ``dict(row)``.

Reads without an open write transaction buffer their rows and return the
connection to the pool immediately, so long-lived readers never starve the
pool. ``DATABASE_URL`` (``postgresql://...``) is valid DSN syntax for both
this facade (psycopg) and brain-core's lazy asyncpg reader.
"""

import re
from collections.abc import Iterator, KeysView, Mapping
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Sequence, Tuple

import psycopg
from psycopg.rows import tuple_row
from psycopg_pool import ConnectionPool

from . import dialect

_PRAGMA_TABLE_INFO = re.compile(
    r"^\s*PRAGMA\s+table_info\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*;?\s*$",
    re.IGNORECASE,
)
_SELECT_LIKE = re.compile(r"^\s*(SELECT|PRAGMA|EXPLAIN|WITH)\b", re.IGNORECASE)
_RETURNING = re.compile(r"\bRETURNING\b", re.IGNORECASE)

# Wired the way sqlite3 exposes statements; the store reads r[1] / dict(row).
_PRAGMA_ROW = Tuple[int, str, str, int, Any, int]


class Row(Mapping):
    """Read-only row: ``row[0]``, ``row["name"]`` and ``dict(row)`` all work."""

    __slots__ = ("_names", "_values", "_index")

    def __init__(self, names: Sequence[str], values: Sequence[Any]):
        self._names = tuple(names)
        self._values = tuple(values)
        self._index = {name: position for position, name in enumerate(self._names)}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._index[key]]

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> KeysView[str]:
        return KeysView(self)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Row({dict(zip(self._names, self._values))!r})"


class _Result:
    """Buffered statement result shared by Connection.execute and cursors."""

    def __init__(self, rows: List[Any], rowcount: int, lastrowid: Optional[int]):
        self.rows = rows
        self.rowcount = rowcount
        self.lastrowid = lastrowid


_EMPTY = _Result([], -1, None)


class Cursor:
    """sqlite3-cursor-shaped view over a buffered result."""

    def __init__(self, result: _Result, connection: Optional["Connection"] = None):
        self._result = result
        self._connection = connection
        self._position = 0

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> "Cursor":
        if self._connection is None:
            raise RuntimeError("cursor is not bound to a connection")
        self._result = self._connection._execute(sql, params)
        self._position = 0
        return self

    @property
    def rowcount(self) -> int:
        return self._result.rowcount

    @property
    def lastrowid(self) -> Optional[int]:
        return self._result.lastrowid

    def fetchone(self) -> Optional[Any]:
        if self._position >= len(self._result.rows):
            return None
        row = self._result.rows[self._position]
        self._position += 1
        return row

    def fetchall(self) -> List[Any]:
        rows = self._result.rows[self._position:]
        self._position = len(self._result.rows)
        return rows

    def __iter__(self) -> Iterator[Any]:
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


class Connection:
    """sqlite3-compatible wrapper over ONE pooled psycopg connection.

    Transaction rule (Stage B): a write (or explicit ``BEGIN``) rents one
    physical connection and keeps it for the whole implicit transaction;
    ``commit()`` / ``rollback()`` / ``with``-block exit finish the
    transaction and hand the connection back to the pool.
    """

    def __init__(self, facade: "PGSyncFacade"):
        self._facade = facade
        self._raw: Optional[Any] = None
        self._write_open = False

    # -- lifecycle ---------------------------------------------------------

    def _checkout(self) -> Any:
        if self._raw is None:
            self._raw = self._facade._pool.getconn()
        return self._raw

    def _release(self) -> None:
        if self._raw is not None:
            raw, self._raw = self._raw, None
            self._facade._pool.putconn(raw)
        self._write_open = False

    @property
    def in_transaction(self) -> bool:
        if self._raw is None or not self._write_open:
            return False
        status = self._raw.info.transaction_status
        return status in (
            psycopg.pq.TransactionStatus.ACTIVE,
            psycopg.pq.TransactionStatus.INTRANS,
        )

    def commit(self) -> None:
        if self._raw is None:
            return
        try:
            self._raw.commit()
        finally:
            # слот пула возвращается даже если commit бросил
            # (OperationalError/timeout) — иначе putconn() никогда не вызовется
            self._release()

    def rollback(self) -> None:
        if self._raw is None:
            return
        try:
            self._raw.rollback()
        finally:
            self._release()

    def close(self) -> None:
        if self._raw is None:
            return
        try:
            if self._write_open:
                self._raw.rollback()
        finally:
            self._release()

    def __enter__(self) -> "Connection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()

    # -- execution ---------------------------------------------------------

    def cursor(self) -> "Cursor":
        return Cursor(_EMPTY, self)

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> "Cursor":
        return self.cursor().execute(sql, params)

    def _execute(self, sql: str, params: Optional[Sequence[Any]]) -> _Result:
        if not isinstance(sql, str):
            raise TypeError("SQL must be a string")
        pragma = _PRAGMA_TABLE_INFO.match(sql)
        if pragma:
            return self._pragma_table_info(pragma.group(1))
        if dialect.is_begin(sql):
            self._checkout()
            self._write_open = True
            return _EMPTY
        if dialect.is_commit(sql):
            self.commit()
            return _EMPTY
        if dialect.is_rollback(sql):
            self.rollback()
            return _EMPTY
        read_only = bool(_SELECT_LIKE.match(sql))
        if read_only and not self._write_open:
            return self._run_buffered(sql, params)
        raw = self._checkout()
        self._write_open = self._write_open or not read_only
        return self._run(raw, sql, params)

    def _run(self, raw: Any, sql: str, params: Optional[Sequence[Any]]) -> _Result:
        if params is None:
            # psycopg v3 НЕ разэкранирует %% без параметров: без биндинга SQL
            # уходит как есть, иначе литеральный % превратился бы в %%
            converted, bound = sql, None
        else:
            converted = dialect.to_psycopg(sql)
            bound = tuple(params)
        with raw.cursor(row_factory=tuple_row) as cur:
            cur.execute(converted, bound)
            rows: List[Any] = []
            names = [column.name for column in (cur.description or ())]
            if cur.description is not None:
                for values in cur.fetchall():
                    rows.append(Row(names, values) if names else values)
            lastrowid = None
            if _RETURNING.search(converted) and rows:
                lastrowid = rows[0][0]
            return _Result(rows, cur.rowcount, lastrowid)

    def _run_buffered(self, sql: str, params: Optional[Sequence[Any]]) -> _Result:
        """Read on a borrowed connection, buffer rows, hand the connection back."""
        holder = Connection(self._facade)
        try:
            return holder._run(holder._checkout(), sql, params)
        finally:
            # rollback вместо commit: при ошибке транзакции (например,
            # statement_timeout на fetch) commit бросил бы и слот пула утёк;
            # holder.rollback() гарантирует _release() в своём finally
            holder.rollback()

    def _pragma_table_info(self, table: str) -> _Result:
        """Shape ``PRAGMA table_info`` output from information_schema.

        Routed through ``_execute`` so a read inside an open write transaction
        sees uncommitted DDL on the same physical connection.
        """
        result = self._execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = ?"
            " ORDER BY ordinal_position",
            (table,),
        )
        rows = [
            _pragma_row(position, row[0])
            for position, row in enumerate(result.rows)
        ]
        return _Result(rows, len(rows), None)


def _pragma_row(position: int, name: str) -> Row:
    return Row(("cid", "name", "type", "notnull", "dflt_value", "pk"),
               (position, name, "", 0, None, 0))


class PGSyncFacade:
    """Owns the connection pool and hands out transaction-bound connections."""

    def __init__(
        self,
        dsn: str,
        *,
        statement_timeout_ms: int = 5000,
        lock_timeout_ms: int = 2000,
        min_size: int = 0,
        max_size: int = 8,
    ):
        if not isinstance(dsn, str) or not dsn.lower().startswith(("postgresql://", "postgres://")):
            raise ValueError("PGSyncFacade requires a postgresql:// DSN")
        self._statement_timeout_ms = statement_timeout_ms
        self._lock_timeout_ms = lock_timeout_ms
        self._options = (
            f"-c statement_timeout={int(statement_timeout_ms)}"
            f" -c lock_timeout={int(lock_timeout_ms)}"
        )
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            kwargs={"autocommit": False, "options": self._options},
        )
        self._opened = False

    def open(self, wait: bool = True) -> None:
        self._pool.open(wait=wait)
        self._opened = True

    def close(self) -> None:
        self._pool.close()
        self._opened = False

    @property
    def options(self) -> str:
        return self._options

    def connection(self) -> Connection:
        """A transaction-bound connection (sqlite3 semantics)."""
        return Connection(self)

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """Rent ONE physical connection for the whole BEGIN..COMMIT/ROLLBACK."""
        conn = Connection(self)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def __enter__(self) -> "PGSyncFacade":
        self.open(wait=True)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def row_names(row: Any) -> Dict[str, Any]:
    """``dict(row)`` helper kept for tests/readability."""
    return dict(row)
