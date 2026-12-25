"""Exercise Claude cloud jobs with a stand-in session, a local bare origin and a fake gh."""

import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from relay import claude, git as g, jobs
from relay.common import Workspace, claude_worktrees, instant, jobs_by_id
from support import GIT_EMAIL, change_config, command, commit, create_repo, relay_space, route_to, write_jsonl


# Codex continues a job on the Mac and writes down which commits it found.
FAKE_CODEX = r"""
import subprocess
import sys
from pathlib import Path
sys.stdin.read()
Path("seen.txt").write_text(subprocess.check_output(["git", "log", "--format=%s"], text=True))
"""
# Trailing spaces, comment lines, other scripts and blank lines at the end must all survive.
BRIEF = "# Not a comment\n\n#also kept\nTrailing spaces   \n\tPrüfe – 日本語 🚀\n```sh\nmake\n```\n\n\n"


class Session:
    """Stand-in for a Claude cloud session: a shallow clone of the default branch that follows its prompt."""

    def __init__(self, test, output):
        self.folder = test.base / f"cloud checkout {len(test.sessions)}"
        test.sessions.append(self)
        self.home = test.base / f"cloud-home-{len(test.sessions)}"
        self.home.mkdir()
        settings = ("user.name=Cloud Fixture", f"user.email={GIT_EMAIL}", f"core.hooksPath={os.devnull}",
                    "commit.gpgsign=false")
        g.git(test.base, "clone", "-q", "--depth", "1", *(part for item in settings for part in ("-c", item)),
              test.origin.as_uri(), str(self.folder))
        # The user's session passes on one line, and everything else comes from origin.
        line = re.search(r"^Run `(.+?)`\. The commit message it prints is your whole brief", output, re.M)
        self.brief = self.shell(line[1])
        self.job = re.search(r"^Relay-Brief: (\S+)$", self.brief, re.M)[1]
        self.checkout, *_, self.deliver = re.findall(r"^```sh\n(.*?)^```$", self.brief.partition(
            "## Relay rules")[2], re.M | re.S)
        self.script = re.search(r"^```python\n(.*?)^```$", self.brief, re.M | re.S)[1]
        self.shell(self.checkout)

    def shell(self, script):
        # Keep the prompt's /tmp files inside the test's own folder.
        result = subprocess.run(["sh", "-ec", script.replace("/tmp/", f"{self.home}/")], cwd=self.folder,
                                env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        assert result.returncode == 0, result.stderr.decode()
        return result.stdout.decode()

    def spend(self, *messages):
        rows = [{"type": "assistant", "message": {"id": name, "model": model, "usage": dict(
            zip(claude.USAGE_FIELDS, counts))}} for name, model, counts in messages]
        write_jsonl(self.home / ".claude/projects/app/session.jsonl", rows)

    def work(self, name, text="cloud\n", push=True):
        (self.folder / name).write_text(text)
        sha = commit(self.folder, f"Write {name}", f"Relay-Job: {self.job}")
        if push:
            self.push()
        return sha

    def push(self, *flags):
        g.git(self.folder, "push", "-q", *flags, "origin", f"HEAD:relay/{self.job}")

    def report(self, text="All checks passed.\n"):
        (self.home / "relay-report.txt").write_text(f"Relay-Report: {self.job}\n\n{text}", encoding="utf-8")
        (self.home / "relay-usage.py").write_text(self.script, encoding="utf-8")
        self.shell(self.deliver)


class ClaudeCloudTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base, self.sessions = Path(temp.name).resolve(), []
        self.root = relay_space(self, self.base)
        self.space = Workspace(self.root)
        self.repo = create_repo(self.base / "target")
        (self.repo / "tracked.txt").write_text("original\n")
        self.remote_main = commit(self.repo, "Shared base")
        self.origin = self.base / "origin.git"
        g.git(self.base, "init", "--bare", "-q", "-b", "main", str(self.origin))
        g.git(self.origin, "config", "core.hooksPath", "hooks")
        g.git(self.repo, "remote", "add", "origin", str(self.origin))
        g.git(self.repo, "push", "-q", "origin", "main")
        (self.repo / "local-base.txt").write_text("Only relay pushes this.\n")
        self.start = commit(self.repo, "Unpublished base")
        self.brief = self.base / "brief.md"
        self.brief.write_bytes(BRIEF.encode())
        # A gh that answers the one question relay asks, and a codex for handovers.
        tools = self.base / "bin"
        tools.mkdir()
        for name, text in (("gh", '#!/bin/sh\necho "$FAKE_PRIVATE"\n'),
                           ("codex", f"#!{sys.executable}\n{FAKE_CODEX}")):
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        env = patch.dict(os.environ, {
            "PATH": os.pathsep.join((str(tools), os.environ["PATH"])), "FAKE_PRIVATE": "true",
            "RELAY_CODEX_BIN": str(tools / "codex"), "CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
            "CLAUDE_CODE_SESSION_ID": "thread", "RELAY_NO_PING": "1"})
        env.start()
        self.addCleanup(env.stop)
        # The origin is a local folder that answers to a GitHub name.
        for target, value in (("relay.machines.github_origin", "owner/target"), ("relay.jobs.plans.exhausted", None)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.route = route_to(self, "claude")

    def relay(self, *args, code=0):
        actual, output, errors = command(self.root, *args)
        self.assertEqual(actual, code, output + errors)
        return output + errors

    def run_job(self, *extra, code=0, title="Cloud job"):
        output = self.relay("run", "--repo", self.repo, "--brief", self.brief, "--class", "build",
                            "--title", title, *extra, code=code)
        start = next(row for row in reversed(self.space.rows()) if row["event"] == "start")
        return output, start

    def remote(self):
        return dict(line.split() for line in g.value(
            self.origin, "for-each-ref", "--format=%(refname:short) %(objectname)").splitlines())

    def assert_origin_has_only_main(self):
        self.assertEqual(self.remote(), {"main": self.remote_main})

    def reject(self, suffix):
        # A server-side rule against new branches, as a repository can have.
        hook, pattern = self.origin / "hooks/update", f"*{suffix}"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\ncase "$2$1" in 0000*{pattern}) echo refused >&2; exit 1 ;; esac\n')
        hook.chmod(0o755)

    def test_a_cloud_job_from_run_to_landing(self):
        # Changes in the user's checkout stay out of the job and stay as they are.
        (self.repo / "tracked.txt").write_text("the user's edit\n")
        (self.repo / "notes.txt").write_text("untracked\n")
        output, start = self.run_job("--minutes", 30)
        job, branch, workdir = start["job"], start["branch"], Path(start["workdir"])
        self.assertEqual((start["agent"], start["where"], start["mode"], start["pid"]),
                         ("claude", "claude-cloud", "worktree", None))
        self.assertEqual([start[key] for key in ("needs_mac", "heavy", "minutes")], [None, False, 30])
        self.assertNotIn("cloud_thread", start)
        self.assertGreater(instant(start["lease_until"]) - instant(start["ts"]), timedelta(hours=2.9))
        prompt = (f"Run `git fetch origin {branch}-brief && git log -1 --format=%B FETCH_HEAD`. "
                  "The commit message it prints is your whole brief from Relay. Carry it out.")
        lines = output.splitlines()
        self.assertEqual(lines[:6], [
            "2 uncommitted files are not part of this job.", f"{job}  ready for a Claude cloud session",
            "Repository owner/target", "Title Cloud job", f"Lease until {start['lease_until']}", "Next steps:"])
        self.assertEqual((lines[7], len(lines)), (prompt, 11))
        self.assertIn(f"relay done {job}", lines[9])
        # Relay keeps no lock and no local branch for the brief.
        self.assertFalse((self.root / f"state/running/{job}.lock").exists())
        self.assertEqual(g.value(self.repo, "branch", "--format=%(refname:short)").splitlines(), ["main", branch])
        carrier = self.remote()[f"{branch}-brief"]
        self.assertEqual(self.remote(), {"main": self.remote_main, branch: self.start, f"{branch}-brief": carrier})
        self.assertEqual(g.value(self.origin, "rev-parse", f"{carrier}^"), self.start)
        self.assertEqual(g.changed_paths(self.origin, f"{carrier}^", carrier), set())

        # The whole prompt arrives, and the brief inside it, byte for byte.
        kept = (self.root / "jobs" / job / "prompt.md").read_bytes()
        message = g.git(self.origin, "cat-file", "commit", carrier).stdout.partition(b"\n\n")[2]
        self.assertEqual(message, f"Relay-Brief: {job}\n\n".encode() + kept)
        self.assertTrue(kept.startswith(BRIEF.encode()))
        session = Session(self, output)
        self.assertEqual(session.brief.encode(), message + b"\n")
        for text in ("`Claude - relay agent`", f"`Relay-Job: {job}`", "open no pull request",
                     "never push the default branch", "also when you stop early"):
            self.assertIn(text, session.brief)
        for text in (str(self.root), "Relay commits after you exit", "Set up this machine"):
            self.assertNotIn(text, session.brief)

        # The session pushes as it goes. Until its report arrives the job stays open.
        self.assertIn("pushed 0 commits but no report", self.relay("done", job, code=1))
        session.work("one.txt")
        work = session.work("two.txt")
        output = self.relay("done", job, code=1)
        for text in ("pushed 2 commits but no report", "may still be working", f"relay done {job} --failed", "--limit"):
            self.assertIn(text, output)
        self.assertEqual((self.space.rows(), g.value(workdir, "rev-parse", "HEAD")), ([start], self.start))
        self.assertIn("build\tclaude\trunning", self.relay("status"))
        session.spend(("a", "claude-opus-5-6", (100, 20, 30, 10)), ("a", "claude-opus-5-6", (100, 20, 30, 12)),
                      ("b", "claude-haiku-4-5", (10, 0, 0, 0)), ("c", "<synthetic>", (0, 0, 0, 9)))
        session.report("Both files exist – geprüft.\n\n# Risky\nNothing.\n")
        self.assertIn("build\tclaude\treport ready", self.relay("status"))

        output = self.relay("done", job, "--session", "session_1", "--note", "Fine")
        end = self.space.rows()[-1]
        self.assertEqual([end[key] for key in ("status", "commit", "files_changed", "insertions", "cloud_session", "note")],
                         ["done", work, 2, 2, "session_1", "Fine"])
        # Opus: 100 + 25 + 3 + 60. Haiku: 10 at 0.2. The harness's own message costs nothing.
        self.assertEqual(end["claude_tokens"],
                         dict(input=110, cache_write=20, cache_read=30, output=12, weighted=190.0))
        self.assertEqual((self.root / "jobs" / job / "report.md").read_text(encoding="utf-8"),
                         "Both files exist – geprüft.\n\n# Risky\nNothing.\n")
        self.assertIn("Claude tokens input 110", output)
        self.assertEqual(g.value(workdir, "rev-parse", "HEAD"), work)
        self.assertIn("already ended with status done", self.relay("done", job, code=1))
        self.relay("verdict", job, "accepted")
        self.relay("land", job)
        self.assertEqual((g.value(self.repo, "rev-parse", "HEAD"), g.branch(self.repo)), (work, "main"))
        self.assertEqual(((self.repo / "tracked.txt").read_text(), (self.repo / "notes.txt").read_text()),
                         ("the user's edit\n", "untracked\n"))
        self.assertFalse(workdir.exists())
        self.assert_origin_has_only_main()

    def test_a_refused_session_brings_the_job_back_to_this_computer(self):
        # The setup section belongs to a cloud machine. The brief has to survive without it.
        (self.root / "setup.sh").write_text("echo ready\n")
        change_config(self.root, machines={"setups": [{"marker": "tracked.txt", "script": "setup.sh"}]})
        output, start = self.run_job()
        self.assertIn(f"relay local {start['job']}", output)
        self.assertIn(f"Read {self.root / 'jobs' / start['job'] / 'prompt.md'} and carry it out.",
                      self.relay("local", start["job"]))
        self.assert_origin_has_only_main()
        text = (self.root / "jobs" / start["job"] / "prompt.md").read_text()
        self.assertTrue(text.startswith(BRIEF.rstrip() + "\n\n## Relay rules\n\nWork only in"))
        self.assertNotIn("Relay-Report", text)
        moved = jobs_by_id(self.space.rows())[start["job"]]["start"]
        self.assertEqual((moved["where"], moved["workdir"]), ("mac", start["workdir"]))
        self.assertIn("already runs on this computer", self.relay("local", start["job"], code=1))
        # From here it is a local job: relay commits what the agent wrote.
        (Path(start["workdir"]) / "local.txt").write_text("local\n")
        report = self.root / "local report.md"
        report.write_text("Finished locally.\n")
        self.relay("done", start["job"], "--report", report)
        self.relay("land", start["job"])
        self.assertTrue((self.repo / "local.txt").is_file())

    def test_local_refuses_once_a_session_has_pushed(self):
        output, start = self.run_job()
        Session(self, output).work("cloud.txt")
        self.assertIn("already pushed work", self.relay("local", start["job"], code=1))
        self.assertIn(f"relay/{start['job']}", self.remote())

    def test_a_failed_push_ends_the_job_and_leaves_origin_clean(self):
        for which in ("", "-brief"):
            with self.subTest(which=which):
                self.reject(which)
                output, start = self.run_job(code=1)
                end = self.space.rows()[-1]
                self.assertEqual([end[key] for key in ("status", "cloud_branch_pushed", "commit", "claude_tokens")],
                                 ["failed", False, None, None])
                self.assertIn(f"Could not push {start['branch']}{which} to origin", end["reason"])
                self.assertIn("refused", end["reason"])
                self.assertEqual(output.splitlines()[-1], "rerun with --where mac")
                self.assertNotIn("ready for", output)
                self.assertFalse((self.root / f"state/running/{start['job']}.lock").exists())
                self.assert_origin_has_only_main()
                self.relay("drop", start["job"])
        self.assertEqual(g.value(self.repo, "branch", "--format=%(refname:short)"), "main")

    def test_a_failed_cleanup_after_a_failed_push_is_left_to_drop(self):
        self.reject("-brief")
        with patch("relay.git.delete_job_branch", side_effect=g.RelayError("Origin is gone.")):
            output, start = self.run_job(code=1)
        self.assertIn(f"{start['branch']} is still on origin", output)
        self.assertIs(self.space.rows()[-1]["cloud_branch_pushed"], True)
        self.relay("drop", start["job"])
        self.assert_origin_has_only_main()

    def test_a_report_can_carry_files_or_stand_alone(self):
        # Without other changes the job ends like a local one that changed nothing.
        output, start = self.run_job()
        session = Session(self, output)
        session.report()
        output = self.relay("done", start["job"])
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["commit"], end["files_changed"], end["claude_tokens"]), ("done", None, 0, None))
        self.assertIn("the cloud session reported no usable count", output)
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), self.start)
        self.relay("drop", start["job"])

        # Files that slipped into the report's commit are work. A corrected report
        # leaves two empty commits, and neither of them is.
        for slip in (True, False):
            with self.subTest(slip=slip):
                output, start = self.run_job()
                session = Session(self, output)
                work = session.work("one.txt")
                if slip:
                    (session.folder / "late.txt").write_text("late\n")
                    g.git(session.folder, "add", "-A")
                else:
                    session.report("First try.\n")
                session.report("Second try.\n")
                tip = self.remote()[start["branch"]]
                self.relay("done", start["job"])
                end = self.space.rows()[-1]
                self.assertEqual((end["commit"], end["files_changed"]), (tip, 2) if slip else (work, 1))
                self.assertEqual((self.root / "jobs" / start["job"] / "report.md").read_text(), "Second try.\n")
                self.relay("drop", start["job"])
        self.assert_origin_has_only_main()

    def test_done_keeps_the_job_open_until_origin_answers_and_fits(self):
        output, start = self.run_job()
        job = start["job"]
        session = Session(self, output)
        session.work("one.txt")
        session.report()
        g.git(self.repo, "remote", "set-url", "origin", str(self.origin) + "-missing")
        for flag in ((), ("--failed",), ("--limit",)):
            output = self.relay("done", job, *flag, code=1)
            self.assertIn("The job stays open", output)
            self.assertIn(f"relay close {job}", output)
        g.git(self.repo, "remote", "set-url", "origin", str(self.origin))
        # A branch that was rewritten no longer continues the user's code.
        g.git(session.folder, "switch", "-q", "--orphan", "other")
        session.work("one.txt", push=False)
        session.push("--force")
        session.report()
        self.assertIn("not a fast-forward", self.relay("done", job, code=1))
        self.assertIn("not a fast-forward", self.relay("done", job, "--failed", code=1))
        self.assertEqual((self.space.rows(), g.value(Path(start["workdir"]), "rev-parse", "HEAD")), ([start], self.start))
        # Nothing is left to collect once the branch is gone, and --failed says so.
        g.git(self.origin, "update-ref", "-d", f"refs/heads/{start['branch']}")
        self.assertIn(f"Origin no longer has {start['branch']}", self.relay("done", job, code=1))
        self.relay("done", job, "--failed")
        self.assertEqual((self.space.rows()[-1]["status"], self.space.rows()[-1]["commit"]), ("failed", None))
        self.relay("drop", job)
        self.assert_origin_has_only_main()

    def test_done_can_resume_after_it_moved_the_checkout(self):
        output, start = self.run_job()
        session = Session(self, output)
        work = session.work("one.txt")
        session.report()
        with patch("relay.common.Workspace.record", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.relay("done", start["job"], code=1))
        self.relay("done", start["job"])
        self.assertEqual((self.space.rows()[-1]["commit"], self.space.rows()[-1]["files_changed"]), (work, 1))

    def test_failed_collects_what_was_pushed_without_a_report(self):
        output, start = self.run_job()
        work = Session(self, output).work("one.txt")
        self.relay("done", start["job"], "--failed")
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["commit"], end["claude_tokens"]), ("failed", work, None))
        self.assertFalse((self.root / "jobs" / start["job"] / "report.md").exists())

    def test_a_claude_job_obeys_where_mac(self):
        output, start = self.run_job("--where", "mac")
        self.assertIn("ready for a Claude agent", output)
        self.assertEqual((start["where"], start["where_reasons"][0]), ("mac", "mac: selected by the requested placement"))
        self.assertIn("--session names a Claude cloud session", self.relay("done", start["job"], "--session", "x", code=1))
        self.assert_origin_has_only_main()

    def test_a_limit_hands_the_pushed_commits_to_codex(self):
        for reported in (False, True):
            with self.subTest(reported=reported):
                self.route.return_value = dict(self.route.return_value, agent="claude")
                output, start = self.run_job()
                session = Session(self, output)
                work = session.work("one.txt")
                if reported:
                    session.report("The first file is done.\n")
                self.route.return_value = dict(self.route.return_value, agent="codex")
                self.relay("done", start["job"], "--limit")
                end, new, drop, last = self.space.rows()[-4:]
                self.assertEqual((end["limit"], end["commit"], new["base"], new["where"]), (True, work, work, "mac"))
                self.assertEqual((drop["superseded_by"], last["status"]), (new["job"], "done"))
                # Codex found the partial work and no message to relay among it.
                seen = (Path(new["workdir"]) / "seen.txt").read_text().splitlines()
                self.assertEqual(seen, ["Write one.txt", "Unpublished base", "Shared base"])
                if reported:
                    self.assertIn("> The first file is done.", (self.root / "jobs" / new["job"] / "prompt.md").read_text())
                self.assert_origin_has_only_main()

    def test_a_handover_places_claudes_job_like_a_new_one(self):
        # An interrupted cloud job continues in the cloud, with what was pushed late.
        output, start = self.run_job("--heavy", "--minutes", 40)
        session = Session(self, output)
        work = session.work("one.txt")
        self.relay("close", start["job"], "--reason", "Stopped")
        session.report("Late report.\n")
        with patch("relay.machines.memory_free_percent", return_value=50):
            output = self.relay("handover", start["job"])
        new = self.space.rows()[-2]
        self.assertEqual((new["where"], new["base"], new["heavy"], new["minutes"]), ("claude-cloud", work, True, 40))
        self.assertIn(f"{new['job']}  ready for a Claude cloud session", output)
        self.assertEqual(set(self.remote()), {"main", new["branch"], f"{new['branch']}-brief"})
        session = Session(self, output)
        self.assertIn("> Late report.", session.brief)
        self.assertIn("## Work so far", session.brief)
        self.assertNotIn(str(self.root), session.brief)
        self.assertTrue((session.folder / "one.txt").is_file())

        # A refused push must not send the work to the cloud again.
        self.relay("close", new["job"], "--reason", "Stopped")
        self.reject("-brief")
        output = self.relay("handover", new["job"], code=1)
        failed = self.space.rows()[-1]["job"]
        self.assertIn(f"relay handover {failed}", output)
        self.assertIn("ready for a Claude agent", self.relay("handover", failed))
        last = self.space.rows()[-2]
        self.assertEqual((last["where"], last["base"], len(last["where_reasons"])), ("mac", work, 3))
        self.assert_origin_has_only_main()

    def test_a_handover_stays_on_the_mac_when_the_first_job_did_or_says_nothing(self):
        for change, args in (("needs", ("--needs-mac", "files: reads ~/notes")), ("old row", ("--where", "mac")),
                             ("config", ("--where", "mac"))):
            with self.subTest(change):
                _, start = self.run_job(*args)
                self.relay("done", start["job"], "--failed")
                if change == "old row":
                    rows = self.space.rows()
                    for row in rows:
                        for key in jobs.PLACEMENT_FIELDS:
                            row.pop(key, None)
                    write_jsonl(self.space.ledger, rows)
                if change == "config":
                    change_config(self.root, machines={"default_where": "mac"})
                self.assertIn("ready for a Claude agent", self.relay("handover", start["job"]))
                self.assertEqual(self.space.rows()[-2]["where"], "mac")
        self.assert_origin_has_only_main()

    def test_two_jobs_in_one_repo_end_and_land_in_either_order(self):
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                pairs = []
                for number in (0, 1):
                    output, start = self.run_job(title=f"Part {number}")
                    pairs.append((start, Session(self, output)))
                for index in order:
                    start, session = pairs[index]
                    session.work(f"part-{order[0]}-{index}.txt")
                    session.report(f"Part {index}.\n")
                    self.relay("done", start["job"])
                for index in reversed(order):
                    self.relay("land", pairs[index][0]["job"])
                for index in order:
                    self.assertTrue((self.repo / f"part-{order[0]}-{index}.txt").is_file())
                self.assertNotIn("Relay-Report", g.value(self.repo, "log", "--format=%s"))
                self.assert_origin_has_only_main()

    def test_land_and_drop_accept_branches_that_are_already_gone(self):
        for action, local in (("land", True), ("drop", True), ("drop", False)):
            with self.subTest(action=action, local=local):
                output, start = self.run_job()
                if action == "land":
                    Session(self, output).work("land.txt")
                self.relay("done", start["job"], "--failed")
                if local:
                    for name in (start["branch"], f"{start['branch']}-brief"):
                        g.git(self.origin, "update-ref", "-d", f"refs/heads/{name}")
                else:
                    # Only the remote branches are left of this one.
                    g.git(self.repo, "worktree", "remove", start["workdir"])
                    g.git(self.repo, "branch", "-D", start["branch"])
                self.relay(action, start["job"])
                self.assert_origin_has_only_main()

    def test_an_ended_lease_asks_origin_first(self):
        output, finished = self.run_job(title="Finished")
        Session(self, output).report()
        _, silent = self.run_job(title="Silent")
        # While the lease runs, only relay status may use the network.
        with patch("relay.git.remote_tip", side_effect=AssertionError("network")):
            jobs.reconcile(self.space, "digest")
        self.assertEqual(len(self.space.rows()), 2)
        later = instant(silent["lease_until"]) + timedelta(minutes=1)
        with patch("relay.jobs.now", return_value=later):
            g.git(self.repo, "remote", "set-url", "origin", str(self.origin) + "-missing")
            self.assertEqual(self.relay("status").count("\trunning\t"), 2)
            g.git(self.repo, "remote", "set-url", "origin", str(self.origin))
            with patch("relay.git.remote_tip", wraps=g.remote_tip) as look:
                output = self.relay("status")
            # Status reuses the answer that reconcile got.
            self.assertEqual(look.call_count, 2)
        self.assertRegex(output, f"{finished['job']}\t.*\treport ready\t")
        self.assertRegex(output, f"{silent['job']}\t.*\tinterrupted\t")
        end = self.space.rows()[-1]
        self.assertEqual((end["job"], end["status"], end["claude_tokens"]), (silent["job"], "interrupted", None))
        self.relay("done", finished["job"])

    def test_status_stops_waiting_for_a_silent_origin(self):
        _, start = self.run_job()
        # Git starts this command to reach origin. It holds Git's pipes open, as a stuck connection does.
        g.git(self.repo, "config", "protocol.ext.allow", "always")
        g.git(self.repo, "remote", "set-url", "origin", "ext::sleep 30")
        began = time.monotonic()
        with patch("relay.jobs.LOOK_SECONDS", 0.5):
            self.assertIn("\trunning\t", self.relay("status"))
        self.assertLess(time.monotonic() - began, 10)

    def test_writes_in_the_local_worktree_belong_to_the_thread(self):
        _, cloud = self.run_job()
        _, local = self.run_job("--where", "mac")
        folders = [folder for folder, *_ in claude_worktrees(jobs_by_id(self.space.rows()))]
        self.assertEqual(folders, [Path(local["workdir"]).resolve()])

    def test_where_names_the_machine_and_the_agent(self):
        self.route.side_effect = lambda space, job_class, agent=None, exclude=(): dict(
            action="run", agent=agent or "codex", reasons=[], wait_until=None)
        # The private check also guards a cloud that the caller asked for, and creates nothing.
        with patch.dict(os.environ, {"FAKE_PRIVATE": "false"}):
            for where in ("cloud", "claude-cloud"):
                output, errors = command(self.root, "run", "--repo", self.repo, "--brief", self.brief, "--class", "build",
                                         "--title", "Public", "--agent", "claude", "--where", where)[1:]
                self.assertIn("did not confirm that origin is a private repo", output + errors)
        for agent, where in (("codex", "claude-cloud"), ("claude", "codex-cloud")):
            code, _, errors = command(self.root, "run", "--repo", self.repo, "--brief", self.brief, "--class", "build",
                                      "--title", "Mixed", "--agent", agent, "--where", where)
            self.assertEqual(code, 1)
            self.assertIn(f"--agent {agent} and --where {where}", errors)
        self.assertEqual((self.space.rows(), (self.root / "jobs").exists()), ([], False))
        self.assert_origin_has_only_main()
        # Naming Claude's cloud also names Claude, even from a session that can't start one by itself.
        with patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            _, start = self.run_job("--where", "claude-cloud", "--minutes", 1)
        self.assertEqual((start["agent"], start["where"]), ("claude", "claude-cloud"))
        _, start = self.run_job("--where", "mac")
        self.assertEqual((start["agent"], start["where"]), ("codex", "mac"))

    def test_setup_scripts_travel_in_the_prompt(self):
        change_config(self.root, machines={"setups": [{"marker": "tool.lock", "script": "setup/tool.sh"}]})
        # A repo without the marker needs no script, so a missing one doesn't matter yet.
        _, start = self.run_job()
        self.assertNotIn("Set up this machine", (self.root / "jobs" / start["job"] / "prompt.md").read_text())
        (self.repo / "tool.lock").write_text("1\n")
        self.assertNotIn("setup", self.run_job(title="Uncommitted marker")[0])
        commit(self.repo, "Pin the tool")
        before = self.space.rows()
        output = self.relay("run", "--repo", self.repo, "--brief", self.brief, "--class", "build", "--title", "Broken", code=1)
        self.assertIn(f"{self.root}/setup/tool.sh for tool.lock", output)
        self.assertEqual((self.space.rows(), len(list((self.root / "jobs").iterdir()))), (before, 2))
        script = "#!/bin/sh\n# Prints ``` too.\necho ready > \"$HOME/ready\"\n"
        (self.root / "setup").mkdir()
        (self.root / "setup/tool.sh").write_text(script)
        output, start = self.run_job()
        session = Session(self, output)
        section = session.brief.partition("## Set up this machine")[2].partition("## Relay rules")[0]
        self.assertIn(f"````sh\n{script}````", section)
        self.assertIn("stop and report", section)
        # Jobs on the Mac use the tools that are there.
        _, start = self.run_job("--where", "mac")
        self.assertNotIn("Set up this machine", (self.root / "jobs" / start["job"] / "prompt.md").read_text())


