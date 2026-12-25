"""Temporary repositories and relay workspaces shared by the job and digest tests."""

import io
import json
import os
import shutil
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from relay.cli import main
from relay.git import value


CONFIG = Path(__file__).resolve().parents[1] / "config/relay.json"
# Build a non-routable fixture address without embedding a contact in the export.
GIT_EMAIL = "relay@" "example.test"


def relay_space(test, base, **overrides):
    # Keep each test away from the real ledger, session files, settings and repository index.
    env = patch.dict(os.environ, HOME=str(base / "user home"))
    env.start()
    test.addCleanup(env.stop)
    for name in ("RELAY_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        os.environ.pop(name, None)
    root = base / "relay workspace"
    config = json.loads(CONFIG.read_bytes())
    config.update(
        min_free_gb=0, claude_projects="claude/projects", codex_sessions="codex/sessions",
        index_settings="dev-home/.claude/settings.json",
    )
    config.update(overrides)
    (root / "config").mkdir(parents=True)
    (root / ".relay-home").touch()
    change_config(root, **config)
    return root


def codex_login(test, base, signed_in=True):
    # Put a Codex on this test's PATH that only answers the sign-in check. It adds
    # a line to the returned file each time, so a test can count the checks.
    folder, calls = base / "codex bin", base / "codex calls"
    folder.mkdir(exist_ok=True)
    fake = folder / "codex"
    fake.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n[ "$*" = "login status" ] && exit {0 if signed_in else 1}\nexit 9\n')
    fake.chmod(0o755)
    env = patch.dict(os.environ, PATH=os.pathsep.join((str(folder), os.environ.get("PATH", os.defpath))))
    env.start()
    test.addCleanup(env.stop)
    os.environ.pop("RELAY_CODEX_BIN", None)
    return calls


def no_codex(test, base):
    # Hide any Codex on this computer. Git and sh stay reachable through links.
    folder = base / "tools without codex"
    folder.mkdir(exist_ok=True)
    for name in ("git", "sh", "env", "cat"):
        (folder / name).symlink_to(shutil.which(name))
    env = patch.dict(os.environ, PATH=str(folder))
    env.start()
    test.addCleanup(env.stop)
    os.environ.pop("RELAY_CODEX_BIN", None)


def change_config(root, **overrides):
    path = root / "config/relay.json"
    config = json.loads(path.read_bytes()) if path.exists() else {}
    config.update(overrides)
    path.write_text(json.dumps(config), encoding="utf-8")


def route_to(test, agent="codex", action="run", wait_until=None):
    # Fix relay's choice of plan, so job tests don't depend on what a plan has left.
    decision = dict(action=action, agent=agent, reasons=[f"{agent or action}: chosen by the test"], wait_until=wait_until)
    patcher = patch("relay.jobs.plans.route", return_value=decision)
    test.addCleanup(patcher.stop)
    return patcher.start()


def command(root, *args):
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        result = main(list(map(str, args)), root=root)
    return result, output.getvalue(), errors.getvalue()


def create_repo(repo):
    # Disable user-wide signing and hooks in temporary repositories.
    repo.mkdir(parents=True, exist_ok=True)
    value(repo, "init", "-q", "-b", "main")
    value(repo, "config", "user.name", "Relay Fixture")
    value(repo, "config", "user.email", GIT_EMAIL)
    value(repo, "config", "core.hooksPath", os.devnull)
    value(repo, "config", "commit.gpgsign", "false")
    return repo


def commit(repo, subject, trailer=None):
    value(repo, "add", "-A")
    message = ("-m", trailer) if trailer else ()
    value(repo, "commit", "-q", "--allow-empty", "-m", subject, *message)
    return value(repo, "rev-parse", "HEAD")


def clone(repo, destination):
    value(repo, "clone", "-q", str(repo), str(destination))
    return destination


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
