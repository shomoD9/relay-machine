"""Run, reconcile, hand over and finish jobs for relay.cli and relay.digest.

Codex jobs are launched and supervised here (`run_codex`). Relay can't launch a
Claude agent, so for those jobs it prepares the worktree and the prompt, and
`relay done` ends them. A Claude agent on a cloud machine gets its prompt, and
returns its commits and its report, through two branches on origin
(`open_claude_cloud`, `fetch_cloud_work`). `continue_job` moves an unfinished job
to another agent.
"""

import fcntl
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from . import claude, codex
from . import git as g
from . import machines, ping, plans
from .common import CLAUDE, CODEX, RelayError, atomic_text, instant, job_agent, jobs_by_id, now, write_json


AGENTS = ("auto", CODEX, CLAUDE)
# Each agent signs a repository's journal with its own model and workspace.
LABELS = {CODEX: "GPT - Codex CLI", CLAUDE: "Claude - relay agent"}
# Exit codes for a job that no plan can take now.
THREAD, WAIT = 3, 4
# Commit, files, insertions, deletions and big files for a job that changed nothing.
NO_CHANGES = (None, 0, 0, 0, [])
LAST_WORDS_CHARS = 4000
# How long one look at a job's branch on origin may take when nobody asked for its result.
LOOK_SECONDS = 10
# What a later agent needs to know to place an unfinished job. Rows from before 2026-12-25 lack them.
PLACEMENT_FIELDS = ("needs_mac", "heavy", "minutes")


def boot_time():
    # Both platforms expose the boot instant as seconds since the Unix epoch.
    try:
        if sys.platform == "darwin":
            result = subprocess.run(["sysctl", "-n", "kern.boottime"], check=True,
                                    capture_output=True, text=True)
            match = re.search(r"\bsec\s*=\s*(\d+)", result.stdout)
        elif sys.platform.startswith("linux"):
            match = re.search(r"^btime\s+(\d+)$", Path("/proc/stat").read_text(), re.MULTILINE)
        else:
            return None
        return datetime.fromtimestamp(int(match[1]), timezone.utc) if match else None
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return None


def running_path(space, name):
    # Keep running-job locks alongside the ledger they protect.
    return space.home / "state/running" / f"{name}.lock"


@contextmanager
def reconcile_lock(space):
    # Keep this lock file in place so simultaneous readers queue on one inode.
    path = running_path(space, "reconcile")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def supervisor_state(path):
    # Open without creating a file. An absent lock is evidence for the legacy
    # boot-time check, while an acquired lock must stay held through the end row.
    try:
        lock = path.open("r+")
    except FileNotFoundError:
        yield "missing"
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield "held"
        else:
            yield "released"


def hold_job(space, job, held):
    # Mark the job as supervised until `held` closes. Keep the descriptor in
    # relay. Python opens it as non-inheritable, and Codex uses Popen's default
    # of closing extra descriptors.
    lock = held.enter_context(running_path(space, job).open("a"))
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def write_summary(folder, start, end, errors):
    # Keep both event timestamps in the on-disk summary used during review.
    summary = {**start, **end, "start_ts": start["ts"], "end_ts": end["ts"],
               "report": str(folder / "report.md"), "errors": errors}
    write_json(folder / "summary.json", summary)
    return summary


def record_interruption(space, start, reason, detected_by, **fields):
    # Use the last activity on disk to estimate elapsed time. Git may already
    # have been cleaned up, so recover usage and the summary from job artifacts.
    job = start["job"]
    folder = space.home / "jobs" / job
    events = folder / "events.jsonl"
    mtimes = []
    for log in (events, folder / "codex.log"):
        try:
            mtimes.append(log.stat().st_mtime)
        except OSError:
            pass
    elapsed = round(max(mtimes) - instant(start["ts"]).timestamp(), 3) if mtimes else None
    tokens = dict.fromkeys(codex.TOKEN_FIELDS, 0)
    if start.get("where") == machines.CLOUD:
        # A stopped supervisor can leave a thread and partial report in stdout.
        try:
            start = save_cloud_result(space, start, folder)
        except OSError:
            pass
        tokens = None
    elif job_agent(start) == CLAUDE:
        tokens = None
        fields["claude_tokens"] = claude.job_tokens(transcripts(space, start), space.config)
    elif folder.is_dir():
        try:
            tokens = codex.usage(events, space.path("codex_sessions"))
        except OSError:
            pass
    end = space.record(
        "end", job, status="interrupted", exit_code=None, duration_s=elapsed, codex_tokens=tokens,
        commit=None, files_changed=0, insertions=0, deletions=0, big_files=[],
        reason=reason, detected_by=detected_by, **fields,
    )
    running_path(space, job).unlink(missing_ok=True)
    if folder.is_dir():
        write_summary(folder, start, end, [reason])


def reconcile(space, detected_by):
    """End the open jobs that nobody works on any more.

    Returns what origin said about each Claude cloud job it had to ask about:
    True when the job's report is there.
    """
    reports = {}
    # Serialize recovery and manual close. Supervisors take their own lock
    # before publishing a start, so a held lock always takes precedence.
    with reconcile_lock(space):
        boot, checked_boot = None, False
        for job, events in jobs_by_id(space.rows()).items():
            if "end" in events:
                continue
            start = events["start"]
            path = running_path(space, job)
            with supervisor_state(path) as state:
                if state == "held":
                    continue
                if job_agent(start) == CLAUDE:
                    # Nothing supervises a Claude agent, so only its lease says when to give up.
                    lease = start.get("lease_until")
                    if not lease or now() < instant(lease):
                        continue
                    if start.get("where") == machines.CLAUDE_CLOUD:
                        # The session may have finished on time and wait for relay done.
                        # Without an answer from origin nobody can tell, so keep the job.
                        try:
                            reports[job] = report_ready(start)
                        except RelayError:
                            reports[job] = False
                            continue
                        if reports[job]:
                            continue
                    reason = f"its lease ended at {instant(lease).astimezone():%Y-%m-%d %H:%M} without relay done"
                elif state == "released":
                    pid = f" {start['pid']}" if start.get("pid") is not None else ""
                    reason = f"relay process{pid} stopped before Codex finished"
                else:
                    # A restart is the only automatic evidence for an old start.
                    if not checked_boot:
                        boot, checked_boot = boot_time(), True
                    if boot is None or boot <= instant(start["ts"]):
                        continue
                    reason = f"this computer restarted at {boot.astimezone():%Y-%m-%d %H:%M} after the job started"
                # A supervisor may have completed since the initial snapshot.
                if "end" not in get_job(space, job):
                    record_interruption(space, start, reason, detected_by)
    return reports


def close(space, args):
    # Share recovery's mutex so concurrent close and status calls agree on
    # which command wrote the end. A live supervisor retains ownership.
    with reconcile_lock(space):
        get_job(space, args.job)
        path = running_path(space, args.job)
        with supervisor_state(path) as state:
            events = get_job(space, args.job)
            if "end" in events:
                raise RelayError(f"Job {args.job} already ended with status {events['end']['status']}.")
            start = events["start"]
            if state == "held":
                pid = f" (pid {start['pid']})" if start.get("pid") is not None else ""
                raise RelayError(f"relay is still supervising this job{pid}")
            record_interruption(space, start, args.reason, "close",
                                claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    print(f"{args.job}  interrupted")
    return 0


def reserve_folder(space, title):
    # mkdir arbitrates duplicate titles even across simultaneous runs in different repos.
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].rstrip("-") or "job"
    prefix = f"{now():%Y%m%d-%H%M}-{slug}"
    # A "keep" row records work Claude kept, so it names no job.
    previous = {row["job"] for row in space.rows() if "job" in row}
    jobs = space.home / "jobs"
    jobs.mkdir(exist_ok=True)
    number = 1
    while True:
        folder = jobs / (prefix if number == 1 else f"{prefix}-{number}")
        if folder.name in previous:
            number += 1
            continue
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            number += 1


