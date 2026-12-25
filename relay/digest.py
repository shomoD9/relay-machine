"""Build a Markdown report of jobs, handoffs and token use.

Relay.cli calls this command. It reads the ledger, Git and session logs.
"""

import html
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path
from statistics import median

from . import claude, codex, jobs as job_commands, machines
from .common import (CLAUDE, RelayError, atomic_text, claude_worktrees, in_job, instant, job_agent, jobs_by_id,
                     now, write_json)
from .gate import keep_reason
from .history import history


OPPORTUNITY_LINES = 40
# The longest reason shown in the table of jobs that stayed on this computer.
REASON_CHARS = 80
OUTCOMES = ("handed off, unprompted", "handed off, after a mention", "kept, with a reason", "no decision")


@dataclass(frozen=True)
class Window:
    start: object
    end: object

    def has(self, point):
        return point is not None and self.start <= point < self.end


@dataclass
class Job:
    id: str
    events: dict
    start: object
    end: object
    reviewed: object
    brief: object = None
    review: object = None
    brief_weighted: object = None
    review_weighted: object = None

    @property
    def session(self):
        return self.events["start"].get("claude_session")

    @property
    def review_session(self):
        return self.events.get("verdict", {}).get("claude_session") or self.session

    @property
    def verdict(self):
        return self.events.get("verdict", {}).get("verdict")

    @property
    def status(self):
        return self.events.get("end", {}).get("status", "running")

    @property
    def where(self):
        # Jobs recorded before placement always ran locally.
        return self.events["start"].get("where", machines.MAC)

    @property
    def interrupted(self):
        return self.status == "interrupted"

    @property
    def reworked(self):
        # An interruption measures supervision, even when Claude redid the work.
        return not self.interrupted and self.verdict in ("fixed", "redone")

    @property
    def codex_tokens(self):
        # Cloud jobs do not contribute to token metrics or per-job counts, and
        # neither do jobs that a Claude agent did.
        if self.where == machines.CLOUD or job_agent(self.events["start"]) == CLAUDE:
            return None
        return self.events.get("end", {}).get("codex_tokens")

    @property
    def codex_total(self):
        # Cached input and reasoning output are subsets of the main counts.
        tokens = self.codex_tokens
        return tokens.get("input", 0) + tokens.get("output", 0) if tokens is not None else None


@dataclass
class SessionIndex:
    # Prefix sums make token attribution independent of transcript length.
    times: list
    totals: list
    users: list

    @classmethod
    def from_session(cls, session):
        times, totals = [], [(0, 0)]
        for ts, _, counts, weighted in sorted(session.usage, key=lambda entry: entry[0]):
            times.append(ts)
            raw, total_weighted = totals[-1]
            totals.append((raw + sum(counts), total_weighted + weighted))
        return cls(times, totals, sorted(ts for ts, *_ in session.messages))

    def tokens(self, after, until, inclusive=False):
        search = bisect_left if inclusive else bisect_right
        low = search(self.times, after) if after is not None else 0
        high = bisect_right(self.times, until)
        return tuple(end - start for start, end in zip(self.totals[low], self.totals[high]))


def event_time(row):
    return instant(row["ts"]) if row else None


def load_jobs(rows):
    return [
        Job(job, events, event_time(events["start"]), event_time(events.get("end")),
            event_time(events.get("verdict")))
        for job, events in jobs_by_id(rows).items()
    ]


