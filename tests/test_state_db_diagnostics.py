"""Emotional state DB: CWD-independent path and CANTOPEN diagnostics.

Корневая причина SQLITE_CANTOPEN-штормов (28.11 и 01.12) не доказана логами,
но путь состояния не должен зависеть от CWD процесса, а отказ открыть БД
обязан оставлять диагностику (path/cwd/mode/size/-wal/-shm) вместо голого
«unable to open database file».
"""

import logging
import os
import sqlite3

import pytest

import emotional_core
from emotional_core import EmotionalCore, get_emotional_core


@pytest.fixture(autouse=True)
def _fresh_singleton():
    previous = emotional_core._emotional_core
    emotional_core._emotional_core = None
    yield
    emotional_core._emotional_core = previous


def test_singleton_path_is_absolute_and_cwd_independent(tmp_path, monkeypatch):
    monkeypatch.delenv("KRISTINA_STATE_DB", raising=False)
    monkeypatch.chdir(tmp_path)
    core = get_emotional_core()
    assert os.path.isabs(core.db_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    core.evolve()  # must reach the original file, not the new CWD
    assert (tmp_path / "kristina_state.db").exists()
    assert not (elsewhere / "kristina_state.db").exists()


def test_env_var_wins(tmp_path, monkeypatch):
    target = tmp_path / "custom_state.db"
    monkeypatch.setenv("KRISTINA_STATE_DB", str(target))
    core = get_emotional_core()
    assert core.db_path == str(target)
    assert target.exists()


def test_memory_passthrough(monkeypatch):
    # ":memory:" must survive resolution untouched. Stub the core: the real
    # in-memory mode is broken upstream (OrganismModes opens a fresh
    # per-call :memory: connection -> "no such table"), out of this scope.
    monkeypatch.setenv("KRISTINA_STATE_DB", ":memory:")
    captured = {}

    class StubCore:
        def __init__(self, db_path=None, appraisal_observer=None):
            captured["db_path"] = db_path

    monkeypatch.setattr(emotional_core, "EmotionalCore", StubCore)
    get_emotional_core()
    assert captured["db_path"] == ":memory:"


def test_cantopen_logs_static_diagnostics(tmp_path, monkeypatch, caplog):
    core = EmotionalCore(db_path=str(tmp_path / "state.db"))
    assert core.db_path == str(tmp_path / "state.db")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(emotional_core.sqlite3, "connect", boom)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(sqlite3.OperationalError):
            core.evolve()
    text = caplog.text
    assert "emotional state db unavailable" in text
    assert str(tmp_path / "state.db") in text
    assert "exists" in text
