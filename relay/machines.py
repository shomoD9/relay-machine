"""Choose a machine for a job, say how to set it up, and manage GitHub origin setup.

relay.jobs calls `agent_for`, `placement`, `continuation` and `setup_section` when
it starts a job. relay.cli exposes `where` and `remote`, and checks --needs-mac
with `needs_mac`. relay.digest reads the names in `CLOUDS`.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import git as g
from .common import CLAUDE, CLAUDE_CLOUD, CLOUD, CODEX, MAC, RelayError


# Each agent has a cloud of its own. `cloud` stands for the chosen agent's.
CLOUDS = {CODEX: CLOUD, CLAUDE: CLAUDE_CLOUD}
LABELS = {CODEX: "Codex", CLAUDE: "Claude"}
TARGETS = ("auto", MAC, "cloud", *CLOUDS.values())
MEMINFO = Path("/proc/meminfo")
# What only this computer can give a job. Everything else can run in the cloud.
NEEDS = {
    "system": "builds or tests against this computer's operating system (windows, frameworks, signing, services)",
    "files": "reads files outside the repo",
    "sign-in": "uses a browser sign-in, keychain or account on this computer",
    "device": "uses a simulator or an attached device",
    "speed": "measures speed on this computer",
}


def needs_mac(value):
    # The argument type of --needs-mac. Free text used to pass here, and 40 of 53
    # jobs stayed on the Mac for a compiler that has a Linux build.
    kind, _, detail = (part.strip() for part in " ".join(value.split()).partition(":"))
    if kind in NEEDS and detail:
        return f"{kind}: {detail}"
    kinds = "\n".join(f"  {name:<8} {meaning}" for name, meaning in NEEDS.items())
    raise argparse.ArgumentTypeError(
        f"use KIND: DETAIL with one of these kinds:\n{kinds}\n"
        "A language, compiler or package is not a reason by itself. "
        "If it has a Linux build, add it to machines.setups.")


def github_origin(repo, push=False):
    """Return the OWNER/NAME that origin has on GitHub, or None. `push` asks where Git pushes."""
    # Git expands URL aliases. Match the hostname itself for both URL and SCP syntax.
    result = g.git(repo, "remote", "get-url", *(("--push", "--all") if push else ()), "origin", check=False)
    if result.returncode:
        return None
    url = result.stdout.decode(errors="replace").strip()
    path = r"([^/\s]+/[^/\s]+?)(?:\.git)?/?"
    if "://" not in url:
        match = re.fullmatch(r"(?:[^/@:\s]+@)?github\.com:" + path, url, re.I)
        return match and match[1]
    try:
        parsed = urlsplit(url)
        match = re.fullmatch("/" + path, parsed.path)
        return match[1] if (match and parsed.scheme in ("http", "https", "ssh", "git")
                            and parsed.hostname == "github.com") else None
    except ValueError:
        return None


def memory_free_percent():
    # Linux reports available and total memory in the same unit.
    if sys.platform.startswith("linux"):
        try:
            fields = dict(re.findall(r"^(MemAvailable|MemTotal):\s*(\d+)\s+kB$",
                                     MEMINFO.read_text(encoding="ascii"), re.MULTILINE))
            available, total = int(fields["MemAvailable"]), int(fields["MemTotal"])
            return 100 * available / total if total and available <= total else None
        except (OSError, ValueError, KeyError):
            return None
    if sys.platform != "darwin":
        return None
    # On macOS the last line reports the percentage directly.
    try:
        result = subprocess.run(["memory_pressure", "-Q"], check=True, timeout=5,
                                capture_output=True, text=True)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    lines = result.stdout.strip().splitlines()
    match = re.fullmatch(r"System-wide memory free percentage: (\d{1,3})%", lines[-1]) if lines else None
    return int(match[1]) if match and int(match[1]) <= 100 else None


def private_origin(repo):
    """Say whether GitHub confirms that the job's branches would go to a private repo.

    A Claude cloud job sends its brief and its report through GitHub. Only the
    answer `true` counts, so a failed check can't publish them.
    """
    name = github_origin(repo)
    # Git can push somewhere else than it fetches from.
    if not name or github_origin(repo, push=True) != name:
        return False
    try:
        result = subprocess.run(["gh", "api", f"repos/{name}", "--jq", ".private"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def no_sessions(config):
    # Relay can't start a Claude cloud session. The session that called relay does
    # it with its own tool, which only the desktop app provides. Return the reason
    # why this one can't, or None.
    setting = config.get("claude_cloud", "auto")
    if setting not in ("auto", "on", "off"):
        raise RelayError(f"Unknown machines.claude_cloud: {setting}")
    if setting == "off":
        return "machines.claude_cloud is off"
    if setting == "auto" and os.environ.get("CLAUDE_CODE_ENTRYPOINT") != "claude-desktop":
        return "only a session in the Claude desktop app can start one"
    return None


def agent_for(where, agent):
    # Each cloud belongs to one agent, so naming the cloud also names the agent.
    owner = next((name for name, cloud in CLOUDS.items() if cloud == where), None)
    if owner and agent not in ("auto", owner):
        raise RelayError(f"--agent {agent} and --where {where} name different agents. "
                         f"Drop one of them, or use --where cloud for {LABELS[agent]}'s own cloud.")
    return owner or agent


def decision(agent, target, mac, cloud, free=None):
    # Return the same fields for CLI output and the job's start row. A job can
    # only go to its own agent's cloud.
    reasons = [f"{MAC}: {mac}"]
    for owner, name in CLOUDS.items():
        reasons.append(f"{name}: " + (cloud if owner == agent else f"skipped because the job is {LABELS[agent]}'s"))
    return dict(where=target, where_reasons=reasons, memory_free_percent=free)


def continuation(agent):
    # The next agent gets the first one's commits in a local worktree.
    return decision(agent, MAC, "continues a job in a local worktree", "skipped because the job continues on the Mac")


def placement(repo, args, config, requested="auto", agent=CODEX):
    free = None
    own_cloud = CLOUDS[agent]
    if requested != "auto":
        # A bad value here can also come from machines.default_where.
        if requested not in TARGETS:
            raise RelayError(f"Unknown machines.default_where: {requested}")
        agent_for(requested, agent)
        if requested == MAC:
            return decision(agent, MAC, "selected by the requested placement", "skipped by the requested placement")
        if agent == CLAUDE and not private_origin(repo):
            raise RelayError("A Claude cloud job sends its brief and report through GitHub, and gh did not confirm "
                             "that origin is a private repo. Use --where mac.")
        return decision(agent, own_cloud, "skipped by the requested placement", "selected by the requested placement")
    short = config.get("short_job_minutes", 2)
    minimum = config.get("mac_min_free_percent", 25)
    if args.needs_mac is not None:
        target, mac, cloud = MAC, f"required by the job ({args.needs_mac})", "skipped because the job needs the Mac"
    elif not github_origin(repo):
        target = MAC
        mac = "selected because the repo has no GitHub origin"
        cloud = ("skipped because the repo has no GitHub origin. ask the user: create a private GitHub repo? "
                 f"(relay remote --repo {shlex.quote(str(repo))} --create)")
    elif args.minutes <= short:
        target = MAC
        mac = f"selected for a {args.minutes:g}-minute job (threshold {short:g} minutes)"
        cloud = "skipped because cloud startup and merge would take longer"
    elif agent == CLAUDE and no_sessions(config):
        target = MAC
        mac = "selected because this session can't start a Claude cloud session"
        cloud = f"skipped because {no_sessions(config)}"
    elif agent == CLAUDE and not private_origin(repo):
        target = MAC
        mac = "selected because gh did not confirm that origin is a private repo"
        cloud = "skipped because the brief and the report travel through GitHub"
    else:
        target = own_cloud
        if args.heavy:
            free = memory_free_percent()
        if args.heavy and free is None:
            source = "memory_pressure -Q" if sys.platform == "darwin" else "the free memory check"
            mac = f"skipped because {source} failed. Relay treated free memory as low"
            cloud = "selected for a heavy job with free memory treated as low"
        elif free is not None and free < minimum:
            mac = f"skipped to keep the Mac free ({free:g}% free memory, minimum {minimum:g}%)"
            cloud = "selected for a heavy job while the Mac is low on memory"
        else:
            # A successful memory check can show room without changing the cloud preference.
            mac = "skipped because the cloud is preferred by default"
            if free is not None:
                mac = f"has room ({free:g}% free memory); {mac}"
            cloud = "selected by the default preference for cloud"
    return decision(agent, target, mac, cloud, free)


def where(space, args):
    # Placement is read-only and works even for a new Git repo with no commits.
    chosen = placement(g.checkout(args.repo), args, space.config.get("machines", {}), agent=args.agent)
    if args.json:
        print(json.dumps(chosen))
    else:
        print(chosen["where"], *chosen["where_reasons"], sep="\n")
    return 0


def setup_section(space, repo, base):
    """Return the prompt section that installs what the repo needs on a cloud machine, or nothing.

    Each entry of machines.setups names a file that marks a kind of repo and a
    script in relay's home. The machine can't see that home, so the prompt
    carries the script's text.
    """
    section = ""
    for setup in space.config.get("machines", {}).get("setups", []):
        if g.git(repo, "cat-file", "-e", f"{base}:{setup['marker']}", check=False).returncode:
            continue
        path = space.home / Path(setup["script"]).expanduser()
        try:
            script = path.read_text(encoding="utf-8").rstrip("\n")
        except OSError as error:
            raise RelayError(f"machines.setups needs {path} for {setup['marker']}: {error.strerror}.") from None
        # A script may hold a Markdown fence of its own.
        fence = "```"
        while fence in script:
            fence += "`"
        section += f"\n\n{fence}sh\n{script}\n{fence}"
    return section and f"""

