"""Choose which plan (subscription) runs a background job.

relay.jobs calls `route` before each job, holds `route_lock` until the job is
recorded, and calls `exhausted` when a plan refuses work. relay.cli exposes
`limits` and `route_command`. bench/replay.py feeds `choose` with past jobs.

The rule: among the plans with room for the job, take the one that would lose
the largest share of its week per hour left before the week resets. On
2026-12-25 the replay compared this with counting jobs instead of percent, which
sent nearly everything to the larger plan.

A new user's first job must start too. A limit that Codex has not reported yet
counts as unused, and Claude without a reading takes what no other plan can.
"""

import fcntl
import json
import math
from contextlib import contextmanager
from datetime import datetime, timezone

from . import codex
from .claude import weighted
from .common import CLAUDE_CLOUD, RelayError, instant, jobs_by_id, now, read_jsonl, write_json


HOUR = 3600
MINUTES = {"5h": 300, "week": 10080}
# Why Claude takes only leftovers while relay can't see its limits.
CLAUDE_UNREAD = "no reading, so it only takes jobs that no other plan has room for"


# How much a reading must grow before it can show the size of the plan.
GROWTH = 5
# How many measurements to choose from, and how much smaller than the default a plan
# can be. Claude's plans differ by up to 20 times.
SAMPLES, SMALLEST = 5, 25
# A reset that moves by more seconds than this opened a new window.
SAME_WINDOW = 600


@contextmanager
def route_lock(space, wait=True):
    # One lock for every repo: two sessions must not both take the last slot. It
    # also guards Claude's state file. With wait=False a taken lock raises BlockingIOError.
    path = space.home / "state/locks/route"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


# --- The decision. Pure functions, so tests and the replay can call them. ---

def forecast(plan, t):
    # Percent of each window that nobody will use before it resets: what is left
    # after current use, the user's own expected use, running jobs and a margin.
    spare, hours = {}, {}
    for name, window in plan["windows"].items():
        hours[name] = max(0.0, (window["resets_at"] - t) / HOUR)
        spare[name] = (100 - plan["margin"][name] - window["used"]
                       - plan["own"][name] * hours[name] - plan["running"] * plan["cost"][name])
    return spare, hours


def choose(plans, t, primary="claude", close=1.25):
    """Return the action, the agent, one reason per plan, and when to retry."""
    room, reasons, retry, last_resort = {}, [], [], None
    for name, plan in plans.items():
        if plan.get("last_resort"):
            last_resort = name
            reasons.append(f"{name}: {plan['missing']}")
            continue
        if not plan.get("windows"):
            reasons.append(f"{name}: skipped, {plan.get('missing', 'its limits are unknown')}")
            continue
        spare, hours = forecast(plan, t)
        short = [w for w in spare if spare[w] < plan["cost"][w]]
        # An assumed window has no real number to show.
        assumed = plan.get("assumed", ())
        use = ", ".join(f"{w} {plan['windows'][w]['used']:.0f}% used" for w in spare if w not in assumed)
        if short:
            # Every short window has to reset before this plan can take the job.
            retry.append(max(plan["windows"][w]["resets_at"] for w in short))
            why = " and ".join(f"{w} has {max(0, spare[w]):.0f}% to spare" for w in short)
            reasons.append(f"{name}: no room, {why}" + (f" ({use})" if use else ""))
            continue
        room[name] = spare["week"] / max(hours["week"], 1)
        reasons.append(f"{name}: has room, its limits are unknown until a job reports them" if assumed else
                       f"{name}: has room, {spare['week']:.0f}% of its week would expire "
                       f"in {hours['week']:.0f}h ({use})")
    if room:
        # Near ties go to the plan whose jobs of this class pass review more often.
        best = max(room.values())
        near = [name for name in room if room[name] * close >= best]
        agent = max(near, key=lambda name: (plans[name].get("accept") or 0, room[name]))
        return dict(action="run", agent=agent, reasons=reasons, wait_until=None)
    if last_resort:
        # The job costs about what the same work in the user's thread would.
        return dict(action="run", agent=last_resort, reasons=reasons, wait_until=None)
    until = datetime.fromtimestamp(min(retry), timezone.utc).astimezone().isoformat() if retry else None
    # The room kept for the user is theirs to spend, so their own thread may go on
    # with the job as long as the plan itself is not used up.
    main = plans.get(primary) or {}
    windows = main.get("windows") or {}
    thread = windows and all(100 - w["used"] - main["running"] * main["cost"][n] >= main["cost"][n]
                             for n, w in windows.items())
    return dict(action="thread" if thread else "wait", agent=None, reasons=reasons, wait_until=until)


