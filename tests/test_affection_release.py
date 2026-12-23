"""Deployment checks use a disposable checkout, SQLite and no external services."""

import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from deploy import affection_memory as release


def test_recall_alone_is_not_proof_of_automatic_memory():
    def reply(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"status": "ok", "version": "1.23.0"})
        if request.url.path == "/v1/profile":
            return httpx.Response(200, json={
                "tenant": {"tenant_id": "kristina_affection"},
                "persona_id": "kristina_affection", "memory_neurons": False,
            })
        assert request.method == "POST"
        if request.url.path.startswith("/v1/memory/lookup/affection-check-"):
            assert json.loads(request.content) == {"source_id": "release-check"}
            return httpx.Response(200, json={"source": None, "interpretations": [], "intentions": []})
        assert request.url.path.startswith("/v1/memory/recall/affection-check-")
        return httpx.Response(200, json={"working": [], "revision": 0, "attention": {"mode": "idle"}})

    with httpx.Client(base_url="http://cloud", transport=httpx.MockTransport(reply)) as client:
        release.check_cloud(client, started=False)
        with pytest.raises(RuntimeError, match="memory-enabled profile"):
            release.check_cloud(client, started=True)


def test_explicitly_disabled_routing_stops_release_before_connecting(monkeypatch):
    def working_directory(*args):
        assert args[:2] == ("systemctl", "show")
        return str(release.BOT)

    monkeypatch.setattr(release, "run", working_directory)
    monkeypatch.setattr(release, "dotenv_values", lambda _: {
        "COMPANION_BRAIN_BACKEND": "cloud", "COMPANION_MEMORY_ROUTING": "0",
    })
    with pytest.raises(RuntimeError, match="COMPANION_MEMORY_ROUTING"):
        release.main()


def test_failed_verification_rolls_back_code_and_packages_but_preserves_new_messages(tmp_path, monkeypatch):
    repo = tmp_path / "bot"
    repo.mkdir()
    monkeypatch.setattr(release, "BOT", repo)
    git = release.git
    # Use the real Git transition, including rollback to the starting revision.
    release.run("git", "init", "-q", "-b", "main")
    commits = []
    for value in ("prior", "new"):
        (repo / "bot.py").write_text(value)
        git("add", "bot.py")
        if value == "new":
            (repo / "memory.py").write_text("memory")
            git("add", "memory.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", value)
        commits.append(git("rev-parse", "HEAD"))
    git("switch", "-c", "live", commits[0])
    monkeypatch.setattr(release, "TARGET", commits[1])
    backup = tmp_path / "backup"
    venv = repo / "venv"
    for path, value in ((venv, "prior"), (backup / "next", "new")):
        path.mkdir(parents=True)
        (path / "packages").write_text(value)
    monkeypatch.setattr(release, "VENV", venv)
    history = repo / "history.db"
    with closing(sqlite3.connect(history)) as db:
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY)")
    starts = []
    original = release.run

    def command(*args, **kwargs):
        if args[0] == "systemctl":
            if args[1] == "start":
                starts.append(((repo / "bot.py").read_text(), (venv / "packages").read_text()))
            return ""
        if args[0] == release.PYTHON:
            return "1.23.0 0.6.1"
        return original(*args, **kwargs)

    def fail_after_start(client, path):
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO messages VALUES (1)")
            db.commit()
        raise RuntimeError("profile unavailable")

    monkeypatch.setattr(release, "run", command)
    monkeypatch.setattr(release, "verify_running", fail_after_start)
    # A failed Git checkout can leave a mixed worktree and HEAD at the original SHA.
    (repo / "bot.py").write_text("local edit")
    (repo / "memory.py").write_text("memory")
    with pytest.raises(RuntimeError, match="Local changes"):
        release.switch(None, history, commits[0], backup)
    assert (repo / "bot.py").read_text() == "local edit" and not starts
    (repo / "bot.py").write_text("new")
    with pytest.raises(RuntimeError, match="profile unavailable"):
        release.switch(None, history, commits[0], backup)
    assert starts == [("new", "new"), ("prior", "prior")]
    assert git("rev-parse", "HEAD") == commits[0]
    assert not (repo / "memory.py").exists()
    assert (backup / "partial" / "memory.py").read_text() == "memory"
    for path, expected in ((history, [(1,)]), (backup / "history.db", [])):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT * FROM messages").fetchall() == expected


