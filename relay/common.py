"""Workspace paths, time and JSON I/O shared by commands, jobs and digest."""

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


# The agents that can do a job. relay.jobs and relay.digest treat them differently.
CODEX, CLAUDE = "codex", "claude"
# Where a job can run. relay.machines chooses, and re-exports these names.
MAC, CLOUD, CLAUDE_CLOUD = "mac", "codex-cloud", "claude-cloud"
# Codex and Claude Code can keep their data elsewhere. Each default path below follows
# the variable that moves its folder: (variable, default folder, the rest of the path).
MOVABLE = {
    "codex_sessions": ("CODEX_HOME", "~/.codex", "sessions"),
    "claude_projects": ("CLAUDE_CONFIG_DIR", "~/.claude", "projects"),
    "index_settings": ("CLAUDE_CONFIG_DIR", "~/.claude", "settings.json"),
}


class RelayError(Exception):
    """An error the CLI can report in one line."""


def now():
    return datetime.now().astimezone()


def instant(value):
    # Interpret offset-free input in local time, even across daylight savings.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def read_jsonl(path, select=None):
    # Session logs can be written concurrently. Skip partial or malformed lines
    # and let callers avoid decoding large records they never use.
    try:
        source = path.open("rb")
    except FileNotFoundError:
        return
    with source:
        for line in source:
            if select and not select(line):
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                yield row


def atomic_text(path, content, mode=None):
    # Replace generated files as a unit, with a private mode for digests.
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            # Preserve the ledger's existing permissions when replacing it.
            if mode is not None:
                os.fchmod(temp.fileno(), mode)
            temp.write(content)
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def write_json(path, value):
    atomic_text(path, json.dumps(value, indent=2, ensure_ascii=True) + "\n")


def claude_dir():
    # Where Claude Code keeps its settings and plugins. relay.doctor and relay.statusline read it.
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()


def resolve_home(root):
    # An explicit override takes precedence over a checkout that keeps its own data.
    if "RELAY_HOME" in os.environ:
        override = os.environ["RELAY_HOME"]
        if not override:
            raise RelayError("Set RELAY_HOME to a directory or unset it.")
        return Path(override).expanduser().resolve()
    if (root / ".relay-home").is_file():
        return root
    return (Path.home() / ".relay-machine").resolve()


def merge_config(defaults, overrides):
    # Merge objects at every depth. Replace other values, including lists and nulls.
    return {**defaults, **{
        key: merge_config(defaults[key], value)
        if isinstance(defaults.get(key), dict) and isinstance(value, dict) else value
        for key, value in overrides.items()
    }}


class Workspace:
    def __init__(self, root):
        # Keep the installation readable even when all runtime data goes elsewhere.
        self.root = Path(root).resolve()
        self.home = resolve_home(self.root)
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        defaults = json.loads((self.root / "config/relay.json").read_text(encoding="utf-8"))
        try:
            overrides = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            overrides = {}
        if not isinstance(overrides, dict):
            raise RelayError("Relay home config.json must contain a JSON object.")
        self.config = merge_config(defaults, overrides)
        self.chosen = frozenset(overrides)
        self.ledger = self.home / "ledger.jsonl"

    @contextmanager
    def ledger_writer_lock(self):
        # An atomic replacement changes the ledger inode. Serialize writers
        # on a stable lock so an append cannot disappear into the old file.
        path = self.home / "state/locks/ledger"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def path(self, key):
        # Relative data paths follow the home. Absolute and tilde paths name external inputs.
        value = self.config[key]
        variable, folder, rest = MOVABLE.get(key, (None, None, None))
        # A path in the user's own config wins, even when it repeats the default.
        if variable and key not in self.chosen and value == f"{folder}/{rest}" and os.environ.get(variable):
            value = Path(os.environ[variable]).expanduser().absolute() / rest
        return (self.home / Path(value).expanduser()).resolve()

    def record(self, event, job=None, **fields):
        # Appending under a mutex keeps rows intact across concurrent repos.
        row = dict(event=event, ts=now().isoformat())
        if job is not None:
            row["job"] = job
        row.update(fields)
        with self.ledger_writer_lock(), self.ledger.open("a", encoding="utf-8") as output:
            fcntl.flock(output, fcntl.LOCK_EX)
            output.write(json.dumps(row, ensure_ascii=True) + "\n")
            output.flush()
            os.fsync(output.fileno())
        return row

    def update_start(self, start, **fields):
        # The cloud thread ID arrives after the start. Update that row alone,
        # keeping existing rows and their order intact for other relay readers.
        with self.ledger_writer_lock():
            lines = self.ledger.read_text(encoding="utf-8").splitlines(keepends=True)
            for index, line in enumerate(lines):
                if not line.strip():
                    continue
                row = json.loads(line)
                if row["event"] == "start" and row["job"] == start["job"]:
                    row.update(fields)
                    lines[index] = json.dumps(row, ensure_ascii=True) + "\n"
                    atomic_text(self.ledger, "".join(lines), stat.S_IMODE(self.ledger.stat().st_mode))
                    return row
        raise RelayError(f"Missing start row for job {start['job']}.")

    def rows(self):
        try:
            with self.ledger.open("r", encoding="utf-8") as source:
                fcntl.flock(source, fcntl.LOCK_SH)
                # Read a consistent snapshot before running slow digest work.
                return [json.loads(line) for line in source if line.strip()]
        except FileNotFoundError:
            return []

    @contextmanager
    def repo_lock(self, common_dir):
        # Every worktree of one repository shares the same lock.
        key = hashlib.sha256(os.fsencode(common_dir)).hexdigest()
        path = self.home / "state/locks" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RelayError("Another relay command is operating on this repository.") from None
            yield


def job_agent(start):
    # Start rows from before 2026-12-25 name no agent. Codex did all of those jobs.
    return start.get("agent") or CODEX


def claude_worktrees(jobs):
    # Where Claude agents do relay jobs, and when: (folder, start, end). A job
    # still open ends with its lease. The gate and the digest use this to tell a
    # job's code from code that a thread wrote for itself. No agent works in the
    # local worktree of a Claude cloud job, so a write there is the thread's own.
    found = []
    for events in jobs.values():
        start = events["start"]
        until = events["end"]["ts"] if "end" in events else start.get("lease_until")
        if job_agent(start) == CLAUDE and start.get("where") != CLAUDE_CLOUD and start.get("workdir") and until:
            found.append((Path(start["workdir"]).resolve(), instant(start["ts"]), instant(until)))
    return found


def in_job(path, at, worktrees):
    return any(start <= at <= end and Path(path).is_relative_to(folder) for folder, start, end in worktrees)


def jobs_by_id(rows):
    # Keep the latest row of each kind. The ledger remains the audit trail.
    jobs = {}
    for row in rows:
        if row["event"] == "keep":
            continue
        jobs.setdefault(row["job"], {})[row["event"]] = row
    return {key: events for key, events in jobs.items() if "start" in events}
