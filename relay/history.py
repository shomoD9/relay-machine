"""Count line changes in indexed Git histories for relay.digest."""

import fnmatch
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import git as g
from .common import RelayError


def repositories(settings):
    # The settings file supplies the index. Store no other settings content.
    try:
        data = json.loads(settings.read_bytes())
    except FileNotFoundError:
        return
    home = settings.parent.parent
    paths = data.get("permissions", {}).get("additionalDirectories", [])
    seen = set()
    for path in (home, *(home / Path(value).expanduser() for value in paths)):
        try:
            repo = g.checkout(path)
        except RelayError:
            continue
        common = g.common_dir(repo)
        if common not in seen:
            seen.add(common)
            yield repo


def ignored(path, patterns):
    # A build directory or lockfile may live anywhere in a monorepo.
    parts = path.split("/")
    return any(fnmatch.fnmatchcase("/".join(parts[i:]), pattern)
               for i in range(len(parts)) for pattern in patterns)


def history(settings, earliest, patterns, claude_jobs=frozenset()):
    # NUL delimiters preserve paths with tabs and newlines. The trailer atom
    # uses Git's parser so a lookalike in the subject or body has no effect.
    # Jobs done by Claude carry the same trailer. The digest names them so that
    # their lines stay out of Codex's share.
    seen = set()
    for repo in repositories(settings):
        log = g.git(repo, "log", "--all", "--no-merges", "--find-renames",
                    f"--since-as-filter={earliest.isoformat()}",
                    "--format=%x00%H%x00%ct%x00%(trailers:key=Relay-Job,valueonly,unfold)",
                    "--numstat", "-z").stdout
        yield from parse_log(log, seen, patterns, claude_jobs)


def parse_log(log, seen, patterns, claude_jobs):
    records = iter(log.split(b"\0"))
    if next(records):
        raise RelayError("Git returned an unexpected commit header.")
    # The blank marker before the next SHA terminates the preceding numstat.
    for sha in records:
        if not sha:
            break
        ts = datetime.fromtimestamp(int(next(records)), timezone.utc)
        codex_jobs = set(os.fsdecode(next(records)).split()) - claude_jobs
        lines = 0
        for entry in records:
            entry = entry.removeprefix(b"\n")
            if not entry:
                break
            insertions, deletions, path = entry.split(b"\t", 2)
            # --numstat -z encodes renames with an empty path followed by
            # two names. Use the destination for the configured path filter.
            if not path:
                next(records)
                path = next(records)
            if insertions != b"-" and not ignored(os.fsdecode(path), patterns):
                lines += int(insertions) + int(deletions)
        if sha not in seen:
            seen.add(sha)
            yield ts, lines, bool(codex_jobs)