def attribute(jobs, rows, sessions):
    # End events belong to the start session. Verdicts can come from a
    # different session, which is also where their review spend is measured.
    origin = {job.id: job.session for job in jobs}
    relay_times = defaultdict(list)
    for row in rows:
        # Keep decisions have no job and cannot narrow token attribution.
        if row["event"] == "keep":
            continue
        session = row.get("claude_session") or origin.get(row["job"])
        if session:
            relay_times[session].append(event_time(row))
    for times in relay_times.values():
        times.sort()
    for job in jobs:
        index = sessions.get(job.session)
        if index:
            times = relay_times[job.session]
            earlier = bisect_left(times, job.start)
            last_event = times[earlier - 1] if earlier else None
            earlier = bisect_left(index.users, job.start)
            last_user = index.users[earlier - 1] if earlier else None
            after = max((ts for ts in (last_event, last_user) if ts is not None), default=None)
            # A reply can share a timestamp with its user message. A previous
            # relay event is exclusive so the earlier window keeps its endpoint.
            inclusive = last_user is not None and (last_event is None or last_user > last_event)
            job.brief, job.brief_weighted = index.tokens(after, job.start, inclusive)
        index = sessions.get(job.review_session)
        if index and job.end and job.reviewed and job.end <= job.reviewed:
            job.review, job.review_weighted = index.tokens(job.end, job.reviewed, inclusive=True)


@dataclass(frozen=True)
class Decision:
    title: str
    lines: int
    jobs: int
    keeps: tuple
    outcome: str
    mention: str = ""


def decisions(window, jobs, sessions, ledger):
    first_jobs = {}
    started = Counter()
    keeps = defaultdict(list)
    for job in jobs:
        if job.session:
            # Use the session's first job even when a later job is the one in the window.
            first_jobs[job.session] = min(job.start, first_jobs.get(job.session, job.start))
            if window.has(job.start):
                started[job.session] += 1
    for entry in ledger:
        if entry["event"] == "keep" and entry.get("claude_session") and window.has(event_time(entry)):
            keeps[entry["claude_session"]].append(keep_reason(entry["reason"]))

    by_id = {session.session_id: session for session in sessions}
    # A ledger start stays visible even if its transcript is no longer on disk.
    for session_id in started.keys() - by_id.keys():
        by_id[session_id] = claude.Session(session_id, "", session_id)
    for session_id, session in by_id.items():
        if session.steward:
            continue
        lines = sum(claude.write_counts(session, window.start, window.end, "other code").values())
        jobs_started = started[session_id]
        if lines < OPPORTUNITY_LINES and not jobs_started:
            continue
        reasons = tuple(keeps[session_id])
        mention = ""
        if jobs_started:
            if session.first_mention and session.first_mention[0] < first_jobs[session_id]:
                outcome, mention = OUTCOMES[1], session.first_mention[1]
            else:
                outcome = OUTCOMES[0]
                # Show the brief's words, because it may say the user asked.
                if session.brief_mention:
                    mention = "(brief from another session) " + session.brief_mention
        else:
            outcome = OUTCOMES[2] if reasons else OUTCOMES[3]
        yield Decision(session.title, lines, jobs_started, reasons, outcome, mention)


def cell(value):
    # Use one Markdown line per cell and escape pipes and embedded HTML.
    return html.escape(" ".join(str(value).split()), quote=False).replace("|", "\\|")


def safe(value, limit=300):
    return cell(claude.excerpt(str(value), limit))


def row(*values):
    return "| " + " | ".join(values) + " |\n"


def table(*headers):
    return row(*headers) + row(*["---"] * len(headers))


def number(value):
    if value is None:
        return "—"
    return f"{value:,.1f}" if value != int(value) else f"{int(value):,}"


def spend_text(values):
    # The same labels apply to the total, each model and the steward subset.
    return " / ".join(number(n) for n in values[:4]) + f" · {number(values[4])} weighted"


def summarize(values):
    known = [value for value in values if value is not None]
    return f"{number(median(known) if known else None)} / {number(sum(known))}"


def add_spend(bucket, counts, weight):
    for i, count in enumerate((*counts, weight)):
        bucket[i] += count


