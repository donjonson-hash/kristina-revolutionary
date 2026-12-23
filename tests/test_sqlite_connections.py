"""Short database calls must release their files.

``with sqlite3.connect(...)`` ends the transaction and leaves the connection open until
the garbage collector runs. In December 2026 the live bot held 1023 of 1024 allowed files.
"""

import ast
import gc
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import brain_core_runtime
import live_synaptic_bridge
from self_learning import SelfLearningAgent
from wakefulness import AlarmStore

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)
SKIPPED = {"tests", "venv", ".venv", ".claude", "node_modules", "__pycache__"}


@pytest.fixture
def open_files(tmp_path):
    """Count this test's open files without help from the garbage collector."""
    if not Path("/proc/self/fd").exists():
        pytest.skip("requires /proc")

    def count() -> int:
        links = []
        for fd in os.listdir("/proc/self/fd"):
            try:
                links.append(os.readlink(f"/proc/self/fd/{fd}"))
            except FileNotFoundError:
                pass  # the descriptor of this very listing
        return sum(link.startswith(str(tmp_path)) for link in links)

    gc.collect()
    gc.disable()
    try:
        yield count
    finally:
        gc.enable()


async def test_self_learning_releases_files(tmp_path, open_files):
    agent = SelfLearningAgent(db_path=str(tmp_path / "knowledge.db"), brain_db_path=str(tmp_path / "state.db"))
    for i in range(5):
        agent._accumulate_reward_sync("pair", 0.5)
        await agent._save_to_db(f"topic-{i}", {"content": "text"})
        assert await agent._claim_once(f"claim-{i}", NOW)
    assert open_files() == 0
    # The writes themselves survived.
    fresh = SelfLearningAgent(db_path=str(tmp_path / "knowledge.db"), brain_db_path=str(tmp_path / "state.db"))
    assert fresh.knowledge_cache["topic-4"] == "text"
    assert fresh._pop_daily_reward_sync("pair") == pytest.approx(0.5)


def test_alarm_store_releases_files(tmp_path, open_files):
    path = tmp_path / "state.db"
    for _ in range(5):
        AlarmStore(path).record("s1", NOW, "quote")
        assert AlarmStore(path).last_alarm("s1") == NOW
        AlarmStore(path).due_followup("s1", NOW, last_user_at=None)
        AlarmStore(path).complete_followup("s1", NOW)
    assert open_files() == 0


def test_alarm_store_rolls_back_a_failed_write(tmp_path, open_files):
    store = AlarmStore(tmp_path / "state.db")
    store.record("s1", NOW)
    with pytest.raises(RuntimeError), store._connect() as conn:
        conn.execute("DELETE FROM wakefulness_alarms")
        raise RuntimeError("stop")
    assert store.last_alarm("s1") == NOW and open_files() == 0


def test_runtime_helpers_release_files(tmp_path, open_files):
    path = tmp_path / "state.db"
    sqlite3.connect(path).close()
    for _ in range(5):
        brain_core_runtime.enable_wal_on_path(str(path))
        live_synaptic_bridge._sync_legacy_numeric_emotions(str(path))
    assert open_files() == 0


def test_no_code_relies_on_with_connect_to_close():
    """``with closing(sqlite3.connect(...)) as conn, conn:`` commits and closes."""
    found = []
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if SKIPPED.intersection(relative.parts):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.With, ast.AsyncWith)):
                found += [
                    f"{relative}:{node.lineno}" for item in node.items
                    if isinstance(item.context_expr, ast.Call) and ast.unparse(item.context_expr.func) == "sqlite3.connect"
                ]
    assert found == []