class ReportedTokensTest(unittest.TestCase):
    config = {"claude_token_weights": [1, 1.25, 0.1, 5], "model_multipliers": {"opus": 1, "default": 1}}

    def test_malformed_usage_means_unknown(self):
        for usage in (None, "", "unknown", "[]", "{}", "3", '{"opus": 4}', '{"opus": [1, 2, 3]}', '{"opus": "1234"}',
                      '{"opus": [1, 2, 3, -4]}', '{"opus": [1, 2, 3, 4.5]}', '{"opus": [1, 2, 3, true]}',
                      '{"opus": [1, 2, 3, 1e400]}', '{"opus": [1, 2, 3, ' + "9" * 400 + "]}", "[" * 100000,
                      '{"<synthetic>": [0, 0, 0, 9]}'):
            with self.subTest(usage=str(usage)[:40]):
                self.assertIsNone(claude.reported_tokens(usage, self.config))
        self.assertEqual(claude.reported_tokens('{"opus": [1, 0, 0, 2]}', self.config),
                         dict(input=1, cache_write=0, cache_read=0, output=2, weighted=11))

    def test_the_usage_line_is_found_above_a_signature(self):
        # A report can mention the line, and Claude Code can sign the commit after it.
        report = "Relay-Usage: is documented.\nDone.\n\nRelay-Usage: {}\n\nCo-Authored-By: Claude\n"
        self.assertEqual(claude.take_usage(report),
                         ("Relay-Usage: is documented.\nDone.\n\n\nCo-Authored-By: Claude\n", "{}"))
        self.assertEqual(claude.take_usage("Done."), ("Done.\n", None))


if __name__ == "__main__":
    unittest.main()