def prompt(brief, workdir, branch, report, cloud=False, agent=CODEX, setup=""):
    # The cloud starts in a fresh checkout and owns the commit and push.
    # Local jobs leave Git to relay. Claude hands its report back as a message.
    job, delivery = report.parent.name, ""
    if cloud:
        rules = f"""Fetch and check out the relay job branch before making any edits:

```sh
git fetch origin {branch}
git switch -c {branch} FETCH_HEAD
```

Work only in that checkout on `{branch}`. """
        if agent == CODEX:
            rules += f"""When finished, stage all job changes,
create one commit with the trailer `Relay-Job: {job}`, and push
only that branch with `git push origin HEAD:{branch}`.
"""
            report_rule = "Put the report in your final message."
        else:
            # Nothing but origin brings a Claude session's work back, so it pushes as it goes.
            rules += f"""Commit after each
finished numbered item of the brief, and push after each commit with
`git push origin HEAD:{branch}`, so that little is lost if this session is cut
off. End every commit message with the trailer `Relay-Job: {job}`.
Push nothing else, open no pull request, and never push the default branch.
"""
            report_rule = "Deliver the report as the last section says."
            delivery = report_delivery(job, branch)
        stop_rule = "credentials, accounts, deploys or publishing beyond the job branch"
    elif agent == CLAUDE:
        rules = f"""Work only in `{workdir}` on branch `{branch}`. Write nothing outside
that checkout except temporary files. Do not commit, push, switch branches or
rewrite history. Relay commits after you exit.
"""
        report_rule = "Put the report in your final message. Do not write a report file."
        stop_rule = "credentials, accounts, deploys or publishing"
    else:
        rules = f"""Work only in `{workdir}` on branch `{branch}`, with the report path below as the
only write outside that checkout. Do not commit, push, switch branches or
rewrite history. Relay commits after you exit.
"""
        report_rule = f"Write the report to `{report}`."
        stop_rule = "credentials, accounts, deploys or publishing"
    # A Claude cloud session gets the brief byte for byte, including blank lines at its end.
    return (brief if delivery else brief.rstrip()) + setup + f"""

## Relay rules

{rules.rstrip()} Follow the repository's
AGENTS.md or CLAUDE.md rules, including its design document, journal
(model and workspace `{LABELS[agent]}`), and code-comment rules.

{report_rule} Include a one-line outcome, files changed,
checks run and their results, and anything incomplete or unverified.
Include a "Risky" section listing deletions, migrations, security, money,
or files outside the repository. Stop and report if the brief is ambiguous
or a step needs {stop_rule}.
""" + delivery


def report_delivery(job, branch):
    # How a Claude cloud session hands its report over. fetch_cloud_work reads it.
    return f"""
## Deliver the report

Do this when the work is finished, and also when you stop early. Relay treats the
job as unfinished until this commit is the last one on `{branch}`.

1. Commit and push all the work, so that `git status` shows no changes.
2. Write the report to `/tmp/relay-report.txt`. The first line is
   `Relay-Report: {job}`, the second line is empty, and the
   report starts on the third. The report is not a file in the repository.
3. Save this script as `/tmp/relay-usage.py`. It prints token counts and model
   names, and nothing else from the session's logs.

```python
{claude.USAGE_SCRIPT.rstrip()}
```

4. Run these commands. They add the script's output as the report's last line,
   and push the report as the message of an empty commit.

```sh
(echo; python3 /tmp/relay-usage.py) >> /tmp/relay-report.txt
git commit --allow-empty --cleanup=verbatim -F /tmp/relay-report.txt
git push origin HEAD:{branch}
```

5. Give the same report as your final message.
"""


def check_disk(space):
    # Measure the volume that holds the worktrees before creating any files there.
    root = space.path("worktree_root")
    ancestor = root
    while not ancestor.exists():
        ancestor = ancestor.parent
    minimum = space.config["min_free_gb"]
    if shutil.disk_usage(ancestor).free < minimum * 10**9:
        raise RelayError(f"Worktree needs at least {minimum:g} GB free at {root}.")
    root.mkdir(parents=True, exist_ok=True)


def prepare(space, repo, mode, where=machines.MAC):
    original = g.branch(repo)
    if not original:
        raise RelayError("Check out a named branch before starting a relay job.")
    base = g.value(repo, "rev-parse", "HEAD")
    dirty = g.dirty_paths(repo)
    if where == machines.CLOUD and dirty:
        raise RelayError("Codex Cloud cannot see uncommitted changes. Use --where mac or commit your changes first.")
    if where == machines.CLAUDE_CLOUD and dirty:
        print(f"{len(dirty)} uncommitted files are not part of this job.")
    if mode == "auto":
        mode = "worktree" if dirty else "in-place"
    if mode == "in-place":
        g.git_idle(repo)
        if dirty:
            raise RelayError("In-place mode requires a clean checkout. Use --mode worktree.")
    else:
        check_disk(space)
    return original, base, mode


def job_checkout(start, collected=None):
    # Both delivery paths require the same checkout and unchanged starting HEAD.
    # A cloud job may already hold what an interrupted relay done collected.
    workdir = Path(start["workdir"])
    if g.branch(workdir) != start["branch"] or g.value(workdir, "rev-parse", "HEAD") not in (start["base"], collected):
        raise RelayError("The job branch or its HEAD changed while the agent worked. Inspect the checkout.")
    g.git_idle(workdir)
    return workdir


def commit_job(space, start):
    workdir = job_checkout(start)
    sha, big = commit_changes(space, start, workdir)
    return commit_stats(workdir, start["base"], sha, big) if sha else NO_CHANGES


def commit_changes(space, start, workdir):
    # Relay can run on its own checkout. Leave job artifacts from every
    # concurrent run and the shared ledger for separate review.
    scope = []
    if space.home == workdir:
        scope = ["--", ".", ":(exclude)ledger.jsonl", ":(exclude)jobs"]
    g.git(workdir, "add", "-A", *scope)
    diff = g.git(workdir, "diff", "--cached", "--quiet", "HEAD", *scope, check=False)
    if diff.returncode == 0:
        return None, []
    if diff.returncode != 1:
        raise RelayError("Git could not inspect the staged changes.")
    added = g.git(workdir, "diff", "--cached", "--diff-filter=A", "--name-only",
                  "--no-renames", "-z", "HEAD", *scope).stdout
    big = big_files(space, workdir, added)
    g.git(workdir, "commit", "-m", start["title"], "-m", f"Relay-Job: {start['job']}")
    return g.value(workdir, "rev-parse", "HEAD"), big


