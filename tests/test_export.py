"""Build and exercise the public tree using a separate release-ready skill fixture."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from relay import __version__


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = (
    "ledger.jsonl", "jobs", "devlog", "digests", "state", "worktrees", "steward", "setup", "blog",
    "docs", "config.json", ".relay-home", "AGENTS.md", "CLAUDE.md",
)


@unittest.skipUnless((ROOT / "scripts/export-public.sh").is_file(), "release tooling stays in the source checkout")
class ExportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base / "source"
        self.source.mkdir()
        ignored = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
        for name in ("bin", "config", "relay", "scripts", "tests", "public"):
            shutil.copytree(ROOT / name, self.source / name, ignore=ignored)
        # The independently authored release copy may still be in progress.
        (self.source / "skill").mkdir()
        (self.source / "skill/SKILL.md").write_text("---\nname: relay\ndescription: Delegate a job.\n---\n")
        (self.source / "public/README.md").write_text("# Relay Machine\n")
        for name in FORBIDDEN:
            (self.source / name).touch()
        self.dest = self.base / "public tree"
        (self.dest / ".git").mkdir(parents=True)
        (self.dest / ".git/HEAD").write_text("git sentinel")
        (self.dest / "stale").touch()
        self.env = dict(os.environ, HOME=str(self.base / "user"), PYTHONDONTWRITEBYTECODE="1")
        for key in ("RELAY_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_ROOT"):
            self.env.pop(key, None)

    def build(self):
        return subprocess.run([str(self.source / "scripts/export-public.sh"), str(self.dest)],
                              cwd=self.source, env=self.env, capture_output=True, text=True)

    def test_release_tree_runs_its_tests_and_doctor(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.dest / ".git/HEAD").read_text(), "git sentinel")
        self.assertEqual({item.name for item in self.dest.iterdir()},
                         {".git", ".claude-plugin", "bin", "config", "hooks", "relay", "skills", "tests",
                          "LICENSE", "README.md"})
        self.assertEqual({p.name for p in (self.dest / "config").iterdir()}, {"relay.json"})
        self.assertTrue((self.dest / "skills/relay/SKILL.md").is_file())
        self.assertTrue(os.access(self.dest / "bin/relay", os.X_OK))
        manifest = json.loads((self.dest / ".claude-plugin/plugin.json").read_text())
        self.assertEqual((manifest["name"], manifest["version"]), ("relay-machine", __version__))
        self.assertFalse(any((self.dest / name).exists() for name in FORBIDDEN))

        # Validate the shipped Python modules and tests with their normal entry points.
        # The files don't depend on each other. Side by side they stay inside the time limit on a busy computer.
        def run(name):
            return subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", name],
                                  cwd=self.dest, env=self.env, capture_output=True, text=True, timeout=300)

        names = sorted(path.name for path in (self.dest / "tests").glob("test_*.py"))
        self.assertTrue(names)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for name, tests in zip(names, pool.map(run, names)):
                with self.subTest(name):
                    self.assertEqual(tests.returncode, 0, tests.stdout + tests.stderr)

        # The login status check uses a local stand-in, with no real account or network dependency.
        tools = self.base / "bin"
        tools.mkdir()
        fake_codex = tools / "codex"
        fake_codex.write_text('#!/bin/sh\n[ "$*" = "login status" ]\n')
        fake_codex.chmod(0o755)
        home = self.base / "data"
        env = dict(self.env, RELAY_HOME=str(home), CLAUDE_PLUGIN_ROOT=str(self.dest),
                   PATH=os.pathsep.join((str(tools), str(Path(sys.executable).parent), self.env.get("PATH", os.defpath))))
        doctor = subprocess.run([str(self.dest / "bin/relay"), "doctor"], cwd=self.dest, env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        self.assertIn(f"Home: {home} (writable)", doctor.stdout)
        self.assertIn("Gate hook: active", doctor.stdout)

    def test_scan_rejects_private_text_without_replacing_the_destination(self):
        for marker in ("Sho" "mo", "/Users/" "shomo", "person@" "example.test", "ghp_" + "0" * 32):
            with self.subTest(marker=marker):
                (self.source / "skill/SKILL.md").write_text(marker)
                result = self.build()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("./skills/relay/SKILL.md", result.stdout)
                self.assertIn("personal details", result.stderr)
                self.assertNotIn(marker, result.stdout + result.stderr)
                self.assertTrue((self.dest / "stale").exists())
