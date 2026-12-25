"""Exercise relay's cloud job lifecycle with a fake Codex and a local bare origin."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from relay import git as g
from relay.common import Workspace
from support import change_config, command, commit, create_repo, relay_space, route_to


FAKE = r"""
# Stand-in for codex exec --cloud. Its fresh clone can see only the bare origin.
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

def git(cwd, *args):
    return subprocess.check_output(["git", "-C", cwd, *args], stderr=subprocess.PIPE, text=True).strip()

def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)

args = sys.argv[1:]
scenario = os.environ["FAKE_SCENARIO"]
assert args[:3] == ["exec", "--cloud", "--json"]
if scenario == "refuse-model" and args[3:5] == ["-m", "test-model"]:
    assert len(args) == 6
    print("error: unexpected argument '-m' found", file=sys.stderr, flush=True)
    sys.exit(2)
assert args[3:-1] == ([] if scenario == "refuse-model" else ["-m", "test-model"])
assert sys.stdin.read() == ""
prompt = args[-1]
branch = re.search(r"git fetch origin (relay/\S+)", prompt)[1]
assert "Change the tracked file." in prompt
assert f"git switch -c {branch} FETCH_HEAD" in prompt
assert f"git push origin HEAD:{branch}" in prompt
assert "create one commit" in prompt
assert "Put the report in your final message" in prompt
assert "do not commit" not in prompt.lower()
assert git(Path.cwd(), "branch", "--show-current") == branch
emit("thread.started", thread_id="cloud-fixture-thread")
if scenario == "fail":
    emit("turn.failed", error={"message": "Cloud job needs approval."})
    sys.exit(9)
if scenario == "stall":
    time.sleep(60)
    raise AssertionError("relay watchdog never fired")
emit("item.completed", item={"type": "agent_message", "text": "Beginning the job."})
with tempfile.TemporaryDirectory() as clone:
    git(clone, "clone", "--quiet", os.environ["FAKE_ORIGIN"], ".")
    git(clone, "config", "user.name", "Cloud Fixture")
    # An address for the temporary commit only.
    git(clone, "config", "user.email", "cloud@" "example.test")
    git(clone, "config", "core.hooksPath", os.devnull)
    git(clone, "config", "commit.gpgsign", "false")
    assert git(clone, "branch", "--show-current") == "main"
    git(clone, "fetch", "origin", branch)
    git(clone, "switch", "-c", branch, "FETCH_HEAD")
    assert git(clone, "rev-parse", "HEAD") == git(Path.cwd(), "rev-parse", "HEAD")
    assert Path(clone, "local-base.txt").is_file()
    Path(clone, "tracked.txt").write_text("Cloud change.\n")
    Path(clone, "large.bin").write_bytes(bytes(1000001))
    git(clone, "add", "-A")
    git(clone, "commit", "-m", "Cloud edits", "-m", f"Relay-Job: {branch.removeprefix('relay/')}")
    if scenario != "no-push":
        git(clone, "push", "origin", f"HEAD:{branch}")
if scenario == "limit":
    emit("turn.failed", error={"message": "You've hit your usage limit."})
    sys.exit(1)
