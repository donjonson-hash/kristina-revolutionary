"""SQL dialect helpers: SQLite qmark -> psycopg pyformat (Stage B, PR 2).

Contract:
- ``?`` placeholders become ``%s``. A ``?`` inside a single-quoted SQL string
  literal (``'...'``) is literal text and stays untouched.
- Literal ``%`` characters — including those inside string literals — are
  doubled to ``%%`` so psycopg treats them as text, not placeholders.
- SQLite transaction control (``BEGIN IMMEDIATE``) maps to plain ``BEGIN``:
  on the pooled psycopg connection the surrounding transaction block already
  owns the single physical connection.

``''`` inside a literal is an escaped quote and keeps the literal open.
Double-quoted identifiers are not scanned: a ``?`` or ``%`` inside an
identifier is not supported by this codebase and rejected by review.
"""

import re

_BEGIN = re.compile(r"^\s*BEGIN\b", re.IGNORECASE)
_COMMIT = re.compile(r"^\s*(COMMIT|END)\s*;?\s*$", re.IGNORECASE)
_ROLLBACK = re.compile(r"^\s*ROLLBACK\s*;?\s*$", re.IGNORECASE)


def to_psycopg(sql: str) -> str:
    """Convert qmark placeholders to ``%s`` and double literal ``%`` chars.

    Deterministic character scan: outside ``'...'`` a ``?`` becomes ``%s``;
    every literal ``%`` (anywhere, including inside literals) becomes ``%%``.
    """
    if not isinstance(sql, str):
        raise TypeError("SQL must be a string")
    out = []
    in_literal = False
    i = 0
    length = len(sql)
    while i < length:
        char = sql[i]
        if in_literal:
            if char == "'":
                if i + 1 < length and sql[i + 1] == "'":
                    out.append("''")
                    i += 2
                    continue
                in_literal = False
                out.append("'")
            elif char == "%":
                out.append("%%")
            else:
                out.append(char)
            i += 1
            continue
        if char == "'":
            in_literal = True
            out.append("'")
        elif char == "?":
            out.append("%s")
        elif char == "%":
            out.append("%%")
        else:
            out.append(char)
        i += 1
    return "".join(out)


def is_begin(sql: str) -> bool:
    """True for ``BEGIN`` / ``BEGIN IMMEDIATE`` / ``BEGIN EXCLUSIVE``."""
    return bool(_BEGIN.match(sql))


def is_commit(sql: str) -> bool:
    return bool(_COMMIT.match(sql))


def is_rollback(sql: str) -> bool:
    return bool(_ROLLBACK.match(sql))


def begin_statement() -> str:
    """Portable replacement for ``BEGIN IMMEDIATE``."""
    return "BEGIN"