def metrics(window, jobs, sessions, commits, window_decisions=None):
    data = {}
    raw, steward = [0] * 5, [0] * 5
    models = defaultdict(lambda: [0] * 5)
    writes, code_routes = Counter(), Counter()
    for session in sessions:
        for ts, model, counts, weight in session.usage:
            if window.has(ts):
                add_spend(raw, counts, weight)
                add_spend(models[model], counts, weight)
                if session.steward:
                    add_spend(steward, counts, weight)
        for ts, _, count, kind, route in session.writes:
            if window.has(ts):
                writes[kind] += count
                # The route breakdown explains the other-code total in this window.
                if kind == "other code":
                    code_routes[route] += count
    data["Claude spend (input / cache writes / cache reads / output)"] = spend_text(raw)
    data.update((f"Claude spend · {model}", spend_text(models[model])) for model in sorted(models))
    data["Claude spend · steward"] = spend_text(steward)
    started = [job for job in jobs if window.has(job.start)]
    reviewed = [job for job in jobs if window.has(job.reviewed)]
    for label, kind, selected in (("brief", "brief", started), ("review", "review", reviewed),
                                  ("rework", "review", [job for job in reviewed if job.reworked])):
        data[f"Claude {label} tokens/job (median / total)"] = summarize(getattr(job, kind) for job in selected)
        data[f"Claude {label} weighted tokens/job (median / total)"] = summarize(
            getattr(job, f"{kind}_weighted") for job in selected)
    data["Codex tokens/job (median / total)"] = summarize(job.codex_total for job in started)
    for field in ("input", "cached", "output", "reasoning"):
        data[f"Codex {field} tokens/job (median / total)"] = summarize(
            (job.codex_tokens or {}).get(field) for job in started)
    total = delegated = 0
    for ts, lines, relay in commits:
        if window.has(ts):
            total += lines
            if relay:
                delegated += lines
    share = f"{delegated / total:.1%}" if total else "—"
    data["Codex share of committed lines"] = f"{share} ({number(delegated)} / {number(total)})"
    for kind in (claude.VISUAL, "docs", "other code"):
        data[f"Claude-written lines · {kind}"] = number(writes[kind])
    for route in claude.WRITE_ROUTES:
        data[f"Other code · {route}"] = number(code_routes[route])
    # Count placement and outcomes by start time and judge quality by eligible verdict time.
    placements = Counter(job.where for job in started)
    for machine in (machines.MAC, *machines.CLOUDS.values()):
        data[f"Jobs on {machine}"] = number(placements[machine])
    statuses = ("done", "failed", "stalled", "interrupted", "running")
    outcomes = Counter(job.status for job in started)
    data["Job outcomes (" + " / ".join(statuses) + ")"] = " / ".join(number(outcomes[status]) for status in statuses)
    counts = Counter(job.verdict for job in reviewed if not job.interrupted)
    for verdict in ("accepted", "fixed", "redone"):
        data[f"Jobs {verdict}"] = number(counts[verdict])
    judged = sum(counts.values())
    data["First-pass accept rate"] = f"{counts['accepted'] / judged:.1%}" if judged else "—"
    if window_decisions is None:
        window_decisions = list(decisions(window, jobs, sessions, ()))
    outcomes = Counter(decision.outcome for decision in window_decisions)
    opportunities = len(window_decisions)
    data["Opportunities"] = number(opportunities)
    data.update((outcome.capitalize(), number(outcomes[outcome])) for outcome in OUTCOMES)
    data["Unprompted handoff rate"] = f"{outcomes[OUTCOMES[0]] / opportunities:.1%}" if opportunities else "—"
    return data


def metric_table(windows, jobs, sessions, commits, rates, decision_windows):
    values = [metrics(window, jobs, sessions, commits, entries) for window, entries in zip(windows, decision_windows)]
    keys = list(dict.fromkeys(key for column in values for key in column))
    # Keep model rows together even when a model only appears in an older window.
    anchor = keys.index("Claude spend · steward")
    models = sorted(key for key in keys if key.startswith("Claude spend · ") and key != "Claude spend · steward")
    keys = [key for key in keys[:anchor] if key not in models] + models + [
        key for key in keys[anchor:] if key not in models
    ]
    rate_at = keys.index("Codex share of committed lines")
    rates_names = [f"Codex {name} rate limit (latest)" for name in ("primary", "secondary")]
    keys[rate_at:rate_at] = rates_names
    values[0].update(zip(rates_names, (codex.format_rate(rates.get(name)) for name in ("primary", "secondary"))))
    header = table(
        "Metric", f"Since {windows[0].start:%Y-%m-%d %H:%M:%S UTC}", "Last 7 days", "Previous 7 days",
    )
    return header, [row(safe(key), *(cell(column.get(key, "—")) for column in values)) for key in keys]