emit("item.completed", item={"type": "agent_message", "text": "Cloud report.\n\nChecks passed."})
emit("item.completed", item={"type": "command_execution", "text": "Ignored as a report."})
emit("turn.completed")
"""


class CloudJobsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = relay_space(self, base)
        self.repo = create_repo(base / "target")
        (self.repo / "tracked.txt").write_text("Original.\n")
        self.remote_main = commit(self.repo, "Shared base")
        self.origin = base / "origin.git"
        g.git(base, "init", "--bare", "-q", "-b", "main", str(self.origin))
        g.git(self.repo, "remote", "add", "origin", str(self.origin))
        g.git(self.repo, "push", "-q", "origin", "main")
        (self.repo / "local-base.txt").write_text("Available only after relay pushes the branch.\n")
        self.base = commit(self.repo, "Unpublished base")
        # Relay may have to override Git defaults that would push extra refs.
        g.git(self.repo, "config", "remote.origin.push", "refs/heads/main:refs/heads/main")
        g.git(self.repo, "config", "push.followTags", "true")
        g.git(self.repo, "tag", "-a", "unpublished", "-m", "Local tag")
        self.brief = base / "brief.md"
        self.brief.write_text("Change the tracked file.\n")
        self.fake = base / "fake-codex"
        self.fake.write_text(f"#!{sys.executable}\n" + FAKE)
        self.fake.chmod(0o755)
        env = patch.dict(os.environ, {"RELAY_CODEX_BIN": str(self.fake), "FAKE_ORIGIN": str(self.origin)})
        env.start()
        self.addCleanup(env.stop)
        route_to(self, "codex")
        self.space = Workspace(self.root)

    def run_job(self, *extra, scenario="", code=0, where="codex-cloud"):
        # Omit the flag when testing a configured default.
        where_flag = ["--where", where] if where else []
        with patch.dict(os.environ, {"FAKE_SCENARIO": scenario}):
            actual, output, errors = command(
                self.root, "run", "--repo", self.repo, "--brief", self.brief, "--class", "backend",
                "--title", "Cloud job", "--model", "test-model", *where_flag, *extra,
            )
        self.assertEqual(actual, code, output + errors)
        return output + errors

    def assert_origin_has_only_main(self):
        self.assertEqual(g.value(self.origin, "for-each-ref", "--format=%(refname) %(objectname)"),
                         f"refs/heads/main {self.remote_main}")

    def test_cloud_run_transports_only_the_job_branch_and_lands(self):
        # Exercise auto's decision using a local transport and a simulated GitHub origin.
        with patch("relay.machines.github_origin", return_value=True), \
                patch("relay.machines.memory_free_percent", return_value=20):
            output = self.run_job("--heavy", "--search", where="auto")
        start, end = self.space.rows()
        job, branch = start["job"], start["branch"]
        self.assertEqual((start["where"], start["cloud_thread"], start["memory_free_percent"]),
                         ("codex-cloud", "cloud-fixture-thread", 20))
        self.assertIn("20% free memory", start["where_reasons"][0])
        self.assertIn("Codex tokens unavailable for cloud jobs", output)
        self.assertEqual((end["status"], end["codex_tokens"]), ("done", None))
        self.assertEqual((end["files_changed"], end["insertions"], end["deletions"]), (2, 1, 1))
        self.assertEqual(end["big_files"], [{"path": "large.bin", "bytes": 1000001}])
        self.assertEqual(g.branch(self.repo), branch)
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD^"), self.base)
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])
        self.assertEqual(g.value(self.origin, "rev-parse", branch), end["commit"])
        self.assertEqual(g.value(self.origin, "rev-parse", "main"), self.remote_main)
        self.assertEqual(g.value(self.origin, "tag", "--list"), "")
        folder = self.root / "jobs" / job
        self.assertEqual((folder / "report.md").read_text(), "Cloud report.\n\nChecks passed.\n")
        self.assertEqual((folder / "last-message.md").read_bytes(), (folder / "report.md").read_bytes())
        self.assertEqual(json.loads((folder / "summary.json").read_bytes())["cloud_thread"], start["cloud_thread"])
        self.assertEqual(command(self.root, "verdict", job, "accepted")[0], 0)
        self.assertEqual(command(self.root, "land", job)[0], 0)
        self.assertEqual((g.branch(self.repo), g.value(self.repo, "rev-parse", "HEAD")), ("main", end["commit"]))
        self.assert_origin_has_only_main()

    def test_cloud_prompt_carries_the_setup_script(self):
        # local-base.txt is in the job's base commit. The other marker is not.
        (self.root / "setup").mkdir()
        (self.root / "setup/tool.sh").write_text("echo ready\n")
        change_config(self.root, machines={"setups": [{"marker": "local-base.txt", "script": "setup/tool.sh"},
                                                      {"marker": "absent.txt", "script": "setup/missing.sh"}]})
        self.run_job()
        start = self.space.rows()[0]
        prompt = (self.root / "jobs" / start["job"] / "prompt.md").read_text()
        self.assertIn("## Set up this machine", prompt)
        self.assertIn("```sh\necho ready\n```\n\n## Relay rules", prompt)
        self.assertEqual([start[key] for key in ("needs_mac", "heavy", "minutes")], [None, False, 10])

    def test_cloud_drop_removes_remote_and_local_worktree_branch(self):
        self.run_job("--mode", "worktree")
        start, _ = self.space.rows()
        job, branch, workdir = start["job"], start["branch"], Path(start["workdir"])
        self.assertEqual(g.branch(workdir), branch)
        self.assertEqual(g.branch(self.repo), "main")
        self.assertEqual(command(self.root, "drop", job)[0], 0)
        self.assertFalse(workdir.exists())
        self.assertEqual(g.value(self.repo, "branch", "--list", branch), "")
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), self.base)
        self.assert_origin_has_only_main()

    def test_drop_keep_branch_preserves_the_local_copy_and_deletes_the_remote(self):
        self.run_job()
        start, end = self.space.rows()
        self.assertEqual(command(self.root, "drop", start["job"], "--keep-branch")[0], 0)
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), end["commit"])
        self.assert_origin_has_only_main()

    def test_cloud_refuses_dirty_checkout_even_in_worktree_mode(self):
        (self.repo / "uncommitted.txt").touch()
        output = self.run_job("--mode", "worktree", code=1)
        self.assertIn("Use --where mac or commit your changes first", output)
        self.assertEqual(self.space.rows(), [])
        self.assertEqual(g.branch(self.repo), "main")
        self.assert_origin_has_only_main()

    def test_nonzero_cloud_exit_records_reason_and_local_rerun_hint(self):
        output = self.run_job(scenario="fail", code=1)
        start, end = self.space.rows()
        self.assertEqual(start["cloud_thread"], "cloud-fixture-thread")
        self.assertEqual((end["status"], end["exit_code"], end["reason"]),
                         ("failed", 9, "Cloud job needs approval."))
        self.assertIn("rerun with --where mac", output)
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual(command(self.root, "drop", start["job"])[0], 0)
        self.assert_origin_has_only_main()

    def test_a_cloud_limit_hands_over_the_commits_it_had_pushed(self):
        decisions = [dict(action="run", agent=agent, reasons=[], wait_until=None) for agent in ("codex", "claude")]
        with patch("relay.jobs.plans.route", side_effect=lambda *args, **kwargs: decisions.pop(0)), \
                patch("relay.jobs.plans.exhausted"):
            output = self.run_job(scenario="limit")
        self.assertNotIn("rerun with --where mac", output)
        old, end, new, drop = self.space.rows()
        self.assertEqual((end["status"], end["limit"], end["commit"]), ("failed", True, None))
        # Relay fetched the partial commit before it deleted the remote branch.
        self.assertEqual((new["agent"], new["where"], new["first_base"]), ("claude", "mac", self.base))
        self.assertEqual((Path(new["workdir"]) / "tracked.txt").read_text(), "Cloud change.\n")
        self.assertEqual((drop["job"], drop["superseded_by"]), (old["job"], new["job"]))
        self.assertEqual((g.branch(self.repo), g.value(self.repo, "rev-parse", "HEAD")), ("main", self.base))
        self.assert_origin_has_only_main()

    def test_cloud_success_without_a_pushed_commit_is_failed(self):
        output = self.run_job(scenario="no-push", code=1)
        start, end = self.space.rows()
        self.assertEqual((end["status"], end["exit_code"], end["commit"]), ("failed", 0, None))
        self.assertIn("pushed no new commit", end["reason"])
        self.assertIn("rerun with --where mac", output)
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), self.base)
        self.assertEqual(g.value(self.origin, "rev-parse", start["branch"]), self.base)

    def test_cloud_retries_with_default_model_after_flag_refusal(self):
        change_config(self.root, machines={"default_where": "codex-cloud"})
        self.run_job(scenario="refuse-model", where=None)
        start, end = self.space.rows()
        self.assertEqual((start["model"], start["cloud_thread"], end["status"]),
                         ("cloud-default", "cloud-fixture-thread", "done"))

    def test_cloud_stalls_use_the_existing_watchdog(self):
        # Six seconds let the stand-in start and print its thread on a busy computer. It then stays silent.
        output = self.run_job("--stall-minutes", 0.1, scenario="stall", code=1)
        start, end = self.space.rows()
        self.assertEqual(start["cloud_thread"], "cloud-fixture-thread")
        self.assertEqual(end["status"], "stalled")
        self.assertLess(end["exit_code"], 0)
        self.assertIn("rerun with --where mac", output)

    def test_cloud_push_and_drop_preserve_an_existing_remote_branch(self):
        # Force a same-name collision at the same commit. It belongs to another job.
        clock = datetime(2026, 12, 17, 12, 36, tzinfo=timezone.utc)
        branch = "relay/20261217-1236-cloud-job"
        g.git(self.repo, "push", "--no-follow-tags", "origin", f"HEAD:{branch}")
        with patch("relay.jobs.now", return_value=clock):
            output = self.run_job(code=1)
        start, end = self.space.rows()
        self.assertEqual((end["status"], end["exit_code"], start["cloud_thread"]), ("failed", None, None))
        self.assertIn("Origin already has", output)
        self.assertEqual(command(self.root, "drop", start["job"])[0], 0)
        self.assertEqual(g.value(self.origin, "rev-parse", branch), self.base)

    def test_cloud_land_can_retry_after_remote_cleanup_failure(self):
        self.run_job()
        start, end = self.space.rows()
        job, branch = start["job"], start["branch"]
        g.git(self.repo, "remote", "set-url", "origin", str(self.origin) + "-missing")
        code, _, error = command(self.root, "land", job)
        self.assertEqual(code, 1)
        self.assertIn("Retry cleanup", error)
        self.assertEqual(g.value(self.repo, "rev-parse", branch), end["commit"])
        self.assertEqual(self.space.rows(), [start, end])
        g.git(self.repo, "remote", "set-url", "origin", str(self.origin))
        self.assertEqual(command(self.root, "land", job)[0], 0)
        self.assert_origin_has_only_main()
