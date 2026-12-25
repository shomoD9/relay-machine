"""Check workspace path resolution and relay doctor with local fixtures."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay import plans
from relay.common import Workspace, now
from support import change_config, command, relay_space


class HomeDoctorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.user = self.base / "user"
        self.root = relay_space(self, self.base)
        self.settings = self.user / ".claude/settings.json"
        self.settings.parent.mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": str(self.user)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_explicit_home_then_marker_then_user_default(self):
        with patch.dict(os.environ, RELAY_HOME="~/relay-data"):
            override = Workspace(self.root)
        self.assertEqual(override.home, self.user / "relay-data")
        self.assertTrue(override.home.is_dir())
        self.assertEqual(Workspace(self.root).home, self.root)
        (self.root / ".relay-home").unlink()
        default = Workspace(self.root)
        self.assertEqual(default.home, self.user / ".relay-machine")
        self.assertEqual(default.ledger, default.home / "ledger.jsonl")
        self.assertEqual(default.path("worktree_root"), default.home / "worktrees")
        self.assertEqual(default.path("steward_state"), default.home / "state/steward.json")
        self.assertTrue(default.home.is_dir())

    def test_home_config_merges_objects_and_replaces_other_values(self):
        home = self.base / "data"
        home.mkdir()
        (home / "config.json").write_text(json.dumps({
            "model": "fixture-model",
            "gate": {"entrypoints": ["cli"]},
            "visual_path_globs": ["only/**"],
            "machines": {"short_job_minutes": 7},
            "model_multipliers": None,
        }))
        with patch.dict(os.environ, RELAY_HOME=str(home)):
            config = Workspace(self.root).config
        self.assertEqual(config["gate"], {"entrypoints": ["cli"], "enabled": True, "lines": 40})
        self.assertEqual(config["machines"]["mac_min_free_percent"], 25)
        self.assertEqual(config["machines"]["short_job_minutes"], 7)
        self.assertEqual(config["visual_path_globs"], ["only/**"])
        self.assertEqual(config["model"], "fixture-model")
        self.assertIsNone(config["model_multipliers"])
        self.assertIsNone(Workspace(self.root).config["model"])

    def test_default_folders_follow_the_variables_that_move_them(self):
        shipped = {"codex_sessions": "~/.codex/sessions", "claude_projects": "~/.claude/projects",
                   "index_settings": "~/.claude/settings.json"}
        change_config(self.root, **shipped)
        moved = dict(CODEX_HOME=str(self.base / "codex"), CLAUDE_CONFIG_DIR="~/claude")
        paths = lambda: [Workspace(self.root).path(key) for key in shipped]
        self.assertEqual(paths(), [self.user / value[2:] for value in shipped.values()])
        with patch.dict(os.environ, moved):
            self.assertEqual(paths(), [self.base / "codex/sessions", self.user / "claude/projects",
                                       self.user / "claude/settings.json"])
            # A value the user set wins, also when it is the same as the default.
            (self.root / "config.json").write_text(json.dumps({
                "codex_sessions": "~/elsewhere", "claude_projects": "~/.claude/projects"}))
            self.assertEqual(paths(), [self.user / "elsewhere", self.user / ".claude/projects",
                                       self.user / "claude/settings.json"])
        with patch.dict(os.environ, dict.fromkeys(moved, "")):
            self.assertEqual(paths()[2], self.user / ".claude/settings.json")

    def test_digest_and_cutoff_use_the_selected_home(self):
        home = self.base / "data"
        with patch.dict(os.environ, RELAY_HOME=str(home)):
            result, _, error = command(self.root, "digest", "--out", "digests/latest.md", "--mark")
        self.assertEqual((result, error), (0, ""))
        self.assertIn("## User messages", (home / "digests/latest.md").read_text())
        self.assertTrue((home / "state/steward.json").is_file())
        self.assertFalse((self.root / "state").exists())

    def test_doctor_handles_missing_optional_tools_and_finds_the_manual_hook(self):
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command", "command": '"/tmp/relay machine/bin/relay" gate 2>/dev/null || true'},
        ]}]}, "env": {"EXAMPLE": "ignored"}}))
        with patch("relay.doctor.shutil.which", side_effect=lambda name: None if name == "gh" else name), patch(
                "relay.codex.subprocess.run") as run:
            run.return_value.returncode = 0
            code, output, errors = command(self.root, "doctor")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(len(output.splitlines()), 8)
        self.assertIn("codex: signed in\n", output)
        self.assertIn("gh: missing (optional)", output)
        self.assertIn(f"Home: {self.root} (writable)", output)
        self.assertIn("Gate hook: active", output)
        self.assertIn("Ping consent: unasked", output)
        self.assertEqual(run.call_args.args[0], [str(Path("codex").absolute()), "login", "status"])
        self.assertEqual(run.call_args.kwargs["stdout"], run.call_args.kwargs["stderr"])

    def test_doctor_passes_without_codex(self):
        # Relay sends every job to Claude then, so neither state is a failure.
        with patch("relay.doctor.shutil.which", side_effect=lambda name: None if name == "codex" else name):
            code, output, errors = command(self.root, "doctor")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("codex: missing. Every job goes to Claude until you install the Codex CLI and run codex login\n",
                      output)
        with patch("relay.doctor.shutil.which", side_effect=lambda name: name), patch(
                "relay.codex.subprocess.run") as run:
            run.return_value.returncode = 1
            code, output, errors = command(self.root, "doctor")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("codex: signed out. Every job goes to Claude until you run codex login\n", output)

    def test_doctor_shows_the_age_of_claudes_last_reading(self):
        unread = ("Claude limits: no reading. In the desktop app, Claude reads them with get_usage. "
                  "In a terminal, run relay statusline on\n")
        self.assertIn(unread, command(self.root, "doctor")[1])
        t = now().timestamp()
        windows = {"5h": dict(used=1, resets_at=t + 60), "week": dict(used=2, resets_at=t + 60)}
        plans.store_reading(Workspace(self.root), windows, t - 605)
        self.assertIn("Claude limits: read 10 min ago\n", command(self.root, "doctor")[1])
        (self.root / "state/plans/claude.json").write_text('{"reading": 1}')
        self.assertIn(unread, command(self.root, "doctor")[1])

    def test_doctor_reports_failures_and_recognizes_the_installed_plugin(self):
        # An installation can provide the gate without any user-defined hooks.
        registry = self.settings.parent / "plugins/installed_plugins.json"
        registry.parent.mkdir()
        registry.write_text(json.dumps({"plugins": {"relay-machine@relay-machine": [{"scope": "user"}]}}))
        home = self.base / "not-a-directory"
        home.touch()
        with patch.dict(os.environ, RELAY_HOME=str(home)), patch(
                "relay.doctor.shutil.which", side_effect=lambda name: name if name == "codex" else None), patch(
                "relay.codex.subprocess.run") as run:
            run.return_value.returncode = 1
            code, output, errors = command(self.root, "doctor")
        self.assertEqual((code, errors), (1, ""))
        self.assertIn("Install git", output)
        self.assertIn("codex: signed out. Every job goes to Claude until you run codex login\n", output)
        self.assertIn(f"Home: {home} (unwritable)", output)
        self.assertIn("Gate hook: active", output)
