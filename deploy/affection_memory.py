"""Roll out the matching Affection client after verifying the Timeweb cloud supports scene clocks and automatic routing."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values

BOT = Path("/opt/kristina-companion-bot")
SERVICE = "kristina-companion.service"
REPOSITORY = "https://github.com/donjonson-hash/kristina-companion-bot.git"
TARGET = "69605198b0d37ee655e76be53e9e7bd28d994488"
CORE = "4b4793809b981dde57f280c81afb752887e45db1"
VENV = BOT / "venv"
PYTHON = VENV / "bin/python"


def run(*args, timeout=120):
    result = subprocess.run(args, cwd=BOT, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Avoid echoing Git remotes, pip indexes or service configuration into Actions.
        if args[-2:] == ("pip", "check"):
            print(result.stdout.strip())
        command = f"{Path(args[0]).name} {args[1]}"
        if "git" in args:
            command = "git " + next(s for s in args[args.index("git") + 1:] if s != "-c" and "=" not in s)
        reason = next((s for s in ("Permission denied", "insufficient permission", "dubious ownership",
                                  "not a git repository", "cannot lock ref", "Could not resolve host",
                                  "unable to access", "not our ref", "No space left on device")
                       if s.lower() in result.stderr.lower()), "exit")
        raise RuntimeError(f"{command} failed ({reason} {result.returncode})")
    return result.stdout.strip()


def git(*args):
    if os.geteuid() == 0 and (BOT / ".git").owner() == "kristina":
        if args[0] in {"restore", "merge", "reset"}:
            # Only the installer can replace files under the operator-owned directories.
            # Scope trust to this checkout and invocation. Do not run service-owned hooks.
            return run("git", "-c", f"safe.directory={BOT}", "-c", "core.hooksPath=/dev/null",
                       "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false", *args)
        return run("runuser", "-u", "kristina", "--", "git", *args)
    return run("git", *args)


def fetch_target(old):
    # The service account need not have the operator's SSH key or own FETCH_HEAD.
    # Fetch only the approved public commit, without updating remote tracking refs.
    # Preserve the pack. Older operator fetches left some loose-object directories read-only.
    git("fetch", "--keep", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance",
        "--no-recurse-submodules", REPOSITORY, TARGET)
    require(git("rev-parse", "--verify", TARGET + "^{commit}") == TARGET, "Unexpected companion revision")
    git("merge-base", "--is-ancestor", old, TARGET)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def partial_checkout(old):
    """Recognize only files left by a failed fast-forward, never unrelated edits."""
    git("diff", "--quiet", "--cached", old)
    modified = set(git("diff", "--name-only", old).splitlines())
    additions = set(git("diff", "--name-only", "--diff-filter=A", old, TARGET).splitlines())
    incoming = {name for name in additions if (BOT / name).exists()}
    if modified or incoming:
        require(modified <= set(git("diff", "--name-only", "--diff-filter=M", old, TARGET).splitlines()),
                "Unexpected changes outside the release")
        for name in modified | incoming:
            path = BOT / name
            require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(BOT),
                    "Unexpected file in release")
            require(git("hash-object", "--no-filters", "--", name) == git("rev-parse", TARGET + ":" + name),
                    "Local changes do not match the release")
    return modified, incoming


def check_cloud(client, *, started):
    health = client.get("/healthz").raise_for_status().json()
    require(health.get("status") == "ok" and health.get("version") == "1.23.0", "Wrong cloud version")
    profile = client.get("/v1/profile").raise_for_status().json()
    require(profile.get("tenant", {}).get("tenant_id") == "kristina_affection", "Unexpected tenant")
    registered = (
        profile.get("persona_id") == "kristina_affection" and profile.get("memory_neurons") is True
        and profile.get("memory_routing") is True
        and profile.get("scene_clock") is True and profile.get("clock") == "wall"
        and profile.get("timezone") == "Europe/Stockholm"
    )
    # Use a random scope. No message, quota-consuming write or access to a real conversation.
    scope = "affection-check-" + uuid.uuid4().hex
    if started:
        require(registered, "Affection has not registered the memory-enabled profile with scene clocks and memory_routing")
        state = client.get("/v1/state/" + scope).raise_for_status().json()
        fast = state.get("fast_state", {})
        require(fast.get("timezone") == state.get("world_context", {}).get("agent_timezone") == profile["timezone"]
                and fast.get("local_now"), "Unexpected home clock in fresh scope")
        local = datetime.fromisoformat(fast["local_now"])
        require(local.tzinfo and local.utcoffset() == local.astimezone(ZoneInfo(profile["timezone"])).utcoffset(),
                "Cloud clock disagrees with host time zone data")
    memory = client.post("/v1/memory/recall/" + scope, json={}).raise_for_status().json()
    require(memory.get("revision") == 0 and memory.get("working") == []
            and memory.get("attention", {}).get("mode") == "idle", "Unexpected memory response")
    entry = client.post("/v1/memory/lookup/" + scope, json={"source_id": "release-check"}).raise_for_status().json()
    require(entry == {"source": None, "interpretations": [], "intentions": []}, "Unexpected memory lookup response")
    if started:
        # /delete_my_data depends on this route. Reading state above stored defaults for the
        # random scope, so the first call also cleans up after this check.
        client.delete("/v1/scope/" + scope).raise_for_status()
        erased = client.delete("/v1/scope/" + scope).raise_for_status().json()
        require(erased.get("erased") is False and erased.get("retained_shared") == [], "Unexpected erasure response")
    return registered


def backup_history(history, destination):
    deadline = time.monotonic() + 30

    def progress(*_):
        if time.monotonic() > deadline:
            raise TimeoutError("History snapshot timed out")

    with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(destination)) as dst:
            src.backup(dst, pages=128, progress=progress)
            require(dst.execute("PRAGMA quick_check").fetchone() == ("ok",), "Invalid history backup")
            dst.execute("PRAGMA journal_mode=DELETE")


def history_as_service(history, destination=None):
    # Even mode=ro can create SQLite WAL sidecars. They must belong to the bot.
    if os.geteuid() == 0:
        action = "--snapshot" if destination else "--check-history"
        result = run("runuser", "-u", "kristina", "--", sys.executable, "-I", __file__, action, history)
        if destination:
            snapshot = Path(result)
            require(snapshot.parent == history.parent and snapshot.name.startswith(".pre-affection-")
                    and not snapshot.is_symlink(), "Unexpected history snapshot path")
            snapshot.rename(destination)
        return
    if destination:
        backup_history(history, destination)
    else:
        with closing(sqlite3.connect(history.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("SELECT message_id, user_id, kind, due_zone FROM memory_refs LIMIT 0")


def verify_running(client, history):
    pid = run("systemctl", "show", SERVICE, "--property=MainPID", "--value")
    require(int(pid) > 0, "Companion has no process")
    for attempt in range(15):
        time.sleep(2)
        run("systemctl", "is-active", "--quiet", SERVICE)
        require(run("systemctl", "show", SERVICE, "--property=MainPID", "--value") == pid, "Companion restarted")
        try:
            check_cloud(client, started=True)
        except (RuntimeError, httpx.HTTPError):
            if attempt == 14:
                raise
            continue
        if attempt >= 2:
            break
    history_as_service(history)
    run("systemctl", "is-active", "--quiet", "kristina-observatory.service")
    print("Affection active, cloud 1.23.0, memory_neurons=true, memory_routing=true, scene_clock=true, home=Europe/Stockholm, "
          "memory_refs.due_zone ready, private recall, lookup and erasure OK")
    print("IANA Africa/Casablanca current offset", datetime.now(ZoneInfo("Africa/Casablanca")).strftime("%z"))


def switch(client, history, old, backup):
    # Network work is complete. Keep the original environment intact for rollback.
    require(git("rev-parse", "HEAD") == old, "Companion changed while preparing")
    modified, incoming = partial_checkout(old)
    print(f"Verified checkout, matching partial files: {len(modified) + len(incoming)}")
    try:
        run("systemctl", "stop", SERVICE)
        history_as_service(history, backup / "history.db")
        if modified:
            git("restore", "--source", old, "--worktree", "--", *sorted(modified))
        for name in incoming:
            saved = backup / "partial" / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            (BOT / name).rename(saved)
        git("diff", "--quiet", "HEAD")
        git("merge", "--ff-only", TARGET)
        require(git("rev-parse", "HEAD") == TARGET, "Unexpected deployed revision")
        git("diff", "--quiet", "HEAD")
        print("Companion code verified", TARGET)
        VENV.rename(backup / "previous")
        (backup / "next").rename(VENV)
        run(PYTHON, "-I", "-m", "pip", "install", "--no-deps", "--no-index", "--force-reinstall",
            *sorted(backup.glob("*.whl")))
        run(PYTHON, "-I", "-m", "pip", "check")
        require(version_matches(), "Wrong installed versions")
        print("Companion dependencies verified: Core 1.23.0, SDK 0.6.1")
        run("systemctl", "start", SERVICE)
        verify_running(client, history)
    except BaseException:
        print("Affection verification failed, restoring", old)
        try:
            if (backup / "previous").exists():
                run("systemctl", "stop", SERVICE)
                if VENV.exists():
                    VENV.rename(backup / "failed")
                (backup / "previous").rename(VENV)
            if git("rev-parse", "HEAD") == TARGET and old != TARGET:
                git("reset", "--keep", old)
        finally:
            # The table is additive. Never overwrite messages received after the snapshot.
            run("systemctl", "start", SERVICE)
            run("systemctl", "is-active", "--quiet", SERVICE)
        raise


def main():
    require(run("systemctl", "show", SERVICE, "--property=WorkingDirectory", "--value") == str(BOT),
            "Unexpected companion working directory")
    config = dotenv_values(BOT / ".env")
    require((config.get("COMPANION_BRAIN_BACKEND") or "").strip().lower() == "cloud", "Expected cloud backend")
    require(config.get("COMPANION_MEMORY_NEURONS", "1").strip().lower() in {"1", "on", "true", "yes"},
            "Memory explicitly disabled in companion configuration")
    require((config.get("COMPANION_MEMORY_ROUTING", "1") or "").strip().lower() in {"1", "on", "true", "yes"},
            "Memory routing explicitly disabled in companion configuration (COMPANION_MEMORY_ROUTING)")
    require(config.get("COMPANION_SCENE_CLOCK", "1").strip().lower() in {"1", "on", "true", "yes"},
            "Scene clock explicitly disabled in companion configuration")
    url = (config.get("BRAINENGINE_URL") or "http://127.0.0.1:8080").strip().rstrip("/")
    require(url in {"http://127.0.0.1:8080", "http://localhost:8080", "https://brain.drydock.co"},
            "Unexpected cloud address")
    history = BOT / (config.get("COMPANION_HISTORY_DB") or "data/companion_history.db")
    require(history.is_file() and VENV.is_dir() and not VENV.is_symlink(), "Missing history or standard venv")
    key = (config.get("BRAINENGINE_API_KEY") or "").strip()
    require(key, "Missing tenant key")
    with httpx.Client(base_url=url, headers={"X-API-Key": key}, trust_env=False, timeout=5) as client:
        for attempt in range(10):
            try:
                registered = check_cloud(client, started=False)
                break
            except httpx.HTTPError:
                if attempt == 9:
                    raise
                time.sleep(2)
        old = git("rev-parse", "HEAD")
        print("Affection current", old, "target", TARGET)
        if old == TARGET and version_matches():
            git("diff", "--quiet", "HEAD")
            if not registered or run("systemctl", "show", SERVICE, "--property=ActiveState", "--value") != "active":
                run("systemctl", "restart", SERVICE)
            verify_running(client, history)
            return
        fetch_target(old)
        partial_checkout(old)
        pins = git("show", TARGET + ":requirements.txt").splitlines()
        core = "kristina-brain-core @ git+https://github.com/donjonson-hash/kristina-brain-core.git@" + CORE
        sdk = "brainengine-sdk==0.6.1"
        require(core in pins and sdk in pins, "Mismatched Affection dependencies")
        backup = Path(tempfile.mkdtemp(prefix=".affection-1.23-", dir=BOT.parent))
        print("Private rollback directory", backup)
        (backup / "revision").write_text(old + "\n")
        print("Preparing pinned Core and SDK wheels")
        run(PYTHON, "-I", "-m", "pip", "wheel", "--disable-pip-version-check", "--no-deps",
            "--wheel-dir", backup, core, sdk, timeout=300)
        run("cp", "-a", VENV, backup / "next")
        print("Switching companion and verifying the cloud profile")
        switch(client, history, old, backup)
        print("Affection deployed", git("rev-parse", "HEAD"))


def version_matches():
    return run(PYTHON, "-I", "-c", "from importlib.metadata import version; print(version('kristina-brain-core'), "
               "version('brainengine-sdk'))") == "1.23.0 0.6.1"


if __name__ == "__main__":
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    if sys.argv[1:] and sys.argv[1] == "--snapshot":
        history = Path(sys.argv[2])
        with tempfile.NamedTemporaryFile(dir=history.parent, prefix=".pre-affection-", delete=False) as tmp:
            backup_history(history, Path(tmp.name))
        print(tmp.name)
    elif sys.argv[1:] and sys.argv[1] == "--check-history":
        history_as_service(Path(sys.argv[2]))
    else:
        main()
