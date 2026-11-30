"""Shared helpers for PostgreSQL integration tests (skip without TEST_DATABASE_URL)."""

import os

import pytest


def require_dsn() -> str:
    pytest.importorskip("psycopg")
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL not set — PG integration runs in CI (postgres:16)")
    return dsn


def reset_schema(dsn: str) -> None:
    """Drop and recreate the public schema so each test starts clean."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
