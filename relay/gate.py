"""Handle Claude's PreToolUse hook and keep decisions through relay.cli."""

import fcntl
import json
import os
import re
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

from .common import (RelayError, Workspace, claude_worktrees, in_job, instant, jobs_by_id, now, resolve_home,
                     write_json)


# plans-full follows a `relay run` that found no plan with room for a background job.
REASONS = ("taste", "judgement", "no-repro", "small", "accounts", "plans-full", "codex-limit", "user-asked")
DEFAULT_LINES = 40
SMALL_LINES = 80
# Reasons that share the small total. On 2026-12-15 a session ran out of small
# and kept 122 more lines of committed review fixes and tests as judgement.
POOLED = ("small", "judgement")
TASTE_LINES = 200
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class HookInputError(ValueError):
    """A field error with a message that contains no hook data."""


def keep_reason(reason):
    # Keep the private skill and older ledger rows readable after the rename.
    return "user-asked" if reason == "shomo-asked" else reason


def keep(space, args):
    from .git import checkout

    # A keep can belong to a session outside any checkout.
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session:
        raise RelayError("Set CLAUDE_CODE_SESSION_ID to record a keep for this Claude session.")
    if args.lines <= 0 or args.reason in POOLED and args.lines > SMALL_LINES:
        raise RelayError(f"Use a positive --lines allowance (at most {SMALL_LINES} for small or judgement).")
    if args.reason == "taste" and args.lines > TASTE_LINES:
        # Interface files never use the allowance, so a large taste keep only
        # lets logic, scripts and tests through without a second look.
        raise RelayError(f"A taste keep covers at most {TASTE_LINES} lines. Interface files are never counted, so leave "
                         "them out of --lines. Count only the other code, and brief Codex on the logic and tests.")
    if not args.note.strip():
        raise RelayError("Explain why Claude is keeping the work in --note.")
    if args.reason in POOLED:
        # A run of small or judgement keeps adds up to a job. Total them for this
        # session over the last day, starting again after each Codex job.
        used = 0
        for row in space.rows():
            if row.get("claude_session") != session:
                continue
            if row["event"] == "start":
                used = 0
            elif row["event"] == "keep" and row["reason"] in POOLED and now() - instant(row["ts"]) < timedelta(days=1):
                used += row["lines"]
        if used + args.lines > SMALL_LINES:
            raise RelayError(f"This session already kept {used} lines as small or judgement in the last day, and "
                             f"{SMALL_LINES} is the total. Brief Codex on the rest as one job, or use another reason "
                             "if one is true.")
    fields = dict(claude_session=session, reason=args.reason, lines=args.lines, note=args.note)
    try:
        fields["repo"] = str(checkout(Path.cwd()))
    except RelayError:
        pass
    space.record("keep", **fields)
    return 0


def field(data, name, expected):
    # Field names come from the hook schema. Values stay out of error messages.
    value = data.get(name)
    if not isinstance(value, expected):
        raise HookInputError(f"Missing or invalid {name}")
    return value


def validate_write(tool, data):
    if tool == "MultiEdit":
        for edit in field(data, "edits", list):
            if not isinstance(edit, dict):
                raise HookInputError("Invalid MultiEdit edit")
            field(edit, "new_string", str)
    else:
        name, expected = {"Write": ("content", str), "Edit": ("new_string", str),
                          "NotebookEdit": ("new_source", (str, list))}[tool]
        field(data, name, expected)
    field(data, "notebook_path" if tool == "NotebookEdit" else "file_path", str)


def code_counts(space, tool, data, cwd):
    from . import claude
    from .git import checkout

    counts = Counter()
    repos, worktrees = {}, None
    globs = claude.visual_path_globs(space.config)
    # Every write route shares the same allowance and checkout checks.
    for path, count, kind, _ in claude.tool_writes({"name": tool, "input": data}, cwd, space.config, globs):
        if kind != "other code":
            continue
        # Resolve links before checking the destination and use the first
        # existing parent so a write can create files in new directories.
        target = Path(path).resolve()
        if not claude.write_path(str(target)) or claude.write_kind(str(target), space.config, globs) != "other code":
            continue
        # A Claude agent's job is already a decision on record. Its writes carry
        # the session ID of the thread that started it, so go by the folder.
        if worktrees is None:
            worktrees = claude_worktrees(jobs_by_id(space.rows()))
        if in_job(target, now(), worktrees):
            continue
        parent = target.parent
        while not parent.is_dir() and parent != parent.parent:
            parent = parent.parent
        if parent not in repos:
            try:
                repos[parent] = checkout(parent)
            except RelayError:
                repos[parent] = None
        repo = repos[parent]
        if repo and target.is_relative_to(repo):
            counts[path] += count
    return counts