def big_files(space, workdir, added, tree=""):
    # Read sizes from the staging index for Mac jobs or the cloud commit tree.
    big = []
    for raw in filter(None, added.split(b"\0")):
        path = os.fsdecode(raw)
        # A gitlink has no file size in this repository.
        size = g.git(workdir, "cat-file", "-s", f"{tree}:{path}", check=False)
        if size.returncode == 0 and int(size.stdout) > space.config["big_file_bytes"]:
            big.append({"path": path, "bytes": int(size.stdout)})
    return big


def commit_stats(workdir, base, sha, big):
    # Both delivery paths feed review the same diff statistics.
    stats = g.git(workdir, "diff", "--numstat", "--no-renames", "-z", base, sha).stdout
    entries = [record.split(b"\t", 2) for record in stats.split(b"\0") if record]
    insertions, deletions = (sum(int(record[i]) for record in entries if record[i] != b"-") for i in (0, 1))
    return sha, len(entries), insertions, deletions, big


@dataclass(frozen=True)
class CloudWork:
    # The last commit that holds work, and the report once a Claude session delivered it.
    sha: str
    report: str = None


def report_text(repo, start, sha):
    # Return the report if this commit delivers one. Its subject must be exact,
    # and a subject in Git ends at the first blank line.
    message = g.git(repo, "cat-file", "commit", sha).stdout.partition(b"\n\n")[2].decode(errors="replace")
    subject = re.match(rf"\s*Relay-Report: {re.escape(start['job'])}[^\S\n]*(?:\n[^\S\n]*(?:\n|\Z)|\Z)", message)
    return message[subject.end():] if subject else None


def report_ready(start):
    # Ask origin whether a Claude cloud session has delivered its report.
    repo = Path(start["repo"])
    if not repo.is_dir():
        return False
    tip = g.fetch_branch(repo, start["branch"], LOOK_SECONDS)
    return tip is not None and report_text(repo, start, tip) is not None


def fetch_cloud_work(repo, start):
    """Fetch what a cloud agent pushed. Returns None when origin no longer has the branch.

    An empty commit that carries a report is a message to relay. The work ends at
    its parent, so that the message never reaches the user's branch.
    """
    branch, report = start["branch"], None
    try:
        sha = g.fetch_branch(repo, branch)
    except g.Unreachable:
        after = " after Codex Cloud finished" if start["where"] == machines.CLOUD else ""
        raise g.Unreachable(f"Could not fetch {branch} from origin{after}.") from None
    if sha is None:
        return None
    if start["where"] == machines.CLAUDE_CLOUD:
        report = report_text(repo, start, sha)
        # A session that corrected its report leaves two such commits in a row.
        while report_text(repo, start, sha) is not None:
            parent = g.git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False)
            if parent.returncode or g.changed_paths(repo, f"{sha}^", sha):
                break
            sha = os.fsdecode(parent.stdout.strip())
    if g.git(repo, "merge-base", "--is-ancestor", start["base"], sha, check=False).returncode:
        raise RelayError(f"The commit on origin is not a fast-forward of {branch}.")
    return CloudWork(sha, report)


def fast_forward(workdir, sha):
    g.git(workdir, "-c", "merge.autostash=false", "merge", "--ff-only", "--no-overwrite-ignore", sha)


def collect_cloud_job(space, start, sha):
    # Move the job's checkout to the commit a cloud agent pushed.
    base = start["base"]
    workdir = job_checkout(start, sha)
    if sha == base:
        return NO_CHANGES
    # Compute the review data before moving the checkout. Git protects local files.
    added = g.git(workdir, "diff", "--diff-filter=A", "--name-only", "--no-renames", "-z", base, sha).stdout
    stats = commit_stats(workdir, base, sha, big_files(space, workdir, added, sha))
    job_checkout(start, sha)
    fast_forward(workdir, sha)
    return stats


def codex_cloud_work(start):
    # Codex Cloud says when it finished, so a branch without a new commit is a failure.
    work = fetch_cloud_work(job_checkout(start), start)
    if work is None:
        raise RelayError(f"Could not fetch {start['branch']} from origin after Codex Cloud finished.")
    if work.sha == start["base"]:
        raise RelayError(f"Codex Cloud pushed no new commit to {start['branch']}.")
    return work.sha


def save_cloud_result(space, start, folder):
    # Store the last streamed agent message where local jobs leave their report.
    thread, report = codex.cloud_result(folder / "events.jsonl")
    if thread is not None and thread != start.get("cloud_thread"):
        start = space.update_start(start, cloud_thread=thread)
    if report is not None:
        report = report.rstrip("\n") + "\n"
        atomic_text(folder / "last-message.md", report)
        atomic_text(folder / "report.md", report)
    return start


def choose_agent(space, job_class, agent, exclude=()):
    # The caller holds plans.route_lock until the job's start row is written.
    if agent not in AGENTS:
        raise RelayError(f"Unknown agent: {agent}")
    if agent != "auto":
        return plans.route(space, job_class, agent=agent)
    return plans.route(space, job_class, exclude=exclude)


def declined(route):
    # No job was started. Say why, and what the thread can do about it.
    thread = route["action"] == "thread"
    print("No plan has room for a background job." if thread else "No plan can take this job now.")
    print(*route["reasons"], sep="\n")
    if route["wait_until"]:
        print(f"Room opens at {route['wait_until']}")
    if thread:
        print('Do the work in this thread: relay keep --reason plans-full --lines N --note "WHY"')
    return THREAD if thread else WAIT


def run(space, args):
    reconcile(space, "run")
    repo = g.checkout(args.repo)
    title = args.title.strip()
    if not title or title.splitlines() != [title]:
        raise RelayError("The job title must be one nonempty line.")
    brief = Path(args.brief).expanduser().read_bytes()
    agent = machines.agent_for(args.where, args.agent)
    # Serialize relay writes across all worktrees of the same repository.
    with space.repo_lock(g.common_dir(repo)), ExitStack() as held:
        with plans.route_lock(space):
            route = choose_agent(space, args.job_class, agent)
            if route["action"] != "run":
                return declined(route)
            agent = route["agent"]
            # The session that starts a Claude agent chooses its model.
            mode, model, effort, search = "worktree", None, None, False
            if agent == CODEX:
                mode, model, effort, search = args.mode, args.model, args.effort, getattr(args, "search", False)
            placement = machines.placement(repo, args, space.config.get("machines", {}), args.where, agent)
            original, base, mode = prepare(space, repo, mode, placement["where"])
            why = {"why": args.why} if args.why else {}
            start = open_job(
                space, held, repo, route, brief, placement, original_branch=original, mode=mode, base=base,
                title=title, model=model, effort=effort, search=search, **{"class": args.job_class}, **why,
                **{key: getattr(args, key) for key in PLACEMENT_FIELDS},
            )
        return launch(space, repo, start, args.stall_minutes)