def stay_reason(start):
    # Say in one line why a job ran on this computer. Jobs with the same text share a table row.
    def clean(text):
        # Join lines first, so that a line break can't split one reason into two groups.
        return claude.excerpt(" ".join(text.split()), REASON_CHARS).rstrip()

    # `needs_mac` reads "KIND: DETAIL". The kind alone keeps similar jobs together.
    kind = clean((start.get("needs_mac") or "").partition(":")[0])
    if kind:
        return kind
    # relay.machines writes this computer's reason first, as "mac: TEXT".
    first = " ".join(next(iter(start.get("where_reasons") or ()), "").split())
    if first.startswith(f"{machines.MAC}:"):
        first = first[len(machines.MAC) + 1:].strip()
    # Rows from before the kinds hold the caller's free text in parentheses.
    required = re.fullmatch(r"required by the job \((.*)\)", first)
    return clean(required[1] if required else first) or "not recorded"


def stay_rows(jobs, window):
    # Group the window's jobs on this computer by reason, the most common first. The newest job is the example.
    groups = defaultdict(list)
    for job in jobs:
        if window.has(job.start) and job.where == machines.MAC:
            groups[stay_reason(job.events["start"])].append(job)
    for reason, stayed in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        example = max(stayed, key=lambda job: (job.start, job.id))
        yield row(cell(reason), number(len(stayed)), safe(example.id))


def job_rows(jobs, window):
    for job in sorted(jobs, key=lambda value: value.start, reverse=True):
        if not window.has(job.start):
            continue
        start, end = job.events["start"], job.events.get("end", {})
        rework = f"{number(job.review)} / {number(job.review_weighted)}" if job.reworked else "—"
        yield row(safe(job.id), safe(Path(start["repo"]).name), safe(start["class"]), safe(job.status),
                  safe(job.verdict or "—"), number(end.get("duration_s")), number(job.codex_total),
                  f"{number(job.brief)} / {number(job.review)}",
                  f"{number(job.brief_weighted)} / {number(job.review_weighted)}", rework, safe(job.where))


def decision_rows(entries):
    # Each opportunity gets one row, including sessions that both started a job and kept work.
    for entry in sorted(entries, key=lambda item: (-item.lines, item.title)):
        yield row(safe(entry.title), number(entry.lines), number(entry.jobs), safe(", ".join(entry.keeps) or "—"),
                  entry.outcome, cell(entry.mention) or "—")


def miss_rows(sessions, window, threshold):
    misses = []
    for session in sessions:
        counts = claude.write_counts(session, window.start, window.end, "other code")
        total = sum(counts.values())
        if total > threshold:
            top = ", ".join(f"{safe(path, 160)} ({number(count)})" for path, count in counts.most_common(5))
            misses.append((total, row(safe(session.title), safe(session.project), number(total), top)))
    return (line for _, line in sorted(misses, reverse=True))


def message_rows(sessions, window, max_messages):
    # Apply the same order and row limit to typed messages and card answers.
    messages = [(ts, session, assistant, user, answer) for session in sessions if not session.steward
                for answer, entries in ((False, session.messages), (True, session.answers))
                for ts, assistant, user in entries if window.has(ts)]
    messages.sort(key=lambda item: item[0], reverse=True)
    for ts, session, assistant, user, answer in messages[:max_messages]:
        yield row(ts.strftime("%Y-%m-%d %H:%M:%S UTC"), safe(session.project), safe(session.title),
                  cell(assistant) or "—", ("(answer) " if answer else "") + cell(user))


def render(sections, limit):
    # Reserve the section headers first, then keep complete rows within the
    # byte budget. In the message table the newest rows always come first.
    notice = "\nAdditional entries omitted to fit the digest size limit.\n"
    fixed = sum(len(header.encode("utf-8")) for header, _ in sections)
    remaining = max(0, min(limit, 59999) - fixed - len(notice.encode("utf-8")))
    output = []
    truncated = False
    for header, rows in sections:
        output.append(header)
        for line in rows:
            length = len(line.encode("utf-8"))
            if length > remaining:
                truncated = True
                break
            output.append(line)
            remaining -= length
    if truncated:
        output.append(notice)
    return "".join(output)