def test_fetch_uses_approved_commit_without_origin_or_fetch_head(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(release, "BOT", source)
    release.run("git", "init", "-q", "-b", "main")
    commits = []
    for text in ("live", "approved", "later"):
        (source / "version").write_text(text)
        release.git("add", "version")
        release.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", text)
        commits.append(release.git("rev-parse", "HEAD"))

    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setattr(release, "BOT", live)
    monkeypatch.setattr(release, "TARGET", commits[1])
    monkeypatch.setattr(release, "REPOSITORY", source.as_uri())
    release.run("git", "init", "-q", "-b", "main")
    release.git("fetch", source.as_uri(), commits[0])
    release.git("switch", "-c", "live", commits[0])
    release.git("remote", "add", "origin", str(tmp_path / "unavailable"))
    marker = live / ".git/FETCH_HEAD"
    marker.write_text("operator metadata")
    # A previous deployment by a different user can prevent unpacking the new blob.
    prefix = release.run("git", "-C", source, "rev-parse", commits[1] + ":version")[:2]
    loose = live / ".git/objects" / prefix
    loose.mkdir(exist_ok=True)
    mode = loose.stat().st_mode
    loose.chmod(0o555)
    try:
        release.fetch_target(commits[0])
    finally:
        loose.chmod(mode)
    assert marker.read_text() == "operator metadata"
    assert release.git("show", "HEAD:version") == "live"
    assert release.git("show", release.TARGET + ":version") == "approved"
    release.git("merge", "--ff-only", release.TARGET)
    assert (live / "version").read_text() == "approved"


def test_real_cloud_requires_active_scene_clock_and_preserves_empty_scope_quota(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from kristina_brain import AsyncSQLiteStateStore
    from kristina_brain.control_plane import create_control_plane_app

    monkeypatch.delenv("BRAIN_TENANT_REGISTRY_DB", raising=False)
    app = create_control_plane_app(store=AsyncSQLiteStateStore(tmp_path / "cloud.db"), api_key="local-test")
    with TestClient(app) as client:
        result = client.post("/v1/admin/tenants", headers={"X-API-Key": "local-test"},
                             json={"tenant_id": "kristina_affection"})
        client.headers["X-API-Key"] = result.raise_for_status().json()["api_key"]
        sheet = {"persona_id": "kristina_affection", "timezone": "Europe/Stockholm", "memory_neurons": True}
        client.put("/v1/characters/__default__", json=sheet).raise_for_status()
        assert not release.check_cloud(client, started=False)
        with pytest.raises(RuntimeError, match="scene clocks"):
            release.check_cloud(client, started=True)
        sheet["scene_clock"] = True
        client.put("/v1/characters/__default__", json=sheet).raise_for_status()
        assert not release.check_cloud(client, started=False)
        with pytest.raises(RuntimeError, match="memory_routing"):
            release.check_cloud(client, started=True)
        sheet["memory_routing"] = True
        client.put("/v1/characters/__default__", json=sheet).raise_for_status()
        before = client.get("/v1/tenant/usage").json()
        assert release.check_cloud(client, started=True)
        after = client.get("/v1/tenant/usage").json()
        assert before["write_ticks_today"] == after["write_ticks_today"]
        assert before["active_scopes"] == after["active_scopes"]
    with closing(sqlite3.connect(tmp_path / "cloud.db")) as db:
        left = db.execute("SELECT COUNT(*) FROM brain_organism_modes WHERE scope_id LIKE '%affection-check-%'")
        assert left.fetchone() == (0,)
