"""Exercise relay.gate through the hook and keep commands in a fixture workspace."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from relay import claude
from relay.common import Workspace, jobs_by_id
from relay.digest import load_jobs
from relay.git import git
from support import change_config, command, create_repo, relay_space


class GateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = create_repo(self.base / "target repo")
        self.root = relay_space(self, self.base)
        self.folder = self.root / "state/gate"
        self.space = Workspace(self.root)
        self.session = "parent"
        env = patch.dict(os.environ, CLAUDE_CODE_ENTRYPOINT="cli", CLAUDE_CODE_SESSION_ID=self.session,
                         GIT_CEILING_DIRECTORIES=str(self.base))
        env.start()
        self.addCleanup(env.stop)
        # Allow repository fixtures when the test runner uses a system temp directory.
        roots = tuple(path for path in claude.TEMP_ROOTS if not self.base.is_relative_to(path))
        excludes = patch.object(claude, "TEMP_ROOTS", roots)
        excludes.start()
        self.addCleanup(excludes.stop)

    def payload(self, lines=1, path="src/main.py", **fields):
        # A missing transcript file is enough to check that the hook never opens it.
        data = dict(session_id=self.session, cwd=str(self.repo), hook_event_name="PreToolUse", tool_name="Write",
                    transcript_path=str(self.base / "absent.jsonl"),
                    tool_input={"file_path": path, "content": "x\n" * lines})
        data.update(fields)
        return data

    def hook(self, payload):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        with patch("sys.stdin", io.StringIO(raw)):
            result, output, errors = command(self.root, "gate")
        self.assertEqual((result, errors), (0, ""))
        if output:
            response = json.loads(output)["hookSpecificOutput"]
            self.assertEqual((response["hookEventName"], response["permissionDecision"]), ("PreToolUse", "deny"))
            # Temp fixtures can have long absolute paths when they live in the worktree.
            reason = response["permissionDecisionReason"]
            relay = str(self.root / "bin/relay").replace(str(Path.home()), "~", 1)
            self.assertLess(len(reason.replace(relay, "bin/relay")), 900)
            return reason
        return ""

    def state(self):
        return json.loads((self.folder / f"{self.session}.json").read_bytes())

    def test_one_call_exceeds_the_default_and_lists_top_files(self):
        script = ""
        for path, count in (("small.py", 1), ("big.py", 25), ("next.py", 10), ("third.py", 5)):
            script += f"cat > {path} <<END\n" + "line\n" * count + "END\n"
        reason = self.hook(self.payload(tool_name="Bash", tool_input={"command": script}, agent_id="child"))
        self.assertIn("0 of 40 code lines used since the last decision, and this call adds 41: big.py (25), next.py (10), third.py (5).", reason)
        self.assertIn('relay run --repo PATH --brief FILE --class CLASS --title "TITLE"', reason)
        self.assertIn('relay keep --reason REASON --lines N --note "WHY"', reason)
        # The command must run as printed, so it names this checkout's own relay.
        self.assertIn(str(self.root / "bin/relay").replace(str(Path.home()), "~", 1) + " run", reason)
        self.assertIn("taste, judgement, no-repro, small, accounts, plans-full, codex-limit, user-asked", reason)
        self.assertIn("~/.claude/skills/relay/SKILL.md", reason)
        self.assertNotIn("Codex use", reason)
        self.assertIn("stop and report this to the thread that started you", reason)
        self.assertEqual(self.state()["count"], 0)

    def test_several_tools_share_the_parent_allowance(self):
        self.assertEqual(self.hook(self.payload(19)), "")
        self.assertEqual(self.hook(self.payload(agent_id="child", tool_name="Edit", tool_input={
            "file_path": "a.py", "new_string": "a\n" * 21,
        })), "")
        self.assertIn("40 of 40 code lines used", self.hook(self.payload(tool_name="MultiEdit", tool_input={
            "file_path": "b.py", "edits": [{"new_string": "one"}, {"new_string": "two"}],
        })))
        self.assertIn("40 of 40 code lines used", self.hook(self.payload(tool_name="NotebookEdit", tool_input={
            "notebook_path": "draft.ipynb", "new_source": ["line\n"],
        })))
        self.assertEqual(self.state()["count"], 40)

    def test_python_script_can_exceed_or_fit_the_gate_allowance(self):
        for lines, estimated in ((82, 41), (60, 30)):
            # An invalid escape used to send a diagnostic to stderr during parsing.
            # Enable both warning categories so the quiet hook assertion can catch it.
            body = "# padding\n" * (lines - 1) + r"open('src/main.py', 'w').write('\q')" + "\n"
            payload = self.payload(tool_name="Bash", tool_input={"command": "python3 - <<'E'\n" + body + "E"})
            with warnings.catch_warnings():
                warnings.simplefilter("always")
                reason = self.hook(payload)
            if estimated == 41:
                self.assertIn("this call adds 41: src/main.py (41).", reason)
                self.assertEqual(self.state()["count"], 0)
            else:
                self.assertEqual(reason, "")
                self.assertEqual(self.state()["count"], estimated)
        # Even an allowed script is only inspected. The hook never writes its target.
        self.assertFalse((self.repo / "src/main.py").exists())

    def test_python_writes_use_the_shared_path_classes_and_exclusions(self):
        for path in ("/tmp/relay-test.py", "README.md", "screen.tsx"):
            with self.subTest(path=path):
                body = "# padding\n" * 81 + f"open({path!r}, 'w').write('body')\n"
                payload = self.payload(tool_name="Bash", tool_input={"command": "python3 - <<'E'\n" + body + "E"})
                self.assertEqual(self.hook(payload), "")
        self.assertFalse(self.folder.exists())

    def test_docs_visual_temp_and_non_repo_files_are_ignored(self):
        outside = self.base / "outside"
        outside.mkdir()
        for path in ("README.md", "screen.tsx", "design/screens/layout.py", "/tmp/relay-test.py",
                     "scratchpad/nested/file.py", "~/.claude/relay-test.py", str(outside / "other.py")):
            with self.subTest(path=path):
                self.assertEqual(self.hook(self.payload(50, path=path)), "")
        self.assertFalse(self.folder.exists())

    def test_worktree_paths_are_classified_like_their_repo(self):
        # An interface file keeps its class in Claude Code's and relay's worktrees.
        # Other code beside it still counts, and so does a folder that only looks alike.
        from relay.claude import write_kind
        config, globs = self.space.config, ("**/notes/app/window.go",)
        for folder in ("/r/notes", "/r/notes/.claude/worktrees/ux-1", "/w/worktrees/notes-20261225-0052-fix-it"):
            with self.subTest(folder=folder):
                self.assertNotEqual(write_kind(folder + "/app/window.go", config, globs), "other code")
                self.assertEqual(write_kind(folder + "/app/server.go", config, globs), "other code")
        self.assertEqual(write_kind("/w/worktrees/notes-next/app/window.go", config, globs), "other code")

    def test_job_and_keep_reset_allowance_and_keeps_stay_out_of_job_views(self):
        self.assertEqual(self.hook(self.payload(40)), "")
        self.space.record("start", "other-job", claude_session="unrelated")
        self.assertIn("40 of 40 code lines used", self.hook(self.payload()))
        self.space.record("start", "fixture-job", claude_session=self.session, repo=str(self.repo),
                          title="Fixture", **{"class": "backend"})
        self.assertEqual(self.hook(self.payload(32)), "")
        self.assertIn("32 of 40 code lines used", self.hook(self.payload(9)))
        with patch("relay.gate.Path.cwd", return_value=self.repo):
            self.assertEqual(command(self.root, "keep", "--reason", "taste", "--lines", 63, "--note", "Tune this"),
                             (0, "", ""))
        self.assertEqual(self.hook(self.payload(62)), "")
        self.assertIn("62 of 63 code lines used", self.hook(self.payload(2)))
        self.assertEqual(self.hook(self.payload()), "")
        self.assertIn("63 of 63 code lines used", self.hook(self.payload()))
        rows = self.space.rows()
        self.assertEqual(rows[-1], dict(event="keep", ts=rows[-1]["ts"], claude_session=self.session,
                                        repo=str(self.repo), reason="taste", lines=63, note="Tune this"))
        self.assertEqual(set(jobs_by_id(rows)), {"fixture-job", "other-job"})
        self.assertEqual(len(load_jobs(rows)), 2)

    def test_keep_validation_and_status_with_only_keeps(self):
        outside = self.base / "outside"
        outside.mkdir()
        with patch("relay.gate.Path.cwd", return_value=outside):
            result = command(self.root, "keep", "--reason", "small", "--lines", 80, "--note", "Two edits")
        self.assertEqual(result, (0, "", ""))
        self.assertNotIn("repo", self.space.rows()[0])
        self.assertEqual(command(self.root, "status")[0], 0)
        self.assertEqual(self.hook(self.payload(80)), "")
        for reason, lines in (("small", 81), ("taste", 201), ("taste", 0), ("taste", -1)):
            self.assertNotEqual(command(self.root, "keep", "--reason", reason, "--lines", lines, "--note", "Two edits")[0], 0)
        with self.assertRaises(SystemExit) as invalid:
            command(self.root, "keep", "--reason", "invalid", "--lines", 2, "--note", "Two edits")
        self.assertEqual(invalid.exception.code, 2)
        with self.assertRaises(SystemExit) as missing:
            command(self.root, "keep", "--reason", "small", "--lines", 5)
        self.assertEqual(missing.exception.code, 2)
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=""):
            result, _, errors = command(self.root, "keep", "--reason", "taste", "--lines", 5, "--note", "Two edits")
        self.assertEqual(result, 1)
        self.assertIn("CLAUDE_CODE_SESSION_ID", errors)
        self.assertEqual(len(self.space.rows()), 1)

    def test_small_keeps_add_up_until_a_codex_job(self):
        def small(lines):
            return command(self.root, "keep", "--reason", "small", "--lines", lines, "--note", "Queue script")

        self.assertEqual(small(45)[0], 0)
        result, _, errors = small(36)
        self.assertEqual(result, 1)
        self.assertIn("already kept 45 lines as small", errors)
        self.assertEqual(small(30)[0], 0)
        # Judgement keeps share the same total.
        judged = command(self.root, "keep", "--reason", "judgement", "--lines", 10, "--note", "Review fix")
        self.assertEqual(judged[0], 1)
        self.assertEqual(command(self.root, "keep", "--reason", "judgement", "--lines", 5, "--note", "Check")[0], 0)
        # A Codex job starts the total again.
        self.space.record("start", "fixture-job", claude_session=self.session, repo=str(self.repo))
        self.assertEqual(small(80)[0], 0)

    def test_sdk_cli_and_disabled_configuration_pass(self):
        with patch.dict(os.environ, CLAUDE_CODE_ENTRYPOINT="sdk-cli"):
            self.assertEqual(self.hook(self.payload(500)), "")
            change_config(self.root, gate={"entrypoints": ["sdk-cli"]})
            self.assertEqual(self.hook(self.payload(500)), "")
        self.assertEqual(self.hook(self.payload(500)), "")
        change_config(self.root, gate={"enabled": False})
        self.assertEqual(self.hook(self.payload(500)), "")
        self.assertFalse(self.folder.exists())

    def test_plain_bash_does_not_load_configuration(self):
        with patch("relay.gate.Workspace", side_effect=AssertionError("read config")):
            self.assertEqual(self.hook('{"session_id":"t","tool_name":"Bash","tool_input":{"command":"ls"}}'), "")
        self.assertFalse(self.folder.exists())

    def test_private_skill_reason_is_accepted_under_its_public_name(self):
        result, _, error = command(self.root, "keep", "--reason", "shomo-asked", "--lines", 2,
                                   "--note", "The user requested this edit")
        self.assertEqual((result, error), (0, ""))
        self.assertEqual(self.space.rows()[0]["reason"], "user-asked")

    def test_plugin_gate_accounts_in_the_selected_home_without_an_entrypoint(self):
        # An exported hook may run without the desktop or CLI entrypoint marker.
        home = self.base / "data"
        with patch.dict(os.environ, RELAY_HOME=str(home)):
            del os.environ["CLAUDE_CODE_ENTRYPOINT"]
            self.assertEqual(self.hook(self.payload(1)), "")
            self.assertTrue(self.hook(self.payload(40)))
        self.assertTrue((home / "state/gate").is_dir())
        self.assertFalse(self.folder.exists())

    def test_parallel_hooks_account_for_each_call(self):
        # Each process opens the same lock file independently, as Claude does.
        worker = ("import sys; from relay import claude; from relay.cli import main; "
                  f"claude.TEMP_ROOTS = {claude.TEMP_ROOTS!r}; sys.exit(main(['gate'], root=sys.argv[1]))")

        def call(payload):
            return subprocess.run([sys.executable, "-c", worker, str(self.root)],
                                  cwd=Path(__file__).resolve().parents[1], input=json.dumps(payload),
                                  text=True, capture_output=True, timeout=10, check=True)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(call, [self.payload(24), self.payload(24, agent_id="child")]))
        self.assertEqual([item.stderr for item in results], ["", ""])
        self.assertEqual(sum(bool(item.stdout) for item in results), 1)
        self.assertEqual(self.state()["count"], 24)

    def test_bad_json_and_missing_fields_fail_open_without_logging_input(self):
        private = "SECRET_FROM_TOOL_INPUT"
        self.assertEqual(self.hook(f'{{"tool_input":"{private}"'), "")
        payload = self.payload(60, path=private)
        payload.pop("cwd")
        self.assertEqual(self.hook(payload), "")
        errors = (self.folder / "errors.log").read_text().splitlines()
        self.assertEqual(len(errors), 2)
        self.assertIn("JSONDecodeError:", errors[0])
        self.assertIn("HookInputError: Missing or invalid cwd", errors[1])
        self.assertNotIn(private, "\n".join(errors))

    def test_a_claude_job_writes_freely_in_its_own_worktree_until_it_ends(self):
        # A subagent's writes carry the session ID of the thread that started it.
        folder = self.base / "job worktree"
        git(self.repo, "worktree", "add", "-b", "relay/j", str(folder))
        inside = self.payload(500, path=str(folder / "src/new.py"), agent_id="child")
        self.assertIn("500", self.hook(inside))
        lease = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        self.space.record("start", "j", agent="claude", workdir=str(folder), lease_until=lease)
        self.assertEqual(self.hook(inside), "")
        # Its writes elsewhere still count, and so do the thread's own review fixes later.
        self.assertIn("500", self.hook(self.payload(500, agent_id="child")))
        self.space.record("end", "j", status="done")
        self.assertIn("500", self.hook(inside))

    def test_writes_in_a_cloud_jobs_local_worktree_count(self):
        # The agent works on another machine, so this is the thread's own code.
        folder = self.base / "job worktree"
        git(self.repo, "worktree", "add", "-b", "relay/j", str(folder))
        lease = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        self.space.record("start", "j", agent="claude", where="claude-cloud", workdir=str(folder), lease_until=lease)
        self.assertIn("500", self.hook(self.payload(500, path=str(folder / "new.py"))))

    def test_an_expired_lease_ends_the_exemption(self):
        folder = self.base / "job worktree"
        git(self.repo, "worktree", "add", "-b", "relay/j", str(folder))
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.space.record("start", "j", agent="claude", workdir=str(folder), lease_until=past)
        self.assertIn("500", self.hook(self.payload(500, path=str(folder / "new.py"))))

    def test_refusal_shows_only_the_known_codex_windows(self):
        five, week = {"used_percent": 22}, {"used_percent": 71.5}
        for rates, ending in (({"primary": five, "secondary": week}, "\nCodex use: 5-hour 22%, weekly 71.5%."),
                              ({"primary": five}, "\nCodex use: 5-hour 22%."),
                              ({"secondary": week}, "\nCodex use: weekly 71.5%."),
                              ({}, "skills/relay/SKILL.md.")):
            (self.folder / "limits.json").unlink(missing_ok=True)
            with self.subTest(rates), patch("relay.codex.rate_limits", return_value=rates):
                reason = self.hook(self.payload(51))
                self.assertTrue(reason.endswith(ending), reason)
                self.assertNotIn("unknown", reason)

    def test_limit_cache_lasts_ten_minutes(self):
        clock = datetime(2026, 12, 11, tzinfo=timezone.utc)
        rates = {"primary": {"used_percent": 22}, "secondary": {"used_percent": 71}}
        with patch("relay.codex.rate_limits", return_value=rates) as scan, patch("relay.gate.now") as tick:
            tick.return_value = clock
            self.assertIn("5-hour 22%, weekly 71%", self.hook(self.payload(51)))
            tick.return_value = clock + timedelta(minutes=9)
            self.hook(self.payload(51))
            self.assertEqual(scan.call_count, 1)
            tick.return_value = clock + timedelta(minutes=10)
            self.hook(self.payload(51))
            self.assertEqual(scan.call_count, 2)
