"""Dispatch bin/relay commands to placement, job, digest and delegation handlers."""

import argparse
import math
import sys
from pathlib import Path

from .common import CODEX, RelayError, Workspace


def positive_minutes(value):
    # Both job estimates and watchdog limits accept fractions of a minute.
    try:
        value = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a positive number of minutes") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("use a positive number of minutes")
    return value


def parser(config):
    from . import gate, jobs, machines, ping, plans, statusline
    from .digest import digest

    # Register commands using the merged package and home defaults.
    cli = argparse.ArgumentParser(prog="relay", description="Run, review and measure background jobs.")
    commands = cli.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Give a job to Codex or a Claude agent on its own branch")
    where = commands.add_parser("where", help="Choose a machine for a job")
    # The placement preview and job launch accept the same inputs.
    for command in (run, where):
        command.add_argument("--repo", required=True)
        command.add_argument("--heavy", action="store_true")
        command.add_argument("--needs-mac", metavar="KIND:DETAIL", type=machines.needs_mac,
                             help=f"Keep the job on this computer. KIND is one of {', '.join(machines.NEEDS)}")
        command.add_argument("--minutes", type=positive_minutes, default=10)
    where.add_argument("--agent", choices=tuple(machines.CLOUDS), default=CODEX, help="Whose job it is")
    where.add_argument("--json", action="store_true")
    where.set_defaults(handler=machines.where)
    remote = commands.add_parser("remote", help="Check or create a GitHub origin")
    remote.add_argument("--repo", required=True)
    remote.add_argument("--create", action="store_true")
    remote.set_defaults(handler=machines.remote)

    run.add_argument("--agent", choices=jobs.AGENTS, default=config.get("agent", "auto"),
                     help="Who does the job. auto picks the plan with room to spare")
    run.add_argument("--why", metavar="TEXT", help="Why you named an agent, for the ledger")
    run.add_argument("--where", choices=machines.TARGETS, default=config.get("machines", {}).get("default_where", "auto"),
                     help="Where the job runs. cloud means the chosen agent's own cloud")
    run.add_argument("--brief", required=True)
    run.add_argument("--class", dest="job_class", required=True)
    run.add_argument("--title", required=True)
    run.add_argument("--mode", choices=("auto", "in-place", "worktree"), default=config["mode"])
    run.add_argument("--model", default=config["model"])
    run.add_argument("--effort", default=config["effort"])
    run.add_argument("--stall-minutes", type=positive_minutes, default=config["stall_minutes"])
    # Research jobs (reading wikis, papers, chapter recaps) need Codex's own web search tool;
    # network access alone only gives it curl, which many sites block.
    run.add_argument("--search", action="store_true", help="Turn on Codex's live web search tool")
    run.set_defaults(handler=jobs.run)

    # Relay supervises Codex itself. A Claude agent's job is ended by hand.
    done = commands.add_parser("done", help="End a job that a Claude agent did")
    done.add_argument("job")
    done.add_argument("--failed", action="store_true", help="The work is unfinished")
    done.add_argument("--limit", action="store_true", help="Claude's usage limit stopped it. Hand the rest over")
    done.add_argument("--note", metavar="TEXT")
    done.add_argument("--session", metavar="ID", help="The Claude cloud session that did it, for the ledger")
    done.add_argument("--report", metavar="FILE", help="Report from a local Claude agent. Use - for stdin")
    done.set_defaults(handler=jobs.done)
    local = commands.add_parser("local", help="Run a prepared Claude cloud job on this computer instead")
    local.add_argument("job")
    local.set_defaults(handler=jobs.local)
    handover = commands.add_parser("handover", help="Continue an unfinished job as a new job on top of its work")
    handover.add_argument("job")
    handover.add_argument("--agent", choices=jobs.AGENTS, default="auto")
    handover.set_defaults(handler=jobs.handover)

    # Relay reads Codex's limits itself. Claude's come from get_usage in the desktop
    # app, or from the status line in a terminal.
    limits = commands.add_parser("limits", help="Show what each plan has left, or record Claude's reading")
    limits.add_argument("plan", nargs="?", choices=("claude",))
    limits.add_argument("--json", metavar="RESULT", help="The whole result of get_usage")
    limits.set_defaults(handler=plans.limits)
    line = commands.add_parser("statusline", help="Read Claude's limits from your status line in a terminal")
    line.add_argument("action", choices=("on", "off", "status"))
    line.set_defaults(handler=statusline.command)
    route = commands.add_parser("route", help="Show which plan would take a job, and why")
    route.add_argument("--class", dest="job_class", required=True)
    route.add_argument("--json", action="store_true")
    route.set_defaults(handler=plans.route_command)

    verdict = commands.add_parser("verdict", help="Record Claude's review")
    verdict.add_argument("job")
    verdict.add_argument("verdict", choices=("accepted", "fixed", "redone"))
    verdict.add_argument("--note")
    verdict.set_defaults(handler=jobs.verdict)

    # Manual closure records an interruption for jobs without enough evidence.
    close = commands.add_parser("close", help="Record an interrupted job")
    close.add_argument("job")
    close.add_argument("--reason", required=True)
    close.set_defaults(handler=jobs.close)

    keep = commands.add_parser("keep", help="Record Claude's decision to write code")
    keep.add_argument("--reason", type=gate.keep_reason, choices=gate.REASONS, required=True)
    keep.add_argument("--lines", type=int, required=True)
    keep.add_argument("--note", required=True)
    keep.set_defaults(handler=gate.keep)
    commands.add_parser("gate", help="Check a Claude PreToolUse hook payload from stdin")

    status = commands.add_parser("status", help="List recent jobs")
    status.add_argument("--all", action="store_true")
    status.set_defaults(handler=jobs.status)

    weekly = commands.add_parser("ping", help="Set or show weekly anonymous usage consent")
    weekly.add_argument("action", choices=("on", "off", "status"))
    weekly.set_defaults(handler=ping.answer)
    commands.add_parser("doctor", help="Check prerequisites and the Claude Code hook")
    # The skill reads the user's own rules from "$(relay home)/RULES.md".
    home = commands.add_parser("home", help="Print the data folder that holds the ledger, config and RULES.md")
    home.set_defaults(handler=lambda space, args: print(space.home) or 0)

    for action, help_text in (("land", "Merge a job into its original branch"), ("drop", "Discard a job branch")):
        finish = commands.add_parser(action, help=help_text)
        finish.add_argument("job")
        if action == "drop":
            finish.add_argument("--keep-branch", action="store_true")
        finish.set_defaults(handler=jobs.finish)

    steward = commands.add_parser("digest", help="Build a Markdown report of jobs, handoffs and token use")
    steward.add_argument("--since", default="last")
    steward.add_argument("--out")
    steward.add_argument("--mark", action="store_true")
    steward.set_defaults(handler=digest)
    return cli


def main(argv=None, root=None):
    # Resolve the installation independently of the caller's working directory.
    root = Path(root).resolve() if root else Path(__file__).resolve().parents[1]
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 1 and argv[0] == "gate":
        # The hook owns its fail-open handling, including configuration errors.
        from .gate import run

        return run(root)
    if list(argv) in (["statusline", "record"], ["statusline", "print"]):
        # The status line script calls these after each message. They stay silent on every error.
        from .statusline import from_script

        return from_script(root, argv[1])
    if list(argv) == ["doctor"]:
        # Doctor reports home errors directly, even when an ordinary command cannot start.
        from .doctor import check

        return check(root)
    try:
        space = Workspace(root)
        args = parser(space.config).parse_args(argv)
        return args.handler(space, args)
    except (RelayError, OSError, ValueError, KeyError) as error:
        print(f"relay: {error}", file=sys.stderr)
        return 1