def read_state(path, default):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def charge(space, folder, session, count, default_lines):
    # Serialize charges for the parent and its subagents. A blocking lock lets
    # another worker finish updating the allowance before this one reads it.
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.json"
    with (folder / f"{session}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_state(path, {"decision": None, "keep_lines": None, "count": 0})
        baseline = instant(state["decision"]) if state["decision"] else None
        decisions = (row for row in space.rows() if row.get("claude_session") == session
                     and row["event"] in ("start", "keep"))
        decision = max(decisions, key=lambda row: instant(row["ts"]), default=None)
        if decision and (baseline is None or instant(decision["ts"]) > baseline):
            state = {"decision": decision["ts"], "keep_lines": decision.get("lines")
                     if decision["event"] == "keep" else None, "count": 0}
        allowance = state["keep_lines"] if state["keep_lines"] is not None else default_lines
        used = state["count"]
        if used + count <= allowance:
            state["count"] += count
        write_json(path, state)
    return used, allowance


def cached_limits(space, folder):
    from .codex import rate_limits

    # Only refusals need the snapshot. Both windows share a ten-minute cache.
    path = folder / "limits.json"
    timestamp = now()
    cache = read_state(path, None)
    if cache and 0 <= (timestamp - instant(cache["ts"])).total_seconds() < 600:
        return cache["windows"]
    windows = rate_limits(space.path("codex_sessions"))
    write_json(path, {"ts": timestamp.isoformat(), "windows": windows})
    return windows


def refusal(space, folder, counts, cwd, used, allowance, agent):
    from .claude import excerpt

    # Show the files in this call with the largest proposed writes.
    files = []
    for path, count in counts.most_common(3):
        show = os.path.relpath(path, cwd)
        if show.startswith("../"):
            # Outside the working folder, the file and its parent name it best.
            show = "/".join(Path(path).parts[-2:])
        show = " ".join(excerpt(show, 60).split())
        files.append(f"{show} ({count})")
    windows = cached_limits(space, folder)
    # A user without Codex, or with an API key, has no limits to show.
    uses = ", ".join(f"{name} {windows[key]['used_percent']:g}%"
                     for key, name in (("primary", "5-hour"), ("secondary", "weekly")) if key in windows)
    count = sum(counts.values())
    # Claude puts the installed command on PATH. Private skill links use the checkout.
    public_skill = space.root / "skills/relay/SKILL.md"
    if public_skill.is_file():
        relay, skill = "relay", str(public_skill)
    else:
        relay = str(space.root / "bin/relay").replace(str(Path.home()), "~", 1)
        skill = "~/.claude/skills/relay/SKILL.md"
    reason = (
        f"relay gate: {used} of {allowance} code lines used since the last decision, and this call adds {count}: "
        f"{', '.join(files)}.\n"
        "A background agent writes the code by default, and relay picks which. Decide now.\n"
        f'1. Hand it over. Write a brief, then: {relay} run --repo PATH --brief FILE --class CLASS --title "TITLE"\n'
        f'2. Keep it: {relay} keep --reason REASON --lines N --note "WHY"\n'
        "N is how many more code lines you expect to write.\n"
        f"Reasons: {', '.join(REASONS)}. Small covers 80 lines a day per session in all.\n"
        f"If the relay skill isn't loaded, read {skill}."
    )
    if uses:
        reason += f"\nCodex use: {uses}."
    if agent:
        reason += "\nSubagent: stop and report this to the thread that started you."
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def hook_decision(space, folder, payload, tool, data):
    from .claude import TRACKED_TOOLS

    settings = space.config.get("gate", {})
    entrypoint = os.environ.get("CLAUDE_CODE_ENTRYPOINT")
    entries = settings.get("entrypoints")
    # SDK benchmark runs bypass the gate. A list opts into particular entrypoints.
    if (not settings.get("enabled", True) or tool not in TRACKED_TOOLS
            or entrypoint == "sdk-cli" or (entries is not None and entrypoint not in entries)):
        return None
    session = field(payload, "session_id", str)
    if not SESSION_ID.fullmatch(session) or session == "limits":
        raise HookInputError("Invalid session_id")
    # The transcript path is part of the hook schema. The hook never opens it.
    field(payload, "transcript_path", str)
    if field(payload, "hook_event_name", str) != "PreToolUse":
        raise HookInputError("Expected PreToolUse")
    cwd = field(payload, "cwd", str)
    if not os.path.isabs(cwd):
        raise HookInputError("Expected an absolute cwd")
    if tool != "Bash":
        validate_write(tool, data)
    counts = code_counts(space, tool, data, cwd)
    if not counts:
        return None
    count = sum(counts.values())
    used, allowance = charge(space, folder, session, count, settings.get("lines", DEFAULT_LINES))
    if used + count > allowance:
        return refusal(space, folder, counts, cwd, used, allowance, payload.get("agent_id"))
    return None


def log_error(folder, error, stage):
    # Generic exceptions can quote a tool path or command. Only include
    # messages from validators, the JSON decoder or the OS error catalog.
    if isinstance(error, HookInputError):
        detail = str(error)
    elif isinstance(error, json.JSONDecodeError):
        detail = error.msg
    elif isinstance(error, OSError) and error.errno is not None:
        detail = os.strerror(error.errno)
    else:
        detail = stage
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "errors.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{now().isoformat()} {type(error).__name__}: {detail}\n")
    except OSError:
        # Even an unwritable state folder must leave the tool call allowed.
        pass


def run(root):
    # Resolve even fail-open logs against the data home. Remove path errors from hook output.
    folder = None
    stage = "resolving the relay home"
    try:
        home = resolve_home(Path(root).resolve())
        folder = home / "state/gate"
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        stage = "reading the hook payload"
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise HookInputError("Expected a JSON object")
        tool = field(payload, "tool_name", str)
        data = field(payload, "tool_input", dict)
        if tool == "Bash" and "<<" not in field(data, "command", str):
            return 0
        stage = "loading gate configuration"
        space = Workspace(root)
        stage = "checking the write allowance"
        result = hook_decision(space, folder, payload, tool, data)
        if result is not None:
            print(json.dumps(result))
    except Exception as error:
        if folder is not None:
            log_error(folder, error, stage)
    return 0