def open_job(space, held, repo, route, brief, placement, work="", **fields):
    # Create the folder, prompt, branch and checkout, then record the start row.
    # `work` tells a second agent what the first one did.
    agent, text = route["agent"], brief.decode("utf-8")
    cloud = placement["where"] in machines.CLOUDS.values()
    setup = machines.setup_section(space, repo, fields["base"]) if cloud else ""
    if work:
        text = text.rstrip() + work
    if agent == CODEX:
        # A missing executable must fail before anything exists.
        codex.find_binary()
    folder = reserve_folder(space, fields["title"])
    job = folder.name
    if agent == CODEX:
        hold_job(space, job, held)
    else:
        # A Claude agent has no supervisor and no lock. The lease stands in for both.
        fields["lease_until"] = (now() + timedelta(hours=space.config.get("lease_hours", 3))).isoformat()
    branch = f"relay/{job}"
    in_place = fields["mode"] == "in-place"
    workdir = repo if in_place else space.path("worktree_root") / f"{repo.name}-{job}"
    (folder / "brief.md").write_bytes(brief)
    (folder / "prompt.md").write_text(
        prompt(text, workdir, branch, folder / "report.md", cloud, agent, setup), encoding="utf-8")
    if in_place:
        g.git(repo, "switch", "--no-overwrite-ignore", "-c", branch, fields["base"])
    else:
        g.git(repo, "worktree", "add", "-b", branch, str(workdir), fields["base"])
    boot = boot_time()
    if cloud and agent == CODEX:
        placement["cloud_thread"] = None
    return space.record(
        "start", job, repo=str(repo), branch=branch, workdir=str(workdir), agent=agent, route=route["reasons"],
        claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"), pid=os.getpid() if agent == CODEX else None,
        boot=boot.isoformat() if boot is not None else None, **placement, **fields,
    )


def launch(space, repo, start, stall_minutes):
    # Give the optional ping time to finish while Codex runs.
    ping.activity(space.home)
    if job_agent(start) == CODEX:
        return run_codex(space, repo, start, stall_minutes)
    if start["where"] == machines.CLAUDE_CLOUD:
        return open_claude_cloud(space, repo, start)
    path = space.home / "jobs" / start["job"] / "prompt.md"
    print(f"{start['job']}  ready for a Claude agent")
    print(f"Prompt {line(path)}")
    print(f"Worktree {line(start['workdir'])}")
    print(f"Lease until {start['lease_until']}")
    print("Next steps:")
    # The job id in the agent's first message is how relay finds its tokens later.
    print(f'1. Start a background Claude agent (the Agent tool, or a new session for long work) with: '
          f'"Read {line(path)} and carry it out."')
    print(f"2. When it reports back, run: relay done {start['job']}  "
          "(add --failed if the work is unfinished, or --limit if Claude's usage limit stopped it)")
    return 0


def brief_branch(start):
    # The branch whose only commit carries the prompt to a Claude cloud session.
    return f"{start['branch']}-brief"


def open_claude_cloud(space, repo, start):
    # Put the job branch and the prompt on origin, then say how to start the
    # session. Relay can't start it: only the Claude session that called relay can.
    job, branch = start["job"], start["branch"]
    folder = space.home / "jobs" / job
    pushed, tick = False, time.monotonic()
    with ExitStack() as held:
        # Hold the job's lock during the pushes, so that a concurrent close can't end it halfway.
        hold_job(space, job, held)
        held.callback(running_path(space, job).unlink, missing_ok=True)
        try:
            # Bytes from the file, so that the session reads exactly what the job folder keeps.
            message = f"Relay-Brief: {job}\n\n".encode() + (folder / "prompt.md").read_bytes()
            carrier = g.message_commit(repo, start["base"], message)
            g.push_job_branch(repo, branch)
            pushed = True
            g.push_job_branch(repo, brief_branch(start), carrier)
        except (OSError, RelayError) as error:
            errors = [f"Could not push {brief_branch(start) if pushed else branch} to origin "
                      f"for a Claude cloud session. {error}"]
            if pushed:
                # Without its brief the job branch is useless. If origin is gone now,
                # relay drop has to remove the branch later, so the row must say it exists.
                try:
                    g.delete_job_branch(repo, branch)
                    pushed = False
                except RelayError as cleanup:
                    errors.append(f"{branch} is still on origin. {cleanup} relay drop {job} removes it.")
            end = space.record(
                "end", job, status="failed", exit_code=None, duration_s=round(time.monotonic() - tick, 3),
                codex_tokens=None, claude_tokens=None, commit=None, files_changed=0, insertions=0, deletions=0,
                big_files=[], reason=errors[0], cloud_branch_pushed=pushed,
            )
            print_summary(repo, folder, write_summary(folder, start, end, errors))
            print("rerun with --where mac")
            if start.get("continues"):
                # A new run would start without the first agent's commits.
                print(f"To keep the work so far, continue it on this computer instead: relay handover {job}")
            return 1
    print(f"{job}  ready for a Claude cloud session")
    print(f"Repository {machines.github_origin(repo)}")
    print(f"Title {start['title']}")
    print(f"Lease until {start['lease_until']}")
    print("Next steps:")
    print("1. Start a cloud session with the session tool (target cloud, that repository, that title) "
          "and this exact prompt:")
    print(f"Run `git fetch origin {brief_branch(start)} && git log -1 --format=%B FETCH_HEAD`. "
          "The commit message it prints is your whole brief from Relay. Carry it out.")
    print("Background for the session tool: A job from Relay, which hands coding work to agents. Its whole brief is in "
          "the message of a commit on GitHub, and Relay collects the result from the job branch.")
    print(f"2. When the app says the session's turn ended, run: relay done {job}")
    print(f"If the app won't start the session, run the job on this computer: relay local {job}")
    return 0


def local(space, args):
    """Turn a prepared Claude cloud job into a local one.

    The desktop app decides whether a cloud session may start. When it refuses,
    the job already has its branches on origin and a prompt for a cloud machine.
    """
    job = args.job
    start = open_claude_job(space, job)
    repo = recorded_checkout(start)
    with space.repo_lock(g.common_dir(repo)), ExitStack() as held:
        with reconcile_lock(space):
            start = open_claude_job(space, job)
            if start.get("where") != machines.CLAUDE_CLOUD:
                raise RelayError(f"Job {job} already runs on this computer.")
            hold_job(space, job, held)
        held.callback(running_path(space, job).unlink, missing_ok=True)
        work = fetch_cloud_work(repo, start)
        if work and (work.report is not None or work.sha != start["base"]):
            raise RelayError(f"A cloud session has already pushed work for this job. Collect it with: relay done {job}")
        # Keep the brief and any earlier agent's work, and replace what follows them.
        path = space.home / "jobs" / job / "prompt.md"
        text = path.read_text(encoding="utf-8").rpartition("\n\n## Relay rules\n")[0]
        text = text.removesuffix(machines.setup_section(space, repo, start["base"]))
        delete_cloud_branches(repo, start)
        atomic_text(path, prompt(text, start["workdir"], start["branch"], path.with_name("report.md"), agent=CLAUDE))
        reason = "because no cloud session was started"
        placed = machines.decision(CLAUDE, machines.MAC, f"selected {reason}", f"skipped {reason}")
        # The first lease ran while the job waited for a session.
        lease = now() + timedelta(hours=space.config.get("lease_hours", 3))
        start = space.update_start(start, **placed, lease_until=lease.isoformat())
    return launch(space, repo, start, space.config["stall_minutes"])


