"""Check local Relay Machine prerequisites for the relay doctor command."""

import json
import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryFile

from . import codex, ping
from .common import RelayError, claude_dir, resolve_home
from .statusline import reading_age


def read_object(path):
    # Diagnostics use selected keys and never print file contents or read errors.
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def has_gate(hooks):
    # Accept a bare or path-qualified relay invocation, including a quoted path.
    entries = hooks.get("PreToolUse", []) if isinstance(hooks, dict) else None
    if not isinstance(entries, list):
        return False
    for group in entries:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            continue
        for hook in group["hooks"]:
            cmd = hook.get("command") if isinstance(hook, dict) and hook.get("type") == "command" else None
            if isinstance(cmd, str) and re.match(r'''^\s*(?:"[^"]*/relay"|'[^']*/relay'|(?:\S*/)?relay)\s+gate(?:\s|$)''', cmd):
                return True
    return False


def gate_active():
    # Settings supply only hook definitions. The plugin registry supplies installation state.
    folder = claude_dir()
    if has_gate(read_object(folder / "settings.json").get("hooks")):
        return True
    plugin_root = os.getenv("CLAUDE_PLUGIN_ROOT")
    if plugin_root and has_gate(read_object(Path(plugin_root) / "hooks/hooks.json").get("hooks")):
        return True
    plugins = read_object(folder / "plugins/installed_plugins.json").get("plugins")
    if isinstance(plugins, dict):
        return bool(plugins.get("relay-machine@relay-machine"))
    return False


def codex_status():
    # The same two checks decide in relay.plans whether Codex can take a job.
    binary = codex.installed()
    if binary is None:
        return "missing. Every job goes to Claude until you install the Codex CLI and run codex login"
    return "signed in" if codex.signed_in(binary) else "signed out. Every job goes to Claude until you run codex login"


def claude_limits(home):
    # Say where a reading comes from in both apps: the doctor can't tell which one the user has.
    age = reading_age(home) if home is not None else None
    if age is None:
        return ("no reading. In the desktop app, Claude reads them with get_usage. "
                "In a terminal, run relay statusline on")
    return f"read {age} min ago"


def check(root):
    # Probe the filesystem directly so doctor can report an unusable home and its fix.
    home = None
    writable = False
    try:
        home = resolve_home(root)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryFile(dir=home):
            writable = True
    except (OSError, RelayError, RuntimeError):
        pass

    supported = sys.version_info >= (3, 9)
    version = ".".join(map(str, sys.version_info[:3]))
    git = shutil.which("git")
    gh = shutil.which("gh")
    answer = ping.consent(home) if home is not None else "unasked"
    print(f"python3: {version}" + ("" if supported else ". Install Python 3.9 or newer"))
    print("git: " + ("available" if git else "missing. Install git and add it to PATH"))
    print(f"codex: {codex_status()}")
    print(f"Claude limits: {claude_limits(home)}")
    print("gh: " + ("available (optional)" if gh else "missing (optional). Install gh for relay remote --create"))
    print(f"Home: {home or os.getenv('RELAY_HOME', '')} "
          + ("(writable)" if writable else "(unwritable). Set RELAY_HOME to a writable directory"))
    print(f"Ping consent: {answer}" + (". Run relay ping on or relay ping off" if answer == "unasked" else ""))
    print("Gate hook: " + ("active" if gate_active() else "inactive. Install the Relay Machine Claude Code plugin"))
    # Relay works without Codex, so a missing or signed-out one is no failure.
    return 0 if supported and git and writable else 1
