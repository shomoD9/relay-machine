"""Find and supervise Codex for relay.jobs, check its sign-in for plans and doctor, and read its usage for jobs,
plans, digest and gate."""

import math
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from .common import RelayError, read_jsonl


TOKEN_FIELDS = {
    "input": "input_tokens",
    "cached": "cached_input_tokens",
    "output": "output_tokens",
    "reasoning": "reasoning_output_tokens",
}


def find_binary():
    # An explicit override should fail clearly if it points at a missing binary.
    override = os.environ.get("RELAY_CODEX_BIN")
    binary = shutil.which(str(Path(override).expanduser())) if override else shutil.which("codex")
    if binary:
        return str(Path(binary).absolute())
    if override:
        raise RelayError("RELAY_CODEX_BIN does not identify an executable.")
    candidates = []
    for path in (Path.home() / ".nvm/versions/node").glob("v*/bin/codex"):
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", path.parents[1].name)
        if match and os.access(path, os.X_OK) and path.is_file():
            candidates.append((tuple(map(int, match.groups())), path))
    if candidates:
        return str(max(candidates)[1])
    raise RelayError("Codex executable missing. Set RELAY_CODEX_BIN or put codex on PATH.")


def installed():
    # The binary a job would run, or None. relay.plans and relay.doctor skip Codex without one.
    try:
        return find_binary()
    except RelayError:
        return None


def child_env(binary):
    # npm's Codex launcher uses env to find node. A binary found under nvm
    # must work even when the caller's PATH omits that nvm installation.
    env = dict(os.environ)
    env["PATH"] = str(Path(binary).parent) + os.pathsep + env.get("PATH", os.defpath)
    return env