def since_date(space, date, timestamp):
    if date == "last":
        try:
            state = json.loads(space.path("steward_state").read_bytes())
        except FileNotFoundError:
            return timestamp - timedelta(days=space.config["digest_days"])
        date = state["last_run"]
    try:
        return instant(date)
    except ValueError:
        raise RelayError("Use an ISO timestamp or last for --since.") from None


def digest(space, args):
    # Recover interruptions before taking the ledger snapshot for this report.
    job_commands.reconcile(space, "digest")
    now_utc = now().astimezone(timezone.utc)
    since = since_date(space, args.since, now_utc)
    span = timedelta(days=space.config["digest_days"])
    windows = [Window(since, now_utc), Window(now_utc - span, now_utc), Window(now_utc - 2 * span, now_utc - span)]
    earliest = min(window.start for window in windows)
    rows = space.rows()
    jobs = load_jobs(rows)
    linked = {session for job in jobs if job.start >= earliest or job.reviewed and job.reviewed >= earliest
              for session in (job.session, job.review_session) if session}
    sessions = list(claude.scan_sessions(space.path("claude_projects"), space.config, earliest, linked))
    # What an agent wrote for a relay job is the job's code, not the thread's.
    worktrees = claude_worktrees(jobs_by_id(rows))
    for session in sessions:
        session.writes = [write for write in session.writes if not in_job(write[1], write[0], worktrees)]
    indexes = {session.session_id: SessionIndex.from_session(session)
               for session in sessions if session.session_id in linked}
    attribute(jobs, rows, indexes)
    by_claude = {job.id for job in jobs if job_agent(job.events["start"]) == CLAUDE}
    commits = list(history(space.path("index_settings"), earliest, space.config["line_ignore_globs"], by_claude))
    rates = codex.rate_limits(space.path("codex_sessions"))
    decision_windows = [list(decisions(window, jobs, sessions, rows)) for window in windows]
    header, values = metric_table(windows, jobs, sessions, commits, rates, decision_windows)
    stays = list(stay_rows(jobs, windows[0]))
    sections = [
        ("# Relay digest\n\n## Metrics\n\nInline Python edit line counts are estimates. "
         "Cloud jobs have no Codex token counts.\n\n" + header, values),
        # `render` always prints the header, so "None." belongs there.
        ("\n## Why jobs stayed on this computer\n\n" + (table("Reason", "Jobs", "Example job") if stays else "None.\n"),
         stays),
        ("\n## Jobs since the cutoff\n\n" + table(
            "Job", "Repo", "Class", "Status", "Verdict", "Seconds", "Codex tokens", "Claude brief / review (raw)",
            "Claude brief / review (weighted)", "Claude rework (raw / weighted)", "Machine"),
         job_rows(jobs, windows[0])),
        ("\n## Decisions\n\n" + table("Session", "Other code lines", "Jobs started", "Keeps", "Outcome", "First mention"),
         decision_rows(decision_windows[0])),
        ("\n## Delegation misses\n\n" + table("Session", "Project", "Other code lines", "Top files"),
         miss_rows(sessions, windows[0], space.config["leak_threshold_lines"])),
        ("\n## User messages\n\n" + table("Time", "Project", "Session", "Preceding assistant", "Message"),
         message_rows(sessions, windows[0], space.config["max_messages"])),
    ]
    content = render(sections, space.config["max_digest_bytes"])
    if args.out:
        # The steward's conventional digests/ path follows the data home.
        output = Path(args.out).expanduser()
        if output.parts[:1] == ("digests",):
            output = space.home / output
        atomic_text(output, content)
    else:
        print(content, end="", flush=True)
    if args.mark:
        write_json(space.path("steward_state"), {"last_run": now_utc.isoformat()})
    return 0