def run_codex(space, repo, start, stall_minutes):
    # Supervise Codex, commit what it wrote and record the end. The caller holds
    # the repo lock and the job's own lock.
    job, branch, workdir = start["job"], start["branch"], Path(start["workdir"])
    folder = space.home / "jobs" / job
    cloud = start["where"] == machines.CLOUD
    model, effort = start["model"], start["effort"]
    # An interrupted, failed or stalled process may leave work to review.
    tick = time.monotonic()
    status, exit_code = "failed", None
    sha, files, insertions, deletions, big = NO_CHANGES
    errors = []
    extra = {}
    try:
        if cloud:
            try:
                g.push_job_branch(repo, branch)
            except RelayError as error:
                # A failed initial push leaves no branch that this job can safely delete.
                extra["cloud_branch_pushed"] = False
                raise RelayError(f"Could not push {branch} to origin for Codex Cloud. {error}") from error
        binary = codex.find_binary()
        exit_code, stalled = codex.supervise(
            binary, workdir, folder, model, effort, stall_minutes, search=start["search"], cloud=cloud,
        )
        # Drop the model flag only when the CLI rejected it before doing work.
        if cloud and model is not None and exit_code and not stalled and codex.cloud_refused_model(folder, model):
            start = space.update_start(start, model="cloud-default")
            exit_code, stalled = codex.supervise(
                binary, workdir, folder, None, effort, stall_minutes, cloud=True,
            )
        status = "stalled" if stalled else "done" if exit_code == 0 else "failed"
    except KeyboardInterrupt as error:
        status = "interrupted"
        reason = str(error) or "interrupted with Ctrl-C"
        extra["reason"] = reason
        errors.append(reason)
    except (OSError, RelayError) as error:
        errors.append(str(error))
    elapsed = round(time.monotonic() - tick, 3)
    try:
        if cloud:
            start = save_cloud_result(space, start, folder)
            if status == "done":
                sha, files, insertions, deletions, big = collect_cloud_job(space, start, codex_cloud_work(start))
        else:
            sha, files, insertions, deletions, big = commit_job(space, start)
    except (OSError, RelayError) as error:
        if status == "done":
            status = "failed"
        errors.append(str(error))
    # Cloud jobs have no local rollout or measured token count.
    tokens = None
    if not cloud:
        try:
            tokens = codex.usage(folder / "events.jsonl", space.path("codex_sessions"))
        except OSError:
            tokens = dict.fromkeys(codex.TOKEN_FIELDS, 0)
            errors.append("Could not read Codex usage.")
    # Codex's own refusals (usage limit and the like) go in the ledger so the
    # steward can tell a limit failure from a bad brief.
    try:
        refusals = codex.failures(folder / "events.jsonl")
    except OSError:
        refusals = []
    errors.extend(refusals)
    if refusals:
        extra["codex_errors"] = refusals
    limit = status in ("failed", "stalled") and codex.hit_limit(refusals)
    if limit:
        extra["limit"] = True
    if cloud and status == "failed":
        if not errors:
            errors.append(f"Codex Cloud exited with status {exit_code}. See codex.log for details.")
        extra["reason"] = errors[0]
    end = space.record(
        "end", job, status=status, exit_code=exit_code, duration_s=elapsed, codex_tokens=tokens,
        commit=sha, files_changed=files, insertions=insertions, deletions=deletions, big_files=big,
        **extra,
    )
    running_path(space, job).unlink(missing_ok=True)
    summary = write_summary(folder, start, end, errors)
    print_summary(repo, folder, summary)
    if limit:
        return after_limit(space, repo, start)
    if cloud and status != "done":
        print("rerun with --where mac")
    return 0 if status == "done" else 1


def recorded_checkout(start):
    # Resolve and verify the saved checkout before changing a job.
    repo = Path(start["repo"])
    if g.checkout(repo) != repo:
        raise RelayError("The recorded checkout is unavailable.")
    return repo


def transcripts(space, start):
    # The session logs of the Claude agent that did this job. A cloud session's stay on its machine.
    if start.get("where") == machines.CLAUDE_CLOUD:
        return []
    return claude.job_transcripts(space.path("claude_projects"), space.config, start["job"], instant(start["ts"]))


def open_claude_job(space, job):
    # Only a Claude job that is still running can be ended by hand.
    events = get_job(space, job)
    if job_agent(events["start"]) != CLAUDE:
        raise RelayError(f"Job {job} is Codex's. Relay supervises it and records its end.")
    if "end" in events:
        raise RelayError(f"Job {job} already ended with status {events['end']['status']}. "
                         f"Unfinished work continues with: relay handover {job}")
    return events["start"]


def collect_claude_cloud(space, start, unfinished):
    """Bring a Claude cloud session's commits and report to this computer.

    Returns the same statistics as commit_job, and the session's tokens. Raises,
    and leaves the job as it was, when origin doesn't answer or the session has
    delivered no report. `unfinished` accepts whatever was pushed.
    """
    job, branch, repo = start["job"], start["branch"], Path(start["repo"])
    try:
        work = fetch_cloud_work(repo, start)
    except g.Unreachable as error:
        raise g.Unreachable(f"{error} The job stays open. Run relay done {job} again once origin is reachable, "
                            f'or end it without its work: relay close {job} --reason "WHY"') from None
    if not unfinished and (work is None or work.report is None):
        if work is None:
            found = f"Origin no longer has {branch}"
        else:
            commits = int(g.value(repo, "rev-list", "--count", f"{start['base']}..{work.sha}"))
            found = f"The session has pushed {commits} commit{'' if commits == 1 else 's'} but no report"
        raise RelayError(f"{found}. It may still be working, so the job stays open. To end it anyway, run "
                         f"relay done {job} --failed, or relay done {job} --limit if Claude's usage limit stopped it.")
    if work is None:
        return NO_CHANGES, None
    tokens = save_cloud_report(space, start, work)
    return collect_cloud_job(space, start, work.sha), tokens


def save_cloud_report(space, start, work):
    # Store the report with the other job files, and return the tokens it names.
    if work.report is None:
        return None
    report, usage = claude.take_usage(work.report)
    atomic_text(space.home / "jobs" / start["job"] / "report.md", report)
    return claude.reported_tokens(usage, space.config)


