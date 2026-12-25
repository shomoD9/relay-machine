"""Test relay's placement and remote commands without contacting GitHub."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from relay import git as g, machines
from relay.common import RelayError
from support import change_config, command, create_repo, relay_space


class MachinesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = relay_space(self, base, machines={"short_job_minutes": 3, "mac_min_free_percent": 30})
        self.repo = create_repo(base / "target")

    def where(self, *args):
        code, output, errors = command(self.root, "where", "--repo", self.repo, "--json", *args)
        self.assertEqual((code, errors), (0, ""))
        decision = json.loads(output)
        self.assertEqual([line.split(":")[0] for line in decision["where_reasons"]], ["mac", "codex-cloud", "claude-cloud"])
        return decision

    def test_needs_mac_precedes_missing_origin_and_memory(self):
        with patch("relay.machines.memory_free_percent") as memory:
            decision = self.where("--needs-mac", "system: Xcode builds the app", "--heavy", "--minutes", 1)
        self.assertEqual(decision["where"], "mac")
        self.assertIn("system: Xcode builds the app", decision["where_reasons"][0])
        self.assertNotIn("ask the user", " ".join(decision["where_reasons"]))
        self.assertIsNone(decision["memory_free_percent"])
        memory.assert_not_called()

    def test_no_github_origin_precedes_short_job_and_prints_ask(self):
        code, output, errors = command(self.root, "where", "--repo", self.repo, "--minutes", 1)
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output.splitlines()[0], "mac")
        self.assertEqual(len(output.splitlines()), 4)
        self.assertIn(f"ask the user: create a private GitHub repo? (relay remote --repo {self.repo} --create)", output)
        g.git(self.repo, "remote", "add", "origin", "https://github.com.example.test/owner/target")
        self.assertEqual(self.where()["where"], "mac")

    def test_short_job_boundary_precedes_heavy_rule(self):
        host = "github.com"
        g.git(self.repo, "remote", "add", "origin", f"git@{host}:owner/target.git")
        with patch("relay.machines.memory_free_percent") as memory:
            decision = self.where("--heavy", "--minutes", 3)
        self.assertEqual(decision["where"], "mac")
        self.assertIn("startup and merge", decision["where_reasons"][1])
        self.assertIsNone(decision["memory_free_percent"])
        memory.assert_not_called()
        self.assertEqual(self.where("--minutes", 3.1)["where"], "codex-cloud")

    def test_heavy_jobs_record_low_available_and_failed_readings(self):
        host = "github.com"
        g.git(self.repo, "remote", "add", "origin", f"ssh://git@{host}/owner/target.git")
        # Check the reason below, at, and above the threshold and after a failed reading.
        cases = (
            (29, "mac: skipped to keep the Mac free (29% free memory, minimum 30%)"),
            (30, "mac: has room (30% free memory); skipped because the cloud is preferred by default"),
            (37, "mac: has room (37% free memory); skipped because the cloud is preferred by default"),
            (None, "mac: skipped because memory_pressure -Q failed. Relay treated free memory as low"),
        )
        for free, reason in cases:
            with self.subTest(free=free), patch("relay.machines.memory_free_percent", return_value=free), patch(
                    "relay.machines.sys.platform", "darwin"):
                decision = self.where("--heavy")
                self.assertEqual(decision["where"], "codex-cloud")
                self.assertEqual(decision["memory_free_percent"], free)
                self.assertEqual(decision["where_reasons"][0], reason)

    def test_light_job_defaults_to_cloud_without_reading_memory(self):
        g.git(self.repo, "remote", "add", "origin", "https://github.com/owner/target.git")
        with patch("relay.machines.memory_free_percent") as memory:
            decision = self.where()
        self.assertEqual(decision["where"], "codex-cloud")
        self.assertEqual(decision["where_reasons"][0], "mac: skipped because the cloud is preferred by default")
        self.assertIn("default preference", decision["where_reasons"][1])
        self.assertIsNone(decision["memory_free_percent"])
        memory.assert_not_called()

    def claude(self, *args, private="true", entrypoint="claude-desktop"):
        # Ask for a Claude job's machine. `private` is what gh prints, or the error it raises.
        real_run, self.gh_calls = subprocess.run, []

        def run(argv, **kwargs):
            if argv[0] != "gh":
                return real_run(argv, **kwargs)
            self.gh_calls.append((argv, kwargs["timeout"]))
            if isinstance(private, Exception):
                raise private
            return subprocess.CompletedProcess(argv, 1 if private.startswith("HTTP") else 0, private, "")

        with patch("relay.machines.subprocess.run", side_effect=run), \
                patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": entrypoint}):
            decision = self.where("--agent", "claude", *args)
        self.assertEqual(decision["where_reasons"][1], "codex-cloud: skipped because the job is Claude's")
        return decision

    def test_claude_jobs_go_to_their_own_cloud_when_origin_is_private(self):
        for url in ("https://github.com/owner/target.git", "git@" "github.com:owner/target", "ssh://git@" "github.com/owner/target/"):
            with self.subTest(url=url):
                g.git(self.repo, "config", "remote.origin.url", url)
                decision = self.claude(private="true\n")
                self.assertEqual((decision["where"], decision["where_reasons"][2]),
                                 ("claude-cloud", "claude-cloud: selected by the default preference for cloud"))
                self.assertEqual(self.gh_calls, [(["gh", "api", "repos/owner/target", "--jq", ".private"], 10)])
        self.assertEqual(self.where()["where_reasons"][2], "claude-cloud: skipped because the job is Codex's")
        with patch("relay.machines.memory_free_percent", return_value=20):
            decision = self.claude("--heavy")
        self.assertEqual((decision["where"], decision["memory_free_percent"]), ("claude-cloud", 20))
        self.assertIn("20% free memory, minimum 30%", decision["where_reasons"][0])

    def test_claude_jobs_stay_on_the_mac_unless_gh_confirms_a_private_repo(self):
        g.git(self.repo, "remote", "add", "origin", "https://github.com/owner/target.git")
        for answer in ("false\n", "", "null\n", "true true\n", "HTTP 404", FileNotFoundError("gh"),
                       subprocess.TimeoutExpired("gh", 10)):
            with self.subTest(answer=str(answer)):
                decision = self.claude(private=answer)
                self.assertEqual((decision["where"], len(self.gh_calls)), ("mac", 1))
                self.assertIn("did not confirm that origin is a private repo", decision["where_reasons"][0])
        # The branches go where Git pushes, so the answer has to be about that repo.
        g.git(self.repo, "config", "remote.origin.pushurl", "https://github.com/owner/public.git")
        self.assertEqual((self.claude()["where"], self.gh_calls), ("mac", []))

    def test_claude_checks_run_after_the_shared_rules_and_before_gh(self):
        # No origin, a need for the Mac and a short job come first, in that order.
        self.assertIn("no GitHub origin", self.claude("--minutes", 1)["where_reasons"][0])
        self.assertIn("required by the job", self.claude("--needs-mac", "device: Simulator")["where_reasons"][0])
        g.git(self.repo, "remote", "add", "origin", "https://github.com/owner/target.git")
        self.assertIn("1-minute job", self.claude("--minutes", 1)["where_reasons"][0])
        for setting, entrypoint, target in (("auto", "cli", "mac"), ("auto", "", "mac"), ("off", "claude-desktop", "mac"),
                                            ("on", "cli", "claude-cloud"), ("auto", "claude-desktop", "claude-cloud")):
            with self.subTest(setting=setting, entrypoint=entrypoint):
                change_config(self.root, machines={"claude_cloud": setting})
                decision = self.claude(entrypoint=entrypoint)
                self.assertEqual((decision["where"], len(self.gh_calls)), (target, int(target != "mac")))
                if target == "mac":
                    self.assertIn("can't start a Claude cloud session", decision["where_reasons"][0])
        change_config(self.root, machines={"claude_cloud": "yes"})
        code, _, errors = command(self.root, "where", "--repo", self.repo, "--agent", "claude")
        self.assertEqual((code, errors), (1, "relay: Unknown machines.claude_cloud: yes\n"))

    def test_a_named_cloud_belongs_to_one_agent(self):
        args = SimpleNamespace(needs_mac=None, heavy=False, minutes=1)
        for agent, cloud in machines.CLOUDS.items():
            self.assertEqual(machines.agent_for(cloud, "auto"), agent)
            self.assertEqual(machines.agent_for("cloud", agent), agent)
            with patch("relay.machines.private_origin", return_value=True):
                self.assertEqual(machines.placement(self.repo, args, {}, "cloud", agent)["where"], cloud)
        self.assertEqual(machines.agent_for("cloud", "auto"), "auto")
        with self.assertRaisesRegex(RelayError, "--agent codex and --where claude-cloud"):
            machines.agent_for("claude-cloud", "codex")
        with self.assertRaisesRegex(RelayError, "Unknown machines.default_where: moon"):
            machines.placement(self.repo, args, {}, "moon")

    def test_needs_mac_takes_a_kind_and_a_detail(self):
        for kind in ("system", "files", "sign-in", "device", "speed"):
            decision = self.where("--needs-mac", f" {kind} :  opens ~/a: b\n and c ")
            self.assertEqual(decision["where_reasons"][0], f"mac: required by the job ({kind}: opens ~/a: b and c)")
        for value in ("Blood exists only on this Mac", "system", "files:", "files:  ", ": detail", "", "gpu: renders", "System: x"):
            with self.subTest(value=value), self.assertRaises(SystemExit) as stopped:
                command(self.root, "where", "--repo", self.repo, "--needs-mac", value)
            self.assertEqual(stopped.exception.code, 2)

    def test_a_refused_need_explains_the_kinds(self):
        result = subprocess.run([sys.executable, "-c", "from relay.cli import main; main()", "where", "--repo", str(self.repo),
                                 "--needs-mac", "Blood is only here"], cwd=Path(__file__).resolve().parents[1],
                                env=dict(os.environ, RELAY_HOME=str(self.root)), capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        for kind, meaning in machines.NEEDS.items():
            self.assertRegex(result.stderr, f"(?m)^  {kind} +{meaning[:20]}")
        self.assertTrue(result.stderr.endswith(
            "A language, compiler or package is not a reason by itself. "
            "If it has a Linux build, add it to machines.setups.\n"), result.stderr)

    def test_memory_reader_uses_the_last_line_and_handles_failure(self):
        with patch("relay.machines.sys.platform", "darwin"), patch("relay.machines.subprocess.run") as run:
            run.return_value.stdout = "The system has 8589934592 bytes.\nSystem-wide memory free percentage: 33%\n"
            self.assertEqual(machines.memory_free_percent(), 33)
            self.assertEqual(run.call_args.args[0], ["memory_pressure", "-Q"])
            for output in ("", "unexpected output", "System-wide memory free percentage: 101%"):
                run.return_value.stdout = output
                self.assertIsNone(machines.memory_free_percent())
            run.side_effect = subprocess.TimeoutExpired("memory_pressure", 5)
            self.assertIsNone(machines.memory_free_percent())

    def test_linux_memory_uses_available_instead_of_free(self):
        # The kernel reports a reclaimable total separately from unused pages.
        meminfo = self.root / "meminfo"
        with patch("relay.machines.sys.platform", "linux"), patch.object(machines, "MEMINFO", meminfo):
            self.assertIsNone(machines.memory_free_percent())
            meminfo.write_text("MemTotal: 8000 kB\nMemFree: 1300 kB\nMemAvailable: 2500 kB\n")
            self.assertEqual(machines.memory_free_percent(), 31.25)
            meminfo.write_text("MemTotal: 0 kB\nMemAvailable: 2500 kB\n")
            self.assertIsNone(machines.memory_free_percent())
        with patch("relay.machines.sys.platform", "other"):
            self.assertIsNone(machines.memory_free_percent())

    def test_remote_checks_and_creates_only_without_an_origin(self):
        code, output, _ = command(self.root, "remote", "--repo", self.repo)
        self.assertEqual((code, output), (0, "No GitHub origin is configured.\n"))
        real_run = subprocess.run
        gh_calls = []

        def run(argv, **kwargs):
            # Capture just the GitHub CLI call. Git still uses the fixture repo.
            if argv[0] == "gh":
                gh_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, "fixture-owner\n" if argv[1] == "api" else "", "")
            return real_run(argv, **kwargs)

        with patch("relay.machines.subprocess.run", side_effect=run):
            code, output, errors = command(self.root, "remote", "--repo", self.repo, "--create")
            self.assertEqual((code, errors), (0, ""))
            self.assertIn("Created private GitHub repo fixture-owner/target", output)
            g.git(self.repo, "remote", "add", "origin", "https://github.com/owner/target.git")
            code, output, _ = command(self.root, "remote", "--repo", self.repo)
            self.assertEqual((code, output), (0, "GitHub origin is configured.\n"))
            g.git(self.repo, "remote", "set-url", "origin", "/some/local/origin")
            code, _, errors = command(self.root, "remote", "--repo", self.repo, "--create")
            self.assertEqual(code, 1)
            self.assertIn("An origin already exists", errors)
        self.assertEqual(gh_calls, [["gh", "api", "user", "--jq", ".login"],
                                    ["gh", "repo", "create", "fixture-owner/target", "--private",
                                     "--source", str(self.repo), "--remote", "origin", "--push"]])