## Set up this machine

This machine lacks tools that the repository needs. Check out the job branch as
the Relay rules below say. Then, before any other work, save each script below
outside the checkout, run it with `sh` from the checkout's root, and follow what
it prints about PATH. If a script fails, stop and report its output.{section}"""


def remote(space, args):
    repo = g.checkout(args.repo)
    if not args.create:
        print("GitHub origin is configured." if github_origin(repo) else "No GitHub origin is configured.")
        return 0
    # Share the repo lock with job launches and refuse to replace any existing origin.
    with space.repo_lock(g.common_dir(repo)):
        if "origin" in g.value(repo, "remote").splitlines():
            raise RelayError("An origin already exists. Private repository creation requires no origin.")
        # Ask GitHub CLI for the authenticated login without showing its diagnostics.
        account = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                                 cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        login = account.stdout.strip()
        if account.returncode or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", login):
            raise RelayError("Could not determine the GitHub login. Run gh auth login and retry.")
        name = f"{login}/{repo.name}"
        result = subprocess.run(
            ["gh", "repo", "create", name, "--private", "--source", str(repo), "--remote", "origin", "--push"],
            cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )
        if result.returncode:
            raise RelayError(result.stderr.strip() or f"gh repo create exited with status {result.returncode}.")
        print(f"Created private GitHub repo {name}, configured origin and pushed {repo}.")
    return 0
