"""Exercise relay job commands and worktree cleanup with temporary Git repositories."""

import errno
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from relay import codex, git as g, jobs
from relay.common import RelayError, Workspace
from support import GIT_EMAIL, change_config, command, commit, create_repo, relay_space, route_to, write_jsonl


FAKE = r"""
# Stand-in for codex exec. It writes artifacts and emits a bounded event stream.
import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["exec", "--json"]
assert args[args.index("-s") + 1] == "workspace-write"
assert "sandbox_workspace_write.network_access=true" in args
assert Path(args[args.index("-C") + 1]) == Path.cwd()
assert args[-1] == "-"
job = Path(args[args.index("--add-dir") + 1])
prompt = sys.stdin.read()
assert "do not commit" in prompt.lower()
assert "GPT - Codex CLI" in prompt
assert str(job / "report.md") in prompt
scenario = os.getenv("FAKE_SCENARIO")
if scenario == "codex-defaults":
    # Workspace sandbox configuration is independent of the user's model settings.
    assert "-m" not in args
    assert all(not arg.startswith("model_reasoning_effort=") for arg in args)
if scenario == "sleep":
    # Leave partial work and a thread ID before telling the test it can signal relay.
    Path("tracked.txt").write_text("partial work\n")
    print('{"type":"thread.started","thread_id":"00000000-0000-0000-0000-000000000000"}', flush=True)
    (job / "fake.pid.tmp").write_text(str(os.getpid()))
    (job / "fake.pid.tmp").replace(job / "fake.pid")
    time.sleep(60)
if scenario == "stall":
    # A separate process in the same group would write after the watchdog deadline.
    subprocess.Popen([sys.executable, "-c", "import time; from pathlib import Path; time.sleep(0.8); Path('orphan').touch()"])
    print('{"type":"turn.started"}', flush=True)
    time.sleep(30)
if scenario == "heartbeat":
    # Keep the process alive past the deadline while emitting only stderr.
    for _ in range(6):
        print("heartbeat", file=sys.stderr, flush=True)
        time.sleep(0.35)
if scenario == "switch":
    subprocess.run(["git", "switch", "main"], check=True)
Path("tracked.txt").write_text("new\nextra\n")
if scenario == "large":
    Path("large.bin").write_bytes(bytes(1000001))
(job / "report.md").write_text("Finished.\n")
Path(args[args.index("-o") + 1]).write_text("Finished.\n")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10,
      "cached_input_tokens": 4, "output_tokens": 7, "reasoning_output_tokens": 2}}))
if scenario == "fail":
    sys.exit(9)
"""


class JobsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = relay_space(self, base)
        self.repo = create_repo(base / "target repo")
        (self.repo / "tracked.txt").write_text("original\n")
        (self.repo / "unrelated.txt").write_text("original\n")
        self.base_sha = commit(self.repo, "Initial checkout")
        self.brief = base / "brief.md"
        self.brief.write_text("Change the tracked file.\n")
        self.fake = base / "fake-codex"
        self.fake.write_text(f"#!{sys.executable}\n" + FAKE)
        self.fake.chmod(0o755)
        env = patch.dict(os.environ, {"RELAY_CODEX_BIN": str(self.fake), "CLAUDE_CODE_SESSION_ID": "claude-one"})
        env.start()
        self.addCleanup(env.stop)
        route_to(self, "codex")

    def relay(self, *args, code=0):
        actual, output, errors = command(self.root, *args)
        self.assertEqual(code, actual, f"{output}\n{errors}")
        return output if code == 0 else output + errors

    def run_job(self, *extra, scenario="", code=0):
        with patch.dict(os.environ, {"FAKE_SCENARIO": scenario}):
            output = self.relay("run", "--repo", self.repo, "--brief", self.brief, "--class", "backend",
                                "--title", "Improve the thing", *extra, code=code)
        self.assertLessEqual(len(output.splitlines()), 15)
        rows = Workspace(self.root).rows()
        if not rows:
            return output
        start, end = rows[-2:]
        self.assertEqual(("start", "end"), (start["event"], end["event"]))
        self.assertEqual(start["job"], end["job"])
        return start, end

    def start_sleeping_job(self):
        # bin/relay uses its own workspace, so pass the fixture root to main. The
        # separate process needs its own fixed route.
        args = ["run", "--repo", str(self.repo), "--brief", str(self.brief), "--class", "backend",
                "--title", "Sleep until signaled", "--mode", "worktree"]
        env = dict(os.environ, FAKE_SCENARIO="sleep", PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        process = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; from relay import plans; from relay.cli import main; "
             "plans.route = lambda *a, **k: dict(action='run', agent='codex', reasons=[], wait_until=None); "
             "sys.exit(main(sys.argv[2:], root=sys.argv[1]))",
             str(self.root), *args],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_sleeping_job, process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rows = Workspace(self.root).rows()
            if rows:
                start = rows[-1]
                folder = self.root / "jobs" / start["job"]
                pid_file = folder / "fake.pid"
                if start["event"] == "start" and pid_file.is_file():
                    return process, start, folder, int(pid_file.read_text())
            if process.poll() is not None:
                self.fail(f"relay exited before Codex was ready: {process.communicate()}")
            time.sleep(0.025)
        self.fail("Fake Codex did not record its pid.")

    def stop_sleeping_job(self, process):
        # SIGKILLing relay leaves Codex alive in a separate group. Always reap
        # the fixture supervisor and stop any remaining fake Codex groups.
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)
        for pid_file in (self.root / "jobs").glob("*/fake.pid"):
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass

    def legacy_start(self):
        # These starts predate supervisor locks, even though they refer to a fixture repo.
        space = Workspace(self.root)
        job = "legacy-job"
        return space.record(
            "start", job, ts="2026-12-12T09:00:00+00:00", repo=str(self.repo), branch=f"relay/{job}",
            original_branch="main", base=self.base_sha, mode="worktree",
            workdir=str(space.path("worktree_root") / job), **{"class": "backend"},
        )

    def test_killed_supervisor_is_reconciled_once_and_recovers_rollout_usage(self):
        process, start, folder, codex_pid = self.start_sleeping_job()
        space = Workspace(self.root)
        job = start["job"]
        path = self.root / "state/running" / f"{job}.lock"
        self.assertEqual(start["pid"], process.pid)
        self.assertIn("boot", start)
        self.assertTrue(path.is_file())
        self.assertIn("running\t", self.relay("status", "--all"))

        # Simulate a hard stop of relay alone. Codex has no completed turn.
        process.kill()
        process.communicate(timeout=10)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        os.kill(codex_pid, 0)
        write_jsonl(space.path("codex_sessions") / "rollout-test-00000000-0000-0000-0000-000000000000.jsonl", [
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
                "input_tokens": 908000, "cached_input_tokens": 4000, "output_tokens": 12,
                "reasoning_output_tokens": 2,
            }}}},
        ])
        stamp = datetime.fromisoformat(start["ts"]).timestamp()
        os.utime(folder / "events.jsonl", (stamp + 10, stamp + 10))
        os.utime(folder / "codex.log", (stamp + 20, stamp + 20))
        self.assertIn("interrupted\t", self.relay("status", "--all"))
        written_start, end = space.rows()
        self.assertEqual(written_start, start)
        self.assertEqual((end["event"], end["status"], end["detected_by"]), ("end", "interrupted", "status"))
        self.assertEqual(end["reason"], f"relay process {process.pid} stopped before Codex finished")
        self.assertEqual((end["exit_code"], end["commit"], end["duration_s"]), (None, None, 20))
        self.assertEqual(end["codex_tokens"], dict(input=908000, cached=4000, output=12, reasoning=2))
        self.assertEqual((end["files_changed"], end["insertions"], end["deletions"], end["big_files"]), (0, 0, 0, []))
        self.assertEqual(g.value(Path(start["workdir"]), "rev-parse", "HEAD"), self.base_sha)
        summary = json.loads((folder / "summary.json").read_bytes())
        self.assertEqual((summary["start_ts"], summary["end_ts"], summary["errors"]),
                         (start["ts"], end["ts"], [end["reason"]]))
        self.assertFalse(path.exists())
        self.assertIn("interrupted\t", self.relay("status", "--all"))
        self.assertEqual(space.rows(), [start, end])

    def test_status_and_close_respect_a_held_supervisor_lock(self):
        space = Workspace(self.root)
        start = self.legacy_start()
        job = start["job"]
        start["pid"] = 12345
        write_jsonl(space.ledger, [start])
        path = self.root / "state/running" / f"{job}.lock"
        path.parent.mkdir(parents=True)
        path.touch()
        # The supervisor and the command each open their own file descriptor.
        with path.open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("running\t", self.relay("status", "--all"))
            self.assertIn("relay is still supervising this job (pid 12345)",
                          self.relay("close", job, "--reason", "Stopped", code=1))
        self.assertEqual(space.rows(), [start])

    def test_legacy_job_stays_running_without_a_later_boot_until_closed(self):
        space = Workspace(self.root)
        start = self.legacy_start()
        job = start["job"]
        self.assertIn("Unknown job missing.", self.relay("close", "missing", "--reason", "Stopped", code=1))
        earlier_boot = datetime.fromisoformat(start["ts"]) - timedelta(seconds=1)
        for boot in (earlier_boot, datetime.fromisoformat(start["ts"]), None):
            with self.subTest(boot=boot), patch("relay.jobs.boot_time", return_value=boot):
                self.assertIn("running\t", self.relay("status", "--all"))
                self.assertEqual(space.rows(), [start])
        self.assertEqual(self.relay("close", job, "--reason", "Relay was stopped"), f"{job}  interrupted\n")
        end = space.rows()[-1]
        self.assertEqual((end["status"], end["reason"], end["detected_by"], end["claude_session"]),
                         ("interrupted", "Relay was stopped", "close", "claude-one"))
        self.assertIsNone(end["duration_s"])
        self.assertEqual(end["codex_tokens"], dict.fromkeys(("input", "cached", "output", "reasoning"), 0))
        self.assertFalse((self.root / "jobs" / job).exists())
        self.assertIn("already ended with status interrupted",
                      self.relay("close", job, "--reason", "Again", code=1))
        self.assertEqual(space.rows(), [start, end])

    def test_legacy_restart_allows_verdict_and_drop_after_manual_git_cleanup(self):
        space = Workspace(self.root)
        start = self.legacy_start()
        job, branch, worktree = start["job"], start["branch"], Path(start["workdir"])
        worktree.parent.mkdir(parents=True)
        g.value(self.repo, "worktree", "add", "-b", branch, str(worktree))
        g.value(self.repo, "worktree", "remove", str(worktree))
        g.value(self.repo, "branch", "-D", branch)

        # A verdict can recover the job itself, without an earlier status call.
        boot = datetime.fromisoformat(start["ts"]) + timedelta(minutes=6, seconds=24)
        with patch("relay.jobs.boot_time", return_value=boot):
            self.assertEqual(self.relay("verdict", job, "redone", "--note", "Restarted from scratch"), f"{job}  redone\n")
        _, end, verdict = space.rows()
        self.assertEqual((end["status"], end["detected_by"]), ("interrupted", "verdict"))
        self.assertEqual(end["reason"], f"this computer restarted at {boot.astimezone():%Y-%m-%d %H:%M} after the job started")
        self.assertEqual((verdict["verdict"], verdict["note"]), ("redone", "Restarted from scratch"))
        self.assertIn(f"Job branch {branch} no longer exists. Use relay drop to record it.",
                      self.relay("land", job, code=1))
        self.assertEqual(self.relay("drop", job), f"{job}  dropped (branch already removed)\n")
        drop = space.rows()[-1]
        self.assertEqual((drop["event"], drop["kept_branch"], drop["already_removed"]), ("drop", False, True))
        self.assertIn("dropped\tredone", self.relay("status", "--all"))

    def test_drop_prunes_a_missing_worktree_before_deleting_the_branch(self):
        start, _ = self.run_job("--mode", "worktree")
        branch_ref = f"refs/heads/{start['branch']}"
        worktree = Path(start["workdir"])
        # Removing the directory directly leaves a fresh Git worktree record.
        shutil.rmtree(worktree)
        self.assertIn(worktree, g.other_checkouts(self.repo, branch_ref))
        self.relay("drop", start["job"])
        self.assertNotIn(worktree, g.other_checkouts(self.repo))
        self.assertEqual(g.git(self.repo, "show-ref", "--verify", "--quiet", branch_ref, check=False).returncode, 1)

    def test_drop_refuses_a_remaining_worktree_when_branch_is_gone(self):
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        g.value(worktree, "switch", "--detach")
        g.value(self.repo, "branch", "-D", start["branch"])
        self.assertIn("The recorded worktree still exists", self.relay("drop", start["job"], code=1))
        self.assertTrue(worktree.is_dir())
        self.assertEqual([row["event"] for row in Workspace(self.root).rows()], ["start", "end"])

    def test_signals_interrupt_supervision_and_keep_the_partial_commit(self):
        for signum, reason in (
            (signal.SIGTERM, "relay received SIGTERM before Codex finished"),
            (signal.SIGHUP, "relay received SIGHUP before Codex finished"),
            (signal.SIGINT, "interrupted with Ctrl-C"),
        ):
            with self.subTest(signal=signum):
                process, start, folder, codex_pid = self.start_sleeping_job()
                process.send_signal(signum)
                output, errors = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 1, errors)
                self.assertIn(f"{start['job']}  interrupted", output)
                end = Workspace(self.root).rows()[-1]
                self.assertEqual((end["event"], end["job"], end["status"], end["reason"]),
                                 ("end", start["job"], "interrupted", reason))
                self.assertEqual(end["commit"], g.value(Path(start["workdir"]), "rev-parse", "HEAD"))
                self.assertEqual(end["files_changed"], 1)
                self.assertFalse((self.root / "state/running" / f"{start['job']}.lock").exists())
                with self.assertRaises(ProcessLookupError):
                    os.killpg(codex_pid, 0)
                (folder / "fake.pid").unlink()

    def test_signal_during_launch_waits_for_the_child_handle_and_restores_handler(self):
        popen = subprocess.Popen
        previous = signal.getsignal(signal.SIGTERM)
        launched = []

        def spawn(command, *args, **kwargs):
            child = popen(command, *args, **kwargs)
            if command[0] == str(self.fake):
                # Deliver the signal after the OS created Codex but before relay
                # has received its handle. Reap the fixture even if this fails.
                self.addCleanup(reap, child)
                handler = signal.getsignal(signal.SIGTERM)
                self.assertTrue(callable(handler))
                handler(signal.SIGTERM, None)
                launched.append(child)
            return child

        def reap(child):
            if child.poll() is None:
                codex.kill_group(child)

        with patch("relay.codex.subprocess.Popen", side_effect=spawn):
            _, end = self.run_job(scenario="sleep", code=1)
        self.assertEqual((end["status"], end["reason"]),
                         ("interrupted", "relay received SIGTERM before Codex finished"))
        self.assertEqual([child.poll() for child in launched], [-signal.SIGKILL])
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_boot_time_parses_supported_platforms_and_handles_errors(self):
        expected = datetime.fromtimestamp(1797056541, timezone.utc)
        with patch("relay.jobs.sys.platform", "darwin"), patch("relay.jobs.subprocess.run") as run:
            run.return_value.stdout = "{ sec = 1797056541, usec = 492187 } Sat Dec 12 11:52:21 2026"
            self.assertEqual(jobs.boot_time(), expected)
            self.assertEqual(run.call_args.args[0], ["sysctl", "-n", "kern.boottime"])
            run.side_effect = OSError
            self.assertIsNone(jobs.boot_time())
        with patch("relay.jobs.sys.platform", "linux"), patch("relay.jobs.Path.read_text") as read:
            read.return_value = "cpu 1 2 3\nbtime 1797056541\nprocesses 4\n"
            self.assertEqual(jobs.boot_time(), expected)
            read.return_value = "malformed"
            self.assertIsNone(jobs.boot_time())
        with patch("relay.jobs.sys.platform", "freebsd"):
            self.assertIsNone(jobs.boot_time())

    def test_auto_in_place_records_artifacts_trailer_and_lands(self):
        # Explicit settings still reach the ledger when the home supplies them.
        (self.root / "config.json").write_text(json.dumps({"model": "fixture-model", "effort": "high"}))
        start, end = self.run_job(scenario="large")
        job, branch = start["job"], start["branch"]
        folder = self.root / "jobs" / job
        self.assertRegex(job, r"^\d{8}-\d{4}-improve-the-thing$")
        self.assertEqual((start["mode"], start["original_branch"], g.branch(self.repo)), ("in-place", "main", branch))
        self.assertEqual((start["class"], start["model"], start["effort"], start["claude_session"]),
                         ("backend", "fixture-model", "high", "claude-one"))
        self.assertEqual(folder.joinpath("brief.md").read_bytes(), self.brief.read_bytes())
        for artifact in ("prompt.md", "report.md", "summary.json", "events.jsonl", "codex.log", "last-message.md"):
            self.assertTrue((folder / artifact).is_file(), artifact)
        self.assertEqual(json.loads((folder / "summary.json").read_bytes())["commit"], end["commit"])
        self.assertEqual(g.value(self.repo, "log", "-1", "--format=%s"), "Improve the thing")
        self.assertEqual(g.value(self.repo, "log", "-1", "--format=%(trailers:key=Relay-Job,valueonly)"), job)
        self.assertEqual(g.value(self.repo, "log", "-1", "--format=%an <%ae>"), f"Relay Fixture <{GIT_EMAIL}>")
        self.assertEqual(end["status"], "done")
        self.assertEqual(end["exit_code"], 0)
        self.assertEqual((end["files_changed"], end["insertions"], end["deletions"]), (2, 2, 1))
        self.assertEqual(end["big_files"], [{"path": "large.bin", "bytes": 1000001}])
        self.assertEqual(end["codex_tokens"], dict(input=10, cached=4, output=7, reasoning=2))

        self.relay("verdict", job, "accepted", "--note", "Reviewed")
        self.relay("land", job)
        self.assertEqual(g.branch(self.repo), "main")
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])
        self.assertFalse(g.other_checkouts(self.repo, f"refs/heads/{branch}"))
        self.assertNotEqual(g.git(self.repo, "show-ref", "--verify", f"refs/heads/{branch}", check=False).returncode, 0)
        rows = Workspace(self.root).rows()
        self.assertEqual([row["event"] for row in rows], ["start", "end", "verdict", "land"])
        self.assertEqual((rows[2]["note"], rows[2]["claude_session"]), ("Reviewed", "claude-one"))
        self.assertIn("landed\taccepted", self.relay("status", "--all"))

    def test_package_defaults_run_in_a_separate_data_home(self):
        home = self.root.parent / "data"
        with patch.dict(os.environ, RELAY_HOME=str(home), FAKE_SCENARIO="codex-defaults",
                        DO_NOT_TRACK="0", RELAY_NO_PING="0"):
            output = self.relay("run", "--repo", self.repo, "--brief", self.brief, "--class", "backend",
                                "--title", "Default settings", "--mode", "worktree")
            start, end = Workspace(self.root).rows()
        self.assertEqual((start["model"], start["effort"], end["status"]), (None, None, "done"))
        self.assertIn('Ask the user once: "Relay Machine counts anonymous weekly use', output)
        self.assertTrue(Path(start["workdir"]).is_relative_to(home / "worktrees"))
        self.assertTrue((home / "jobs" / start["job"] / "summary.json").is_file())
        self.assertFalse((self.root / "ledger.jsonl").exists())

    def test_auto_worktree_preserves_staged_and_unstaged_nonoverlap(self):
        unrelated = self.repo / "unrelated.txt"
        unrelated.write_text("staged\n")
        g.value(self.repo, "add", "unrelated.txt")
        unrelated.write_text("working\n")
        start, end = self.run_job()
        worktree = Path(start["workdir"])
        self.assertEqual(start["mode"], "worktree")
        self.assertTrue(worktree.is_dir())
        self.assertEqual(g.branch(self.repo), "main")
        self.assertEqual((self.repo / "tracked.txt").read_text(), "original\n")
        self.relay("land", start["job"])
        self.assertFalse(worktree.exists())
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])
        self.assertEqual((unrelated.read_text(), g.value(self.repo, "show", ":unrelated.txt")), ("working\n", "staged"))

    def test_land_conflict_leaves_refs_checkout_and_worktree_intact(self):
        start, end = self.run_job("--mode", "worktree")
        cache = Path(start["workdir"]) / "test.pyc"
        cache.touch()
        path = self.repo / "tracked.txt"
        path.write_text("conflicting target\n")
        before = commit(self.repo, "Conflicting change")
        self.assertIn("Merge conflicts", self.relay("land", start["job"], code=1))
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), end["commit"])
        self.assertTrue(Path(start["workdir"]).is_dir())
        self.assertTrue(cache.is_file())
        self.assertEqual(path.read_text(), "conflicting target\n")
        self.assertFalse(g.dirty_paths(self.repo))
        g.git_idle(self.repo)

    def test_diverged_land_merges_with_two_parents_and_preserves_index(self):
        start, end = self.run_job("--mode", "worktree")
        (self.repo / "new-main.txt").write_text("branch moved\n")
        before = commit(self.repo, "Advance target")
        (self.repo / "unrelated.txt").write_text("staged\n")
        g.value(self.repo, "add", "unrelated.txt")
        self.relay("land", start["job"])
        self.assertEqual(g.value(self.repo, "show", "-s", "--format=%P").split(), [before, end["commit"]])
        self.assertEqual(g.value(self.repo, "show", ":unrelated.txt"), "staged")

    def test_land_refuses_uncommitted_overlap_and_drop_keeps_branch(self):
        path = self.repo / "tracked.txt"
        path.write_text("work in progress\n")
        start, end = self.run_job()
        self.assertIn("overlap", self.relay("land", start["job"], code=1))
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual(path.read_text(), "work in progress\n")
        self.relay("drop", start["job"], "--keep-branch")
        self.assertFalse(Path(start["workdir"]).exists())
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), end["commit"])
        self.assertEqual(path.read_text(), "work in progress\n")
        self.assertIn("dropped", self.relay("status"))
        self.assertIn("already been", self.relay("land", start["job"], code=1))

    def test_drop_refuses_dirty_job_worktree_and_can_retry(self):
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        draft = worktree / "draft.txt"
        draft.write_text("Keep this\n")
        self.assertIn("uncommitted", self.relay("drop", start["job"], code=1))
        self.assertIn("uncommitted", self.relay("land", start["job"], code=1))
        self.assertEqual(draft.read_text(), "Keep this\n")
        draft.unlink()
        self.relay("drop", start["job"])
        self.assertFalse(worktree.exists())
        self.assertNotEqual(g.git(self.repo, "show-ref", "--verify", f"refs/heads/{start['branch']}", check=False).returncode, 0)

    def test_land_cleans_disposables_even_without_git_ignores(self):
        start, end = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        # Include brackets so cleanup must use literal pathspecs, and an
        # ignored parent name is unnecessary for any entry in this list.
        paths = ("test[1]/__pycache__/module", "other/module.pyc", ".pytest_cache/data",
                 ".mypy_cache/data", ".ruff_cache/data", "other/.DS_Store")
        for name in paths:
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        source_cache = self.repo / "module.pyc"
        source_cache.write_text("user checkout")
        self.relay("land", start["job"])
        self.assertEqual(source_cache.read_text(), "user checkout")
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])
        self.assertFalse(worktree.exists())

    def test_drop_cleans_disposables_that_git_ignores(self):
        dirs = ("build", "dist", "module.egg-info", "node_modules", ".venv", "venv", "target",
                ".next", ".turbo", "coverage", ".tox", ".gradle")
        # Git collapses this ignored parent in --ignored=matching output.
        (self.repo / ".gitignore").write_text("generated/\n")
        commit(self.repo, "Ignore generated artifacts")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        for name in dirs:
            directory = worktree / "generated" / name
            directory.mkdir(parents=True)
            (directory / "output").touch()
        (worktree / "generated/.coverage").touch()
        self.relay("drop", start["job"])
        self.assertFalse(worktree.exists())

    def test_cleanup_refuses_ignored_data_and_unignored_build_output(self):
        (self.repo / ".gitignore").write_text("secret/\n")
        before = commit(self.repo, "Ignore secrets")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        for name in ("build/output", "secret/.env", "secret/data.csv", "z1", "z2", "z3", "module.pyc"):
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        for action in ("land", "drop"):
            with self.subTest(action=action):
                output = self.relay(action, start["job"], code=1)
                for name in ("build/output", "secret/.env", "secret/data.csv", "z1", "z2"):
                    self.assertIn(name, output)
                self.assertNotIn("z3", output)
                self.assertIn("Commit them on the job branch, move them, or delete them, then run this again.", output)
                self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), before)
                self.assertTrue((worktree / "module.pyc").exists())

    def test_cleanup_unlinks_a_disposable_symlink(self):
        (self.repo / ".gitignore").write_text("build\n")
        commit(self.repo, "Ignore build output")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        for name in ("__pycache__", "build"):
            (worktree / name).symlink_to(self.repo, target_is_directory=True)
        (worktree / "dangling.pyc").symlink_to(self.repo / "missing")
        self.relay("drop", start["job"])
        self.assertFalse(worktree.exists())
        self.assertEqual((self.repo / "tracked.txt").read_text(), "original\n")

    def test_cleanup_refuses_a_changed_tracked_file_in_build(self):
        (self.repo / "build").mkdir()
        (self.repo / "build/tracked.txt").write_text("original\n")
        commit(self.repo, "Track a file in build")
        (self.repo / ".gitignore").write_text("build/\n")
        commit(self.repo, "Ignore other build output")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        tracked = worktree / "build/tracked.txt"
        tracked.write_text("work in progress\n")
        (worktree / "build/output").touch()
        self.assertIn("build/tracked.txt", self.relay("land", start["job"], code=1))
        self.assertEqual(tracked.read_text(), "work in progress\n")
        self.assertTrue((worktree / "build/output").is_file())
        g.git(worktree, "restore", "build/tracked.txt")
        self.relay("land", start["job"])
        self.assertEqual((self.repo / "build/tracked.txt").read_text(), "original\n")

    def test_cleanup_keeps_an_unchanged_tracked_file_until_git_removes_the_worktree(self):
        (self.repo / "build").mkdir()
        (self.repo / "build/tracked.txt").write_text("original\n")
        (self.repo / ".gitignore").write_text("build/*.tmp\n")
        commit(self.repo, "Track an input and ignore outputs in build")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        output = worktree / "build/generated.tmp"
        output.touch()
        git = g.git

        def check_removal(repo, *args, **kwargs):
            # Inspect the worktree after disposable cleanup and before Git removes it.
            if repo == self.repo and args[:2] == ("worktree", "remove"):
                self.assertFalse(output.exists())
                self.assertEqual((worktree / "build/tracked.txt").read_text(), "original\n")
            return git(repo, *args, **kwargs)

        with patch("relay.git.git", side_effect=check_removal):
            self.relay("land", start["job"])
        self.assertFalse(worktree.exists())

    def test_cleanup_refuses_an_embedded_repository_inside_a_disposable_folder(self):
        (self.repo / ".gitignore").write_text("node_modules/\n")
        commit(self.repo, "Ignore dependencies")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        embedded = create_repo(worktree / "node_modules" / "project")
        (embedded / "data.pyc").write_text("repository data\n")
        committed = commit(embedded, "Keep repository data")
        # Even with a disposable outer name, Git must skip the repository.
        self.assertIn("node_modules/project/", self.relay("drop", start["job"], code=1))
        self.assertEqual(g.value(embedded, "rev-parse", "HEAD"), committed)
        self.assertEqual((embedded / "data.pyc").read_text(), "repository data\n")
        self.assertEqual(Workspace(self.root).rows()[-1]["event"], "end")

    def test_cleanup_leaves_ignored_dependencies_when_an_ignored_env_file_blocks_drop(self):
        (self.repo / ".gitignore").write_text("node_modules/\n.env\n")
        commit(self.repo, "Ignore dependencies and local settings")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        (worktree / "node_modules").mkdir()
        dependency = worktree / "node_modules" / "dependency"
        dependency.touch()
        secret = worktree / ".env"
        secret.write_text("setting=value\n")
        self.assertIn(".env", self.relay("drop", start["job"], code=1))
        self.assertEqual(secret.read_text(), "setting=value\n")
        self.assertTrue(dependency.exists())

    def test_cleanup_uses_one_literal_path_for_nested_dependencies(self):
        package = ':package [1] "quoted"\nname'
        (self.repo / ".gitignore").write_text("node_modules/\n")
        commit(self.repo, "Ignore dependencies at every level")
        root = self.repo / "packages" / package / "node_modules"
        root.mkdir(parents=True)
        (root / 'dep [2] "quoted"\nentry').touch()
        cache = root.parent / 'module [3] "quoted"\nname.pyc'
        cache.touch()
        scan = os.scandir

        def check_scan(path):
            # Relay should select this directory without listing its children.
            self.assertNotEqual(Path(path), root)
            return scan(path)

        config = Workspace(self.root).config
        with patch("relay.git.os.scandir", side_effect=check_scan):
            self.assertCountEqual(g.worktree_disposables(self.repo, config),
                                  [str(root.relative_to(self.repo)) + "/", str(cache.relative_to(self.repo))])
            g.clean_disposables(self.repo, config)
        self.assertFalse(root.exists())
        self.assertFalse(cache.exists())

    def test_cleanup_takes_an_untracked_folder_on_the_first_list_as_one_item(self):
        # No ignore rule covers this cache, and its parent holds nothing else.
        cache = self.repo / "source" / "__pycache__"
        cache.mkdir(parents=True)
        for name in ("one.pyc", "two.pyc"):
            (cache / name).touch()
        config = Workspace(self.root).config
        self.assertEqual(g.worktree_disposables(self.repo, config), ["source/__pycache__/"])
        g.clean_disposables(self.repo, config)
        self.assertFalse(cache.exists())

    def test_cleanup_refuses_a_file_that_an_ignore_rule_keeps_in_a_disposable_folder(self):
        # Neither pair of rules covers build/ itself, so the folder can't go whole.
        # The second pair arrives inside the folder, as some tools write it.
        config = Workspace(self.root).config
        for number, (ignore, rules) in enumerate(((".gitignore", "build/*\n!build/keep\n"),
                                                  ("build/.gitignore", "*\n!keep\n"))):
            with self.subTest(ignore=ignore):
                repo = create_repo(self.root.parent / f"repo {number}")
                output, keep = repo / "build/output", repo / "build/keep"
                output.parent.mkdir()
                for path in (output, keep):
                    path.write_text("data\n")
                (repo / ignore).write_text(rules)
                g.git(repo, "add", ".gitignore", check=False)
                g.git(repo, "commit", "--allow-empty", "-m", "Ignore all build output but one file")
                with self.assertRaisesRegex(RelayError, "'build/keep'"):
                    g.clean_disposables(repo, config)
                self.assertTrue(output.exists())
                keep.unlink()
                g.clean_disposables(repo, config)
                self.assertFalse(output.exists())

    def test_cleanup_refuses_a_draft_in_a_submodule_before_removing_anything(self):
        submodule = create_repo(self.repo / "library")
        (submodule / "source.txt").write_text("original\n")
        commit(submodule, "Library")
        # Adding a repository to the index makes it a submodule for Git's status.
        commit(self.repo, "Add the library")
        (submodule / "draft.txt").touch()
        cache = self.repo / "module.pyc"
        cache.touch()
        with self.assertRaisesRegex(RelayError, "'library'"):
            g.clean_disposables(self.repo, Workspace(self.root).config)
        self.assertTrue(cache.exists())

    def test_cleanup_ignores_a_named_pipe_as_git_does(self):
        (self.repo / ".gitignore").write_text("tmp/\n")
        commit(self.repo, "Ignore temporary files")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        cache = worktree / "tmp" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.pyc").touch()
        os.mkfifo(worktree / "tmp" / "server.pipe")
        self.relay("drop", start["job"])
        self.assertFalse(worktree.exists())

    def test_cleanup_preserves_non_utf8_path_bytes(self):
        raw = b"cache-\xff.pyc"
        name = os.fsdecode(raw)
        path = self.repo / name
        try:
            path.touch()
        except OSError as error:
            if sys.platform != "darwin" or error.errno not in (errno.EPERM, errno.EILSEQ, errno.EINVAL):
                raise
            # Some macOS filesystems reject this name. Supply the raw Git
            # record in that case and check the clean argument round-trips.
            git, records = g.git, [b"?? " + raw + b"\0", b""]

            def raw_path(repo, *args, **kwargs):
                if "status" in args:
                    # The second status follows the cleanup and finds nothing.
                    return subprocess.CompletedProcess(args, 0, records.pop(0), b"")
                if args[:2] == ("--literal-pathspecs", "clean"):
                    self.assertEqual(os.fsencode(args[-1]), raw)
                    return subprocess.CompletedProcess(args, 0, b"", b"")
                return git(repo, *args, **kwargs)

            with patch("relay.git.git", side_effect=raw_path):
                g.clean_disposables(self.repo, Workspace(self.root).config)
            self.assertEqual(records, [])
        else:
            g.clean_disposables(self.repo, Workspace(self.root).config)
            self.assertFalse(path.exists())

    def test_cleanup_refuses_ignored_files_written_during_cleanup(self):
        (self.repo / ".gitignore").write_text("node_modules/\n")
        commit(self.repo, "Ignore dependencies")
        (self.repo / "module.pyc").touch()
        late = self.repo / "node_modules" / "new-dependency"
        git = g.git

        def write_after_clean(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if args[:2] == ("--literal-pathspecs", "clean"):
                # An agent wrote more files after Git completed a cleanup batch.
                late.parent.mkdir()
                late.touch()
            return result

        with patch("relay.git.git", side_effect=write_after_clean):
            with self.assertRaisesRegex(RelayError, "node_modules/"):
                g.clean_disposables(self.repo, Workspace(self.root).config)
        self.assertTrue(late.exists())

    def test_land_can_retry_after_a_partial_cleanup(self):
        start, end = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        for name in ("first.pyc", "second.pyc"):
            (worktree / name).touch()
        git = g.git

        def interrupted(repo, *args, **kwargs):
            # Simulate a failure after Git removed the first path in a batch.
            if repo == worktree and args[:2] == ("--literal-pathspecs", "clean"):
                git(repo, *args[:4], "first.pyc")
                raise OSError("cleanup interrupted")
            return git(repo, *args, **kwargs)

        with patch("relay.git.git", side_effect=interrupted):
            self.assertIn("cleanup interrupted", self.relay("land", start["job"], code=1))
        self.assertFalse((worktree / "first.pyc").exists())
        self.assertTrue((worktree / "second.pyc").exists())
        self.assertEqual(Workspace(self.root).rows()[-1]["event"], "end")
        self.relay("land", start["job"])
        self.assertFalse(worktree.exists())
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])

    def test_drop_switches_back_for_in_place(self):
        start, _ = self.run_job("--mode", "in-place")
        (self.repo / "tracked.txt").write_text("uncommitted\n")
        self.assertIn("overlap", self.relay("drop", start["job"], code=1))
        self.assertEqual(g.branch(self.repo), start["branch"])
        g.value(self.repo, "restore", "tracked.txt")
        self.relay("drop", start["job"])
        self.assertEqual(g.branch(self.repo), "main")
        self.assertEqual((self.repo / "tracked.txt").read_text(), "original\n")
        self.assertNotEqual(g.git(self.repo, "show-ref", "--verify", f"refs/heads/{start['branch']}", check=False).returncode, 0)

    def test_explicit_in_place_refuses_dirty_and_worktree_refuses_low_disk(self):
        (self.repo / "tracked.txt").write_text("dirty\n")
        self.assertIn("clean checkout", self.run_job("--mode", "in-place", code=1))
        change_config(self.root, min_free_gb=10**9)
        self.assertIn("GB free", self.run_job("--mode", "worktree", code=1))
        self.assertEqual(g.branch(self.repo), "main")
        self.assertEqual((self.repo / "tracked.txt").read_text(), "dirty\n")
        self.assertEqual(Workspace(self.root).rows(), [])

    def test_stall_kills_entire_process_group(self):
        _, end = self.run_job("--stall-minutes", "0.005", scenario="stall", code=1)
        self.assertEqual((end["status"], end["exit_code"], end["commit"]), ("stalled", -9, None))
        self.assertLess(end["duration_s"], 2)
        time.sleep(0.85)
        self.assertFalse((self.repo / "orphan").exists())

    def test_stderr_activity_prevents_false_stall(self):
        _, end = self.run_job("--stall-minutes", "0.025", scenario="heartbeat")
        self.assertEqual(end["status"], "done")
        self.assertGreater(end["duration_s"], 1.5)

    def test_failed_process_commits_partial_work_and_wrong_branch_is_refused(self):
        start, end = self.run_job(scenario="fail", code=1)
        self.assertEqual((end["status"], end["exit_code"]), ("failed", 9))
        self.assertTrue(end["commit"])
        self.relay("drop", start["job"])
        _, end = self.run_job(scenario="switch", code=1)
        self.assertEqual(end["status"], "failed")
        self.assertIsNone(end["commit"])
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), self.base_sha)
        self.assertEqual((self.repo / "tracked.txt").read_text(), "new\nextra\n")

    def test_same_repo_lock_and_duplicate_job_ids(self):
        # Relay serializes work in a repo, and a reused title keeps a new ID
        # even if someone moves the old artifacts out of the jobs directory.
        with Workspace(self.root).repo_lock(g.common_dir(self.repo)):
            self.assertIn("Another relay command", self.run_job(code=1))
        fixed = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
        with patch("relay.jobs.now", return_value=fixed):
            first, _ = self.run_job()
            self.relay("drop", first["job"])
            folder = self.root / "jobs" / first["job"]
            folder.rename(self.root / "archived-job")
            second, _ = self.run_job()
        self.assertEqual(second["job"], first["job"] + "-2")

    def test_a_job_runs_after_a_keep(self):
        # A keep row has no job id. It stopped every later run until 2026-12-11.
        self.relay("keep", "--reason", "small", "--lines", "45", "--note", "One queue script")
        self.run_job()

    def test_land_refuses_ignored_file_that_the_job_adds(self):
        # Git normally overwrites ignored files during checkout. Relay must
        # detect that collision before touching the user's copy.
        (self.repo / ".gitignore").write_text("large.bin\n")
        commit(self.repo, "Ignore built output")
        start, _ = self.run_job("--mode", "worktree")
        worktree = Path(start["workdir"])
        kept = self.repo / "large.bin"
        kept.write_bytes(b"user output")
        (worktree / "large.bin").write_bytes(b"job output")
        g.value(worktree, "add", "-f", "large.bin")
        commit(worktree, "Track this file")
        self.assertIn("overlap", self.relay("land", start["job"], code=1))
        self.assertEqual(kept.read_bytes(), b"user output")
        self.assertTrue(worktree.is_dir())
