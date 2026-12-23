"""The daily cleanup removes only expired Affection release copies. Runs the unit's own command."""

import os
import shlex
import shutil
import subprocess
import time
from configparser import ConfigParser
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
DAY = 86400


def command(root: Path) -> list[str]:
    unit = ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(DEPLOY / "kristina-affection-prune.service")
    args = shlex.split(unit["Service"]["ExecStart"])
    assert args[:2] == ["/usr/bin/find", "/opt"] and args[args.index("-user") + 1] == "root"
    args[1] = str(root)
    args[args.index("-user") + 1] = str(os.getuid())
    args[args.index("/usr/bin/rm")] = shutil.which("rm")
    return [shutil.which("find"), *args[1:]]


def make(path: Path, days: float) -> Path:
    path.mkdir(parents=True)
    (path / "history.db").write_text("private")
    (path / "previous").mkdir()
    (path / "previous" / "python").symlink_to("/usr/bin/env")
    stamp = time.time() - days * DAY
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.skipif(not shutil.which("find"), reason="needs findutils")
def test_only_expired_release_copies_are_deleted(tmp_path):
    opt = tmp_path / "opt"
    old = [make(opt / ".affection-1.18-abc", 40), make(opt / ".affection-1.22-with space", 14.1)]
    outside = make(tmp_path / "elsewhere", 40)
    kept = [make(opt / ".affection-1.23-new", 13.9), make(opt / "kristina-companion-bot", 400),
            make(opt / "keep-.affection-1.20", 400), make(opt / "app" / ".affection-1.19-nested", 400), outside]
    (opt / ".affection-link").symlink_to(outside)
    os.utime(opt / ".affection-link", (0, 0), follow_symlinks=False)
    (old[0] / "link").symlink_to(outside)
    os.utime(old[0], (0, 0))

    done = subprocess.run(command(opt), capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert not any(path.exists() for path in old)
    assert all((path / "history.db").exists() for path in kept)
    assert (opt / ".affection-link").is_symlink()
    assert sorted(done.stdout.splitlines()) == sorted(map(str, old))

    assert subprocess.run(command(opt), capture_output=True, text=True, timeout=30).stdout == ""


def test_cleanup_matches_what_the_release_creates_and_is_installed():
    release = (DEPLOY / "affection_memory.py").read_text(encoding="utf-8")
    assert 'prefix=".affection-' in release and "dir=BOT.parent" in release
    script = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert "systemctl enable --now kristina-affection-prune.timer" in script