# --- What each plan has left. ---

def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def is_moment(value):
    # Unix seconds. The bound keeps a damaged time, or one in milliseconds, away from datetime.
    return number(value) and 0 < value < 1e11


def is_window(value):
    return isinstance(value, dict) and number(value.get("used")) and is_moment(value.get("resets_at"))


def is_time(value):
    try:
        return bool(instant(value))
    except (AttributeError, OverflowError, TypeError, ValueError):
        return False


def state_path(home, name):
    return home / "state/plans" / f"{name}.json"


def stored(home, name):
    """Read a plan's state and leave out whatever is damaged, so that no job stops on it.

    `reading` is Claude's last reading, `anchors` the reading that each window's
    growth counts from, `unit` the measured tokens per percent, `samples` the last
    measurements that `unit` comes from, and `exhausted`
    the window that refused work and when that ends.
    """
    try:
        state = json.loads(state_path(home, name).read_text(encoding="utf-8"))
    except (OSError, RecursionError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    good = {}
    reading, stop = state.get("reading"), state.get("exhausted")
    if isinstance(reading, dict) and is_time(reading.get("read_at")) and isinstance(reading.get("windows"), dict):
        windows = {window: reading["windows"].get(window) for window in MINUTES}
        if all(map(is_window, windows.values())):
            good["reading"] = dict(read_at=reading["read_at"], windows=windows)
    if isinstance(stop, dict) and stop.get("window") in tuple(MINUTES) and is_moment(stop.get("until")):
        good["exhausted"] = stop
    for key, valid in (("unit", lambda value: number(value) and value > 0),
                       ("samples", lambda value: isinstance(value, list) and value
                        and all(number(size) and size > 0 for size in value)),
                       ("anchors", lambda value: is_window(value) and is_time(value.get("at")))):
        values = state.get(key)
        if isinstance(values, dict):
            good[key] = {window: values[window] for window in MINUTES if valid(values.get(window))}
    return good


def load(space, name):
    return stored(space.home, name)


def cloud_tokens(space, since):
    # What Claude cloud sessions used. Their logs stay on their machines, so each
    # job counts as a whole, at the time that relay recorded its end.
    for events in jobs_by_id(space.rows()).values():
        end = events.get("end")
        used = (end.get("claude_tokens") or {}).get("weighted") if end else None
        if used and events["start"].get("where") == CLAUDE_CLOUD:
            at = instant(end["ts"]).timestamp()
            if at >= since:
                yield at, used


def claude_tokens(space, since):
    # Weighted tokens of every Claude message on this Mac since a time. The same
    # message is logged on several lines, so keep its largest count.
    seen = {}
    for path in space.path("claude_projects").rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
        except FileNotFoundError:
            continue
        for row in read_jsonl(path, lambda line: b'"usage"' in line and b'"assistant"' in line):
            message = row.get("message")
            use = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(use, dict) or not isinstance(row.get("timestamp"), str):
                continue
            at = instant(row["timestamp"]).timestamp()
            if at < since:
                continue
            counts = [use.get(key) or 0 for key in ("input_tokens", "cache_creation_input_tokens",
                                                    "cache_read_input_tokens", "output_tokens")]
            key = message.get("id") or row.get("uuid")
            seen[key] = max(seen.get(key, (0, at)), (weighted(message.get("model") or "", counts, space.config), at))
    return sorted([*((at, tokens) for tokens, at in seen.values()), *cloud_tokens(space, since)])


def measured(space, name, settings):
    # The plan's settings with its measured size. The defaults come from a Max plan,
    # and the same job takes a larger share of a smaller one.
    size = settings["tokens_per_percent"]
    unit = {**size, **load(space, name).get("unit", {})}
    cost = {window: percent * size[window] / unit[window] for window, percent in settings["job_cost"].items()}
    return dict(settings, tokens_per_percent=unit, job_cost=cost)


def claude_windows(space, settings, t):
    # Claude's limits are visible only inside a session. One recorded reading is
    # enough: count the tokens used since then, and roll windows that have reset.
    reading = load(space, "claude").get("reading")
    if not reading:
        return None
    unit = measured(space, "claude", settings)["tokens_per_percent"]
    read_at = instant(reading["read_at"]).timestamp()
    starts, windows = {}, {}
    for name, window in reading["windows"].items():
        length, reset = MINUTES[name] * 60, window["resets_at"]
        if reset > t:
            starts[name], windows[name] = read_at, dict(used=window["used"], resets_at=reset)
        elif name == "week":
            # The weekly reset keeps its day and hour.
            passed = int((t - reset) // length)
            starts[name] = reset + passed * length
            windows[name] = dict(used=0, resets_at=starts[name] + length)
        else:
            # A 5-hour window opens with the first message after the last one closed.
            # Counting the past five hours can only overstate it.
            starts[name], windows[name] = t - length, dict(used=0, resets_at=t + length)
    tokens = claude_tokens(space, min(starts.values()))
    for name, window in windows.items():
        used = sum(n for at, n in tokens if at >= starts[name]) / unit[name]
        window["used"] = min(100, window["used"] + used)
    return windows


def codex_windows(space, t):
    # Codex writes its limits to its own session log after every turn. A new
    # install has none yet, and some accounts report one window or none at all.
    found = {}
    for window in codex.rate_limits(space.path("codex_sessions")).values():
        name = next((n for n, m in MINUTES.items() if m == window.get("window_minutes")), None)
        if name and window.get("resets_at"):
            live = window["resets_at"] > t
            found[name] = dict(used=window["used_percent"] if live else 0,
                               resets_at=window["resets_at"] if live else t + MINUTES[name] * 60)
    return found


# --- What a job costs on each plan. ---

def job_percent(end, agent, settings):
    # Percent of each window that one finished job used.
    unit = settings["tokens_per_percent"]
    if agent == "claude":
        total = (end.get("claude_tokens") or {}).get("weighted")
    else:
        use = end.get("codex_tokens") or {}
        fresh, cached, output = settings["token_weights"]
        total = (fresh * (use.get("input", 0) - use.get("cached", 0)) + cached * use.get("cached", 0)
                 + output * use.get("output", 0))
    return {name: total / unit[name] for name in unit} if total else None


def history(jobs, agent, settings, job_class):
    # Plan for a larger job than usual (the upper quartile of the last 30), so a
    # job that fits rarely runs out. Fall back to all classes, then to config.
    costs, judged = {"class": [], "any": []}, []
    for events in jobs.values():
        start, end = events["start"], events.get("end")
        if start.get("agent", "codex") != agent or not end:
            continue
        same = start.get("class") == job_class
        verdict = events.get("verdict", {}).get("verdict")
        if same and verdict:
            judged.append(verdict == "accepted")
        cost = job_percent(end, agent, settings) if end.get("status") == "done" else None
        if cost:
            costs["any"].append(cost)
            if same:
                costs["class"].append(cost)
    sample = next((group[-30:] for group in (costs["class"], costs["any"]) if len(group) >= 5), None)
    cost = dict(settings["job_cost"])
    if sample:
        for name in cost:
            ranked = sorted(item[name] for item in sample)
            cost[name] = max(0.1, ranked[int(0.75 * (len(ranked) - 1))])
    # Too few verdicts say nothing about quality.
    return cost, sum(judged[-30:]) / len(judged[-30:]) if len(judged) >= 5 else None


def unavailable(windows):
    # Why Codex can't take a job, or None. The sign-in check starts a process, so
    # make it only when the limits don't already show that Codex works here.
    binary = codex.installed()
    if binary is None:
        return "Codex is not installed"
    if len(windows) < len(MINUTES) and not codex.signed_in(binary):
        return "Codex is signed out: run codex login"
    return None


def reopened(window, stop, t):
    # A plan can reset before the time it announced. On 2026-12-26 Codex's week did, a
    # day early, and the old stop sent four jobs to Claude. A reported window that ends
    # later than the stop is a new one. A window that ends exactly one length from now
    # is only assumed (codex_windows), so it proves nothing.
    return bool(window) and window["resets_at"] - stop["until"] > SAME_WINDOW \
        and window["resets_at"] < t + MINUTES[stop["window"]] * 60


def snapshot(space, job_class, t):
    jobs, plans = jobs_by_id(space.rows()), {}
    for name, settings in space.config["plans"].items():
        if not settings.get("enabled", True):
            continue
        cost, accept = history(jobs, name, measured(space, name, settings), job_class)
        known = (claude_windows(space, settings, t) if name == "claude" else codex_windows(space, t)) or {}
        # A plan that refused work counts as full until that window resets.
        stop = load(space, name).get("exhausted")
        if stop and stop["until"] > t and not reopened(known.get(stop["window"]), stop, t):
            known[stop["window"]] = dict(used=100, resets_at=stop["until"])
        last_resort = name == "claude" and not known
        if name == "claude":
            missing = CLAUDE_UNREAD if last_resort else None
        else:
            missing = unavailable(known)
        # Count a window that nobody has reported as unused, with its full length to run.
        windows = {window: known.get(window) or dict(used=0, resets_at=t + minutes * 60)
                   for window, minutes in MINUTES.items()}
        running = sum(events["start"].get("agent", "codex") == name and "end" not in events
                      for events in jobs.values())
        plans[name] = dict(windows=None if missing else windows, missing=missing, last_resort=last_resort,
                           assumed=[window for window in MINUTES if window not in known], cost=cost, accept=accept,
                           running=running, own=settings["own_percent_per_hour"], margin=settings["margin"])
    return plans


# --- Entry points for relay.jobs and relay.cli. ---

def route(space, job_class, exclude=(), agent=None):
    # The caller holds route_lock, because the measurement writes Claude's state.
    measure(space)
    t = now().timestamp()
    plans = {name: plan for name, plan in snapshot(space, job_class, t).items() if name not in exclude}
    decision = choose(plans, t, space.config.get("primary", "claude"))
    if agent:
        # A named agent is Claude's or the user's call. Keep what the rule said beside it.
        said = decision["agent"] or decision["action"]
        decision = dict(action="run", agent=agent, wait_until=None,
                        reasons=[f"{agent}: named by the caller (the rule said {said})", *decision["reasons"]])
    decision["reasons"] += [f"{name}: left out, it just hit its limit" for name in exclude]
    return decision


def exhausted(space, agent):
    # Block the fullest window until it resets. Without both windows, the full one
    # may be the one that nobody reported, so wait five hours.
    t = now().timestamp()
    settings = space.config["plans"][agent]
    windows = (claude_windows(space, settings, t) if agent == "claude" else codex_windows(space, t)) or {}
    if len(windows) < len(MINUTES):
        windows = {}
    name = max(windows, key=lambda key: windows[key]["used"], default="5h")
    until = windows[name]["resets_at"] if name in windows else t + MINUTES["5h"] * 60
    # No caller holds the lock here. A status line may be storing a reading at this moment.
    with route_lock(space):
        write_json(state_path(space.home, agent), {**load(space, agent), "exhausted": {"window": name, "until": until}})


def moved(before, after):
    return abs(before["resets_at"] - after["resets_at"]) > SAME_WINDOW


def store_reading(space, windows, t):
    # The caller holds route_lock. relay.statusline comes here after most messages, so
    # this reads no session log. A window's anchor is the first reading since its last
    # reset or measurement, and stays put while the readings move on.
    state = load(space, "claude")
    read_at = datetime.fromtimestamp(t, timezone.utc).isoformat()
    anchors = state.setdefault("anchors", {})
    for name, window in windows.items():
        if name not in anchors or moved(anchors[name], window):
            anchors[name] = dict(window, at=read_at)
    state["reading"] = dict(read_at=read_at, windows=windows)
    state.pop("exhausted", None)
    write_json(state_path(space.home, "claude"), state)
    # Keep every reading: they show how much of each week expired.
    with (space.home / "state/plans/readings.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps(state["reading"]) + "\n")


def measure(space):
    """Learn how many tokens make one percent of Claude's windows.

    Compare the growth since a window's anchor with the tokens used in that time.
    It scans the session logs, but only when a window has grown enough. The caller
    holds route_lock.
    """
    state = load(space, "claude")
    reading, anchors = state.get("reading"), state.get("anchors", {})
    if not reading:
        return
    grown = {name: anchors[name] for name, window in reading["windows"].items()
             if name in anchors and not moved(anchors[name], window)
             and window["used"] - anchors[name]["used"] >= GROWTH}
    if not grown:
        return
    since = {name: instant(anchor["at"]).timestamp() for name, anchor in grown.items()}
    until = instant(reading["read_at"]).timestamp()
    tokens = claude_tokens(space, min(since.values()))
    for name, anchor in grown.items():
        window = reading["windows"][name]
        unit = round(sum(n for at, n in tokens if since[name] <= at <= until) / (window["used"] - anchor["used"]))
        # Growth without tokens came from claude.ai or another computer. It says
        # nothing about the size, and must not count toward the next measurement.
        # Growth from both places makes the plan look too small, never too large. So
        # the largest of the last few measurements is the best one.
        if unit:
            samples = state.setdefault("samples", {})
            samples[name] = [*samples.get(name, ()), unit][-SAMPLES:]
            smallest = round(space.config["plans"]["claude"]["tokens_per_percent"][name] / SMALLEST)
            state.setdefault("unit", {})[name] = max(smallest, *samples[name])
        anchors[name] = dict(window, at=reading["read_at"])
    write_json(state_path(space.home, "claude"), state)


def record_reading(space, text, t):
    # Accept get_usage's result as it came, so nobody retypes the numbers.
    try:
        rows = json.loads(text)
        rows = rows.get("plan", rows)["windows"]
        labels = {"5h": "5-hour", "week": "Weekly · all"}
        windows = {}
        for name, label in labels.items():
            row = next(row for row in rows if row["label"].startswith(label))
            windows[name] = dict(used=float(row["percentUsed"]), resets_at=instant(row["resetsAt"]).timestamp())
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        raise RelayError("Pass the whole result of get_usage, with its 5-hour and weekly windows.") from None
    store_reading(space, windows, t)
    measure(space)


def limits(space, args):
    t = now().timestamp()
    with route_lock(space):
        if args.json:
            record_reading(space, args.json, t)
        else:
            measure(space)
    for name, plan in snapshot(space, "build", t).items():
        if not plan["windows"]:
            print(f"{name}\t{plan['missing']}")
            continue
        spare, hours = forecast(plan, t)
        if plan["assumed"]:
            print(f"{name}\t{'no reading' if name == 'claude' else 'limits unknown until a job reports them'}")
        for window, use in plan["windows"].items():
            if window in plan["assumed"]:
                continue
            print(f"{name}\t{window}\t{use['used']:.0f}% used\tresets in {hours[window]:.1f}h\t"
                  f"{max(0, spare[window]):.0f}% to spare\ta job takes {plan['cost'][window]:.1f}%")
    return 0


def route_command(space, args):
    with route_lock(space):
        decision = route(space, args.job_class)
    if args.json:
        print(json.dumps(decision))
    else:
        until = f" until {decision['wait_until']}" if decision["wait_until"] else ""
        print(decision["agent"] or decision["action"] + until, *decision["reasons"], sep="\n")
    return 0