def read_supplied_report(source):
    # Read stdin as UTF-8 when it offers a byte stream, and tolerate malformed
    # bytes in either source. Empty and unreadable input leave the job open.
    # Python has no stdin object, hence the AttributeError, when it was closed.
    label = "stdin" if source == "-" else source
    message = f"Can't read a report from {label}. The job is still open."
    try:
        if source == "-":
            text = getattr(sys.stdin, "buffer", sys.stdin).read()
            if isinstance(text, bytes):
                text = text.decode("utf-8", errors="replace")
        else:
            text = Path(source).read_text(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        raise RelayError(message) from None
    if not text.strip():
        raise RelayError(message)
    return text


def save_local_report(path, logs):
    # Without an explicit source, use the agent's report or its last reply.
    try:
        if path.read_text(encoding="utf-8").strip():
            return True
    except FileNotFoundError:
        pass
    text = claude.last_reply(logs)
    if text:
        atomic_text(path, text)
    return bool(text)


def done(space, args):
    # End a job that relay did not supervise, as run_codex does for Codex.
    job = args.job
    start = open_claude_job(space, job)
    cloud = start.get("where") == machines.CLAUDE_CLOUD
    if args.session and not cloud:
        raise RelayError(f"--session names a Claude cloud session, and job {job} ran on this computer.")
    if args.report is not None and cloud:
        raise RelayError("--report supplies a report for a Claude job on this computer.")
    repo = recorded_checkout(start)
    with space.repo_lock(g.common_dir(repo)), ExitStack() as held:
        # Hold the job's lock like a supervisor, so that an expiring lease or a
        # concurrent close can't end the job while its work is being committed.
        with reconcile_lock(space):
            start = open_claude_job(space, job)
            hold_job(space, job, held)
        held.callback(running_path(space, job).unlink, missing_ok=True)
        status = "failed" if args.failed or args.limit else "done"
        changes, errors, extra = NO_CHANGES, [], {}
        # Check a supplied report before anything else, so that a bad path leaves
        # the job open, even with --failed or --limit. Read the logs before the
        # commit too. Once it exists, a retry would find HEAD moved.
        folder = space.home / "jobs" / job
        report = folder / "report.md"
        if args.report is not None:
            atomic_text(report, read_supplied_report(args.report))
        logs = transcripts(space, start)
        tokens = claude.job_tokens(logs, space.config)
        if not cloud and args.report is None and not save_local_report(report, logs) and status == "done":
            raise RelayError("No report from this job's agent. Save its final message to a file and run: "
                             f"relay done {job} --report FILE. If it stopped early, run: relay done {job} --failed")
        try:
            if cloud:
                changes, tokens = collect_claude_cloud(space, start, args.failed or args.limit)
            else:
                changes = commit_job(space, start)
        except g.Unreachable:
            # Ending the job now would leave its commits behind on origin.
            raise
        except (OSError, RelayError) as error:
            # The thread can fix the checkout and run this again. After a limit
            # the job has to end anyway, and the handover retries the commit.
            if not args.limit:
                raise
            errors.append(str(error))
        if args.limit:
            extra["limit"] = True
            errors.append("Claude hit its usage limit.")
        if args.note:
            extra["note"] = args.note
        if args.session:
            extra["cloud_session"] = args.session
        sha, files, insertions, deletions, big = changes
        end = space.record(
            "end", job, status=status, exit_code=None,
            duration_s=round((now() - instant(start["ts"])).total_seconds(), 3), codex_tokens=None,
            claude_tokens=tokens, commit=sha, files_changed=files, insertions=insertions, deletions=deletions, big_files=big,
            claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"), **extra,
        )
        print_summary(repo, folder, write_summary(folder, start, end, errors))
        return after_limit(space, repo, start) if args.limit else 0


def after_limit(space, repo, start):
    # The end row and the summary are already out. Whatever goes wrong from here
    # must leave the partial work where it is and say how to continue it.
    job = start["job"]
    with ExitStack() as held:
        try:
            plans.exhausted(space, job_agent(start))
            new, code = continue_job(space, held, repo, job, "auto")
        except Exception as error:
            print(f"Relay could not hand this job over: {type(error).__name__}: {line(error)}")
            print(f"Its work is still on {start['branch']} in {line(repo)}. Try again with: relay handover {job}")
            return 1
        return launch(space, repo, new, space.config["stall_minutes"]) if new else code


def handover(space, args):
    reconcile(space, "handover")
    # Check before taking the repo lock, which a running Codex job holds.
    start = unfinished_job(space, args.job)["start"]
    repo = recorded_checkout(start)
    with space.repo_lock(g.common_dir(repo)), ExitStack() as held:
        new, code = continue_job(space, held, repo, args.job, args.agent)
        return launch(space, repo, new, space.config["stall_minutes"]) if new else code


def unfinished_job(space, job):
    # Only a job that ended without finishing, and that nobody continued, can move.
    events = get_job(space, job)
    if "land" in events or "drop" in events:
        raise RelayError(f"Job {job} has already been landed or dropped.")
    if "end" not in events:
        raise RelayError(f"Job {job} is still running.")
    if events["end"]["status"] == "done":
        raise RelayError(f"Job {job} is done. Review it, then land or drop it.")
    for other, later in jobs_by_id(space.rows()).items():
        # A dropped continuation no longer counts, unless a third agent took it over.
        dropped = "drop" in later and not later["drop"].get("superseded_by")
        if later["start"].get("continues") == job and not dropped:
            raise RelayError(f"Job {job} already continues as {other}.")
    return events


def continue_job(space, held, repo, job, agent):
    """Move an unfinished job to a new job on top of its partial work.

    Returns the new start row and None, or None and an exit code when no plan
    has room. The caller holds the repo lock and launches the new job.
    """
    events = unfinished_job(space, job)
    start, end = events["start"], events["end"]
    folder = space.home / "jobs" / job
    brief = (folder / "brief.md").read_bytes()
    old = job_agent(start)
    tip = save_partial(space, repo, events)
    with plans.route_lock(space):
        route = choose_agent(space, start["class"], agent, exclude=(old,) if end.get("limit") else ())
        if route["action"] != "run":
            code = declined(route)
            when = f" after {route['wait_until']}" if route["wait_until"] else ""
            print(f"The work so far stays on {start['branch']}. Continue it{when} with: relay handover {job}")
            return None, code
        check_disk(space)
        return_checkout(repo, start)
        # Keep the flags a local Codex job was started with. Otherwise use the defaults.
        config, search = space.config, start.get("search", False)
        settings = start if old == CODEX and start.get("where") != machines.CLOUD else config
        model, effort = settings.get("model"), settings.get("effort")
        if route["agent"] == CLAUDE:
            model, effort, search = None, None, False
        first_base = start.get("first_base", start["base"])
        known = {key: start[key] for key in PLACEMENT_FIELDS if key in start}
        placement = continuation_placement(space, repo, route["agent"], known, end)
        cloud = placement["where"] == machines.CLAUDE_CLOUD
        new = open_job(
            space, held, repo, route, brief, placement,
            work=work_so_far(space, repo, start, end, first_base, tip, cloud),
            original_branch=start["original_branch"], mode="worktree", base=tip, first_base=first_base,
            title=start["title"], model=model, effort=effort, search=search, continues=job,
            **{"class": start["class"]}, **known,
        )
    print(f"{job}  continues as {new['job']}")
    try:
        retire(space, repo, events, tip, new["job"])
    except (OSError, RelayError) as error:
        # The new job already holds the commits, so leftovers only need a cleanup.
        print(f"Relay could not remove the old branch or worktree: {line(error)} Clean up with: relay drop {job}")
    return new, None


def continuation_placement(space, repo, agent, known, end):
    # Codex continues on the Mac. A Claude job is placed like a new one, when the
    # first job's row says what it needs. After a failed push the Mac is what is left.
    config = space.config.get("machines", {})
    if (agent == CODEX or len(known) < len(PLACEMENT_FIELDS) or "cloud_branch_pushed" in end
            or config.get("default_where") == machines.MAC):
        return machines.continuation(agent)
    return machines.placement(repo, SimpleNamespace(**known), config, agent=agent)


def pushed_to_cloud(events):
    # An initial push that failed may have collided with a branch owned elsewhere.
    return (events["start"].get("where") in machines.CLOUDS.values()
            and events["end"].get("cloud_branch_pushed") is not False)


def delete_cloud_branches(repo, start):
    # A Claude cloud job has a second branch, which carried its brief.
    g.delete_job_branch(repo, start["branch"])
    if start["where"] == machines.CLAUDE_CLOUD:
        g.delete_job_branch(repo, brief_branch(start))


def save_partial(space, repo, events):
    # Commit whatever the first agent left to its own branch and return the tip.
    start = events["start"]
    branch, workdir = start["branch"], Path(start["workdir"])
    ref = f"refs/heads/{branch}"
    if g.git(repo, "show-ref", "--verify", "--quiet", ref, check=False).returncode:
        raise RelayError(f"Job branch {branch} no longer exists, so there is nothing to continue.")
    current = g.branch(workdir) if workdir.is_dir() else None
    if current == branch:
        g.git_idle(workdir)
    elif workdir.is_dir() and start["mode"] == "worktree":
        raise RelayError(f"The recorded worktree is no longer on {branch}: {workdir}.")
    elif workdir.is_dir() and g.dirty_paths(workdir):
        # The user has moved an in-place checkout on. What is there now is theirs.
        print(f"Left the uncommitted changes in {line(workdir)} alone: it is no longer on {branch}.")
    # The cloud agent may have pushed commits before it stopped. Collect them,
    # because the remote branch is deleted with the old job.
    work = fetch_cloud_work(repo, start) if pushed_to_cloud(events) else None
    if work:
        save_cloud_report(space, start, work)
        if current == branch:
            fast_forward(workdir, work.sha)
        elif g.git(repo, "merge-base", "--is-ancestor", work.sha, ref, check=False).returncode:
            if g.git(repo, "merge-base", "--is-ancestor", ref, work.sha, check=False).returncode:
                raise RelayError(f"{branch} has commits that origin's copy lacks, and the other way round.")
            # No checkout holds the branch, so move the ref itself. Git refuses if one does.
            g.git(repo, "branch", "--no-track", "--force", branch, work.sha)
    if current == branch:
        commit_changes(space, start, workdir)
    return g.value(repo, "rev-parse", "--verify", ref)


def return_checkout(repo, start):
    # Give the user's checkout back when the first agent worked in place. Git
    # refuses the switch if it would overwrite a local file.
    if start["mode"] == "in-place" and g.branch(repo) == start["branch"]:
        switch(repo, start["original_branch"])


def last_words(space, start):
    # An agent that is cut off seldom writes its report, so fall back to the last
    # thing it said.
    folder = space.home / "jobs" / start["job"]
    for name in ("report.md", "last-message.md"):
        try:
            text = (folder / name).read_text(encoding="utf-8", errors="replace").strip()
        except FileNotFoundError:
            continue
        if text:
            return text
    if job_agent(start) == CLAUDE:
        return claude.last_reply(transcripts(space, start)).strip()
    return (codex.cloud_result(folder / "events.jsonl")[1] or "").strip()


def work_so_far(space, repo, start, end, first_base, tip, cloud=False):
    # Tell the next agent who worked before it, why that stopped and what exists.
    who = "Codex" if job_agent(start) == CODEX else "A Claude agent"
    causes = ["it hit its plan's usage limit" if end.get("limit") else f"it ended as {end['status']}"]
    causes += [end[key] for key in ("reason", "note") if end.get(key)]
    if not end.get("limit"):
        causes += [text for text in end.get("codex_errors") or [] if text != end.get("reason")]
    text = f"""

## Work so far

{who} started this job as `{start['job']}` and stopped: {line('; '.join(causes))}.
"""
    if not cloud:
        # A cloud machine can't read this computer's folders.
        text += f"Its logs are in `{space.home / 'jobs' / start['job']}`.\n"
    if tip == first_base:
        text += "\nIt left no changes.\n"
    else:
        commits = g.git(repo, "log", "--reverse", "--format=%h %s", f"{first_base}..{tip}")
        stat = g.git(repo, "diff", "--stat=160,120,60", first_base, tip)
        text += f"""
Its changes are committed on your branch, on top of `{first_base}`:

```text
{commits.stdout.decode(errors='replace').rstrip()}

{stat.stdout.decode(errors='replace').rstrip()}
```
"""
    # Git tracks the prompt, so remove anything that looks like a credential.
    words = claude.excerpt(last_words(space, start), LAST_WORDS_CHARS)
    if words:
        quoted = "\n".join(f"> {row}".rstrip() for row in words.splitlines())
        text += f"\nThe last thing it wrote:\n\n{quoted}\n"
    return text + f"""
Check that work first (`git diff {first_base} HEAD`), and fix what is wrong with it.
Then finish what is missing from the brief above. Report on the whole job.
"""


def retire(space, repo, events, tip, successor):
    # Remove what the first agent used, now that the new branch holds its commits.
    start = events["start"]
    job, branch = start["job"], start["branch"]
    worktree = Path(start["workdir"]) if start["mode"] == "worktree" else None
    if g.value(repo, "rev-parse", "--verify", f"refs/heads/{branch}") != tip:
        raise RelayError(f"{branch} moved during the handover.")
    # The remote branch goes first. If origin is out of reach, everything local
    # is still there for relay drop.
    if pushed_to_cloud(events):
        delete_cloud_branches(repo, start)
    extra = {}
    if worktree and worktree.exists():
        if g.dirty_paths(worktree, ignored=True):
            # Files that Git ignores were never committed. Free the branch and
            # leave the folder for the user to look at.
            g.git(worktree, "switch", "--detach")
            extra["kept_worktree"] = str(worktree)
            print(f"Kept {line(worktree)}, because it holds files that Git ignores. Delete it once nobody needs them: "
                  f"git -C {shlex.quote(str(repo))} worktree remove --force {shlex.quote(str(worktree))}")
        else:
            g.git(repo, "worktree", "remove", str(worktree))
    elif worktree in g.other_checkouts(repo):
        # Git keeps a record of a worktree folder that was deleted by hand.
        g.git(repo, "worktree", "prune", "--expire", "now")
    g.git(repo, "branch", "-D", "--", branch)
    space.record("drop", job, branch=branch, kept_branch=False, superseded_by=successor,
                 claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"), **extra)


def line(text):
    return " ".join(str(text).splitlines())


def print_summary(repo, folder, summary):
    # Keep the terminal summary compact even when there are many large files.
    print(f"{summary['job']}  {summary['status']}  {summary['duration_s']:g}s")
    print(f"Commit {summary['commit'] or '—'}")
    print(f"Diff {summary['files_changed']} files, +{summary['insertions']} -{summary['deletions']}")
    print(f"Report {line(folder / 'report.md')}")
    big = summary["big_files"]
    names = ", ".join(f"{line(item['path'])} ({item['bytes']:,} bytes)" for item in big[:5])
    more = f", and {len(big) - 5} more in summary.json" if len(big) > 5 else ""
    print(f"Big files {names or '—'}{more}")
    by_claude = job_agent(summary) == CLAUDE
    tokens = summary.get("claude_tokens" if by_claude else "codex_tokens")
    if tokens is None:
        unknown = ("the cloud session reported no usable count" if summary.get("where") == machines.CLAUDE_CLOUD
                   else "no session log starts with this job's prompt")
        print(f"Claude tokens unknown: {unknown}" if by_claude else "Codex tokens unavailable for cloud jobs")
    else:
        print(f"{'Claude' if by_claude else 'Codex'} tokens " + ", ".join(f"{key} {n:,}" for key, n in tokens.items()))
    print(f"Checkout {line(repo)} on {g.branch(repo) or 'detached HEAD'}, "
          f"{'dirty' if g.dirty_paths(repo) else 'clean'}")
    if summary["errors"]:
        print("Errors " + line(" / ".join(summary["errors"])))


def get_job(space, job):
    events = jobs_by_id(space.rows()).get(job)
    if not events:
        raise RelayError(f"Unknown job {job}.")
    return events


def verdict(space, args):
    # Review is a ledger operation and can be recorded after the checkout moves.
    reconcile(space, "verdict")
    if "end" not in get_job(space, args.job):
        raise RelayError(f"Job {args.job} has no end record.")
    space.record("verdict", args.job, verdict=args.verdict, note=args.note,
                 claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    print(f"{args.job}  {args.verdict}")
    return 0


def status(space, args):
    # Show the last lifecycle event so landed and dropped jobs remain visible.
    asked = reconcile(space, "status")
    jobs = jobs_by_id(space.rows())
    ids = sorted(jobs, key=lambda job: instant(jobs[job]["start"]["ts"]), reverse=True)
    if not args.all:
        ids = ids[:space.config["recent_jobs"]]
    print("JOB\tREPO\tCLASS\tAGENT\tSTATUS\tVERDICT\tAGE")
    for job in ids:
        events = jobs[job]
        start = events["start"]
        result = "landed" if "land" in events else "dropped" if "drop" in events else events.get("end", {}).get("status", "running")
        if start.get("where") == machines.CLAUDE_CLOUD and "end" not in events:
            # Reconcile already asked origin about a job whose lease has ended.
            try:
                ready = asked[job] if job in asked else report_ready(start)
            except RelayError:
                ready = False
            result = "report ready" if ready else result
        minutes = max(0, int((now() - instant(start["ts"])).total_seconds() / 60))
        age = f"{minutes // 1440}d" if minutes >= 1440 else f"{minutes // 60}h" if minutes >= 60 else f"{minutes}m"
        print("\t".join(map(line, (job, start["repo"], start["class"], job_agent(start), result,
                                  events.get("verdict", {}).get("verdict", "—"), age))))
    return 0


def switch(repo, target):
    g.git(repo, "switch", "--no-overwrite-ignore", target)


def finish(space, args):
    reconcile(space, args.command)
    start = get_job(space, args.job)["start"]
    repo = recorded_checkout(start)
    with space.repo_lock(g.common_dir(repo)):
        return finish_locked(space, args, start, repo)


def finish_locked(space, args, start, repo):
    events = get_job(space, args.job)
    if "end" not in events:
        raise RelayError(f"Job {args.job} has no end record.")
    if "land" in events or "drop" in events:
        raise RelayError(f"Job {args.job} has already been landed or dropped.")
    land = args.command == "land"
    cloud = pushed_to_cloud(events)
    branch, original = start["branch"], start["original_branch"]
    branch_ref, original_ref = f"refs/heads/{branch}", f"refs/heads/{original}"
    worktree = Path(start["workdir"]) if start["mode"] == "worktree" else None
    # Git keeps records for directories removed by hand until their prune date.
    if worktree and not worktree.exists() and worktree in g.other_checkouts(repo):
        g.git(repo, "worktree", "prune", "--expire", "now")
    if g.git(repo, "show-ref", "--verify", "--quiet", branch_ref, check=False).returncode == 1:
        if land:
            raise RelayError(f"Job branch {branch} no longer exists. Use relay drop to record it.")
        if worktree and worktree.exists():
            raise RelayError(f"The recorded worktree still exists: {worktree}.")
        # A manually removed local branch can still have its cloud counterpart.
        if cloud:
            delete_cloud_branches(repo, start)
        space.record("drop", args.job, branch=branch, kept_branch=False, already_removed=True,
                     claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"))
        print(f"{args.job}  dropped (branch already removed)")
        return 0
    job_tip = g.value(repo, "rev-parse", "--verify", branch_ref)
    job_checkouts = g.other_checkouts(repo, branch_ref)
    if any(path not in (repo, worktree) for path in job_checkouts):
        raise RelayError(f"Job branch {branch} is checked out in another worktree.")
    if worktree and worktree in job_checkouts:
        # A linked worktree must be distinct from the user's checkout and
        # cannot reach it through a symlink.
        if worktree == repo or worktree.resolve() != worktree:
            raise RelayError(f"Expected a separate job worktree at {worktree}.")
        g.git_idle(worktree)
        g.worktree_disposables(worktree, space.config)
    elif worktree and worktree.exists():
        raise RelayError(f"The recorded worktree is no longer on {branch}: {worktree}.")

    old_branch = g.branch(repo)
    old_head = g.value(repo, "rev-parse", "HEAD")
    # A worktree drop can leave the source checkout exactly as the user left it.
    use_checkout = land or old_branch == branch
    if use_checkout:
        g.git_idle(repo)
        target = g.value(repo, "rev-parse", "--verify", original_ref)
        if any(path != repo for path in g.other_checkouts(repo, original_ref)):
            raise RelayError(f"Original branch {original} is checked out in another worktree.")
        changes = g.changed_paths(repo, start["base"], job_tip)
        changes |= g.changed_paths(repo, old_head, target)
        overlap = g.overlaps(g.dirty_paths(repo, ignored=True), changes)
        if overlap:
            raise RelayError("Uncommitted changes overlap job or branch-switch paths: " + ", ".join(overlap[:5]))
        new_tip = g.merge_tip(repo, target, job_tip, branch) if land else target
        overlap = g.overlaps(g.dirty_paths(repo, ignored=True), g.changed_paths(repo, target, new_tip))
        if overlap:
            raise RelayError("Uncommitted changes overlap merge paths: " + ", ".join(overlap[:5]))
        # Only a fast-forward updates the checkout. Restore its prior branch if
        # Git blocks the prepared update, for example after a concurrent edit.
        if old_branch != original:
            switch(repo, original)
        try:
            if land:
                if g.branch(repo) != original or g.value(repo, "rev-parse", "HEAD") != target:
                    raise RelayError("The target branch moved after the merge preview.")
                g.git(repo, "-c", "merge.autostash=false", "merge", "--ff-only", "--no-overwrite-ignore", new_tip)
        except RelayError:
            if old_branch != original:
                if old_branch:
                    switch(repo, old_branch)
                else:
                    g.git(repo, "switch", "--no-overwrite-ignore", "--detach", old_head)
            raise

    # Git removes clean linked worktrees without force. Each step can be
    # retried if a later cleanup command fails.
    if worktree and worktree in job_checkouts:
        g.clean_disposables(worktree, space.config)
        g.git(repo, "worktree", "remove", str(worktree))
    keep = not land and args.keep_branch
    # Finish remote cleanup before deleting the local ref so a failed push
    # can be retried on either land or drop. --keep-branch preserves the local copy.
    if cloud:
        delete_cloud_branches(repo, start)
    if not keep:
        if g.value(repo, "rev-parse", "--verify", branch_ref) != job_tip:
            raise RelayError(f"Job branch {branch} moved during cleanup. Inspect it before retrying.")
        # Git branch checks that the ref is out of use in all worktrees.
        g.git(repo, "branch", "-D", "--", branch)
    space.record(args.command, args.job, branch=branch, kept_branch=keep,
                 claude_session=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    print(f"{args.job}  {'landed on ' + original if land else 'dropped'}"
          + (f"  (kept {branch})" if keep else ""))
    return 0