def signed_in(binary):
    # The exit code is sufficient. Keep stdout and stderr out of relay's output and logs.
    try:
        status = subprocess.run([binary, "login", "status"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=child_env(binary), timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return status.returncode == 0


def supervise(binary, workdir, folder, model, effort, stall_minutes, search=False, cloud=False):
    # Codex and its ordinary descendants run in a separate process group so
    # the watchdog can stop the whole job. Direct file output cannot deadlock on pipes.
    model_flag = ["-m", model] if model is not None else []
    if cloud:
        # Cloud discovers the repo from cwd and takes the prompt as one argument with EOF on stdin.
        command = [binary, "exec", "--cloud", "--json", *model_flag, (folder / "prompt.md").read_text(encoding="utf-8")]
    else:
        # Omit unset overrides so Codex reads its own model and effort settings.
        effort_flag = ["-c", f"model_reasoning_effort={effort}"] if effort is not None else []
        command = [
            binary, "exec", "--json", *model_flag, *effort_flag,
            "-s", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
            "-C", str(workdir), "--add-dir", str(folder), "-o", str(folder / "last-message.md"), "-",
        ]
        if search:
            # `codex exec` has no --search flag; this config key turns on the live web_search tool.
            # It must come before the trailing "-" that reads the prompt from stdin.
            command[-1:-1] = ["-c", 'web_search="live"']
    limit = stall_minutes * 60
    # Defer the exception until Popen has returned the child handle. A signal
    # during launch must still let us kill and reap the new process group.
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signal.Signals(signum)

    with ExitStack() as stack:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous = signal.signal(signum, interrupt)
            stack.callback(signal.signal, signum, previous)
        prompt = subprocess.DEVNULL if cloud else stack.enter_context((folder / "prompt.md").open("rb"))
        events = stack.enter_context((folder / "events.jsonl").open("wb"))
        log = stack.enter_context((folder / "codex.log").open("wb"))
        child = subprocess.Popen(command, cwd=workdir, stdin=prompt, stdout=events, stderr=log,
                                 env=child_env(binary), start_new_session=True)
        try:
            sizes = (0, 0)
            last_progress = time.monotonic()
            while True:
                if interrupted is not None:
                    reason = ("interrupted with Ctrl-C" if interrupted == signal.SIGINT
                              else f"relay received {interrupted.name} before Codex finished")
                    raise KeyboardInterrupt(reason)
                if child.poll() is not None:
                    return child.returncode, False
                current = tuple(os.fstat(stream.fileno()).st_size for stream in (events, log))
                tick = time.monotonic()
                if any(after > before for before, after in zip(sizes, current)):
                    last_progress = tick
                sizes = current
                if tick - last_progress >= limit:
                    return kill_group(child), True
                time.sleep(min(0.25, limit / 4))
        except BaseException:
            kill_group(child)
            raise


def kill_group(child):
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return child.wait()


def token_events(path):
    # Rollout files contain many other events, sometimes with large tool results.
    for row in read_jsonl(path, lambda line: b'"token_count"' in line):
        payload = row.get("payload", {})
        if row.get("type") == "event_msg" and payload.get("type") == "token_count":
            yield payload


def usage(events, sessions):
    # stdout exposes per-turn usage. Use the matching rollout's cumulative
    # totals for missing fields, or for a run without a completed turn.
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    observed = set()
    thread = None
    for row in read_jsonl(events):
        if row.get("type") == "thread.started":
            thread = row.get("thread_id")
        if row.get("type") == "turn.completed":
            values = row.get("usage") or {}
            for key, field in TOKEN_FIELDS.items():
                if isinstance(values.get(field), int):
                    totals[key] += values[field]
                    observed.add(key)
    if observed != TOKEN_FIELDS.keys() and isinstance(thread, str) and re.fullmatch(r"[\da-fA-F-]{36}", thread):
        rollout = max(sessions.rglob(f"rollout-*-{thread}.jsonl"),
                      key=lambda path: path.stat().st_mtime, default=None)
        cumulative = {}
        if rollout:
            for event in token_events(rollout):
                info = event.get("info") or {}
                cumulative = info.get("total_token_usage") or cumulative
        for key in TOKEN_FIELDS.keys() - observed:
            totals[key] = cumulative.get(TOKEN_FIELDS[key], 0)
    return totals


def failures(events):
    # Codex reports a refused turn (a usage limit, a bad model name) only in its
    # event stream. Collect each distinct message so the ledger and summary say
    # why a job failed. Used by relay/jobs.py after the child exits.
    messages = []
    for row in read_jsonl(events):
        error = row.get("error") if row.get("type") == "turn.failed" else row if row.get("type") == "error" else None
        message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str) and message and message not in messages:
            messages.append(message)
    return messages


def hit_limit(messages):
    # Codex says "You've hit your usage limit" when the plan has nothing left.
    # relay.jobs hands such a job to another agent.
    return any("usage limit" in message.lower() for message in messages)


def cloud_result(events):
    # Let later agent messages supersede progress messages in the report.
    thread, message = None, None
    for row in read_jsonl(events):
        if row.get("type") == "thread.started" and isinstance(row.get("thread_id"), str):
            thread = row["thread_id"]
        item = row.get("item") if row.get("type") == "item.completed" else None
        if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
            message = item["text"]
    return thread, message


def cloud_refused_model(folder, model):
    # Retry only a model rejection at launch. Event data from a running job
    # may describe a model error in its own work and must never trigger a replay.
    events = folder / "events.jsonl"
    if any(row.get("type") in ("item.started", "item.completed", "turn.completed") for row in read_jsonl(events)):
        return False
    errors = "\n".join([*failures(events), (folder / "codex.log").read_text(errors="replace")])
    flag = r"(?:['`\"](?:-m|--model)['`\"]|(?<!\w)--model\b|(?<!\w)-m\b)"
    rejection = r"unexpected|unknown|unrecognized|unsupported|not supported|not allowed|cannot be used"
    for line in errors.splitlines():
        if not re.search(rejection, line, re.I):
            continue
        if re.search(flag, line) or (model.lower() in line.lower() and re.search(r"\bmodel\b", line, re.I)):
            return True
    return False


def rate_limits(sessions):
    # A newer file or row can contain an empty placeholder. Find the latest
    # percentage for each window independently and stop once both are known.
    newest = sorted(sessions.rglob("*.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True)[:20]
    windows = {}
    for path in newest:
        found = {}
        for event in token_events(path):
            rates = event.get("rate_limits") or {}
            for name in ("primary", "secondary"):
                window = rates.get(name) or {}
                used = window.get("used_percent")
                if name not in windows and type(used) in (int, float) and math.isfinite(used):
                    # Only persist the numeric usage fields, including in the hook cache.
                    found[name] = {key: value for key in ("used_percent", "window_minutes", "resets_at")
                                   if type(value := window.get(key)) in (int, float) and math.isfinite(value)}
        windows.update(found)
        if len(windows) == 2:
            break
    return windows


def format_rate(window):
    if not window:
        return "—"
    minutes = window.get("window_minutes")
    reset = window.get("resets_at")
    reset_text = datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if reset else "—"
    return f"{window['used_percent']:g}% used, {minutes if minutes is not None else '—'} min, resets {reset_text}"
