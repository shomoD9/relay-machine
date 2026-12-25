"""Tests for relay/statusline.py: the user's settings, the script Claude Code runs, and the readings it stores."""

import io
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from relay import plans, statusline
from relay.common import Workspace, now
from support import command, relay_space


RELAY = Path(__file__).resolve().parents[1] / "bin/relay"
ON = ("Relay now reads Claude's limits from your status line. It takes effect in your next message. "
      "Undo with: relay statusline off\n")


class StatusLineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # A quote and a space in the home check every place that puts its path in a shell command.
        self.base = Path(temp.name).resolve() / "user's files"
        self.base.mkdir()
        self.root = relay_space(self, self.base)
        self.claude = Path(os.environ["HOME"]) / ".claude"
        self.settings = self.claude / "settings.json"
        self.settings.parent.mkdir(parents=True)
        self.folder = self.root / "state/statusline"
        self.space = Workspace(self.root)
        self.t = now().timestamp()
        # The script calls the workspace's own relay, which runs this checkout's code.
        self.relay = self.fake_relay(self.root / "bin/relay", f'exec {shlex.quote(sys.executable)} {shlex.quote(str(RELAY))} "$@"')

    def fake_relay(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def line(self, *args, code=0):
        result, output, errors = command(self.root, "statusline", *args)
        self.assertEqual(result, code, output + errors)
        return output + errors

    def write(self, value, text=None):
        self.settings.write_text(text if text is not None else json.dumps(value), encoding="utf-8")

    def read(self):
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def payload(self, five=22, week=46, hours=(3, 50), **changes):
        # The part of Claude Code's status line JSON that relay reads, beside some that it doesn't.
        limits = {key: dict(used_percentage=used, resets_at=int(self.t + hour * 3600))
                  for key, used, hour in zip(("five_hour", "seven_day"), (five, week), hours)}
        return json.dumps({"session_id": "s", "cwd": "/work/näme", "rate_limits": {**limits, **changes}},
                          ensure_ascii=False)

    def run_line(self, payload):
        # Run the configured command as Claude Code does. Every process it starts inherits
        # the pipe, so the pipe ends when relay's background part has ended too.
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as background:
            tick = time.monotonic()
            try:
                done = subprocess.run(["sh", "-c", self.read()["statusLine"]["command"]], input=payload.encode(),
                                      capture_output=True, timeout=30, pass_fds=(writer,))
            finally:
                os.close(writer)
            seconds = time.monotonic() - tick
            background.read()
        return done, seconds

    def show(self, payload):
        return self.run_line(payload)[0].stdout.decode()

    def reading(self):
        return plans.load(self.space, "claude").get("reading")

    def hidden(self, action, text):
        with patch("sys.stdin", io.StringIO(text)):
            result, output, errors = command(self.root, "statusline", action)
        self.assertEqual((result, errors), (0, ""))
        return output

    # --- The settings. ---

    def test_on_and_off_keep_everything_else(self):
        old = {"padding": 2, "command": "echo hi", "type": "command", "extra": ["é"]}
        before = {"model": "é", "statusLine": old, "hooks": {"PreToolUse": []}}
        self.write(before)
        self.settings.chmod(0o640)
        self.assertEqual(self.line("on"), ON)
        run = self.folder / "run.sh"
        after = self.read()
        self.assertEqual(list(after), list(before))
        self.assertEqual(after["statusLine"], {**old, "command": shlex.quote(str(run))})
        self.assertEqual(list(after["statusLine"]), list(old))
        self.assertEqual(self.settings.read_text(encoding="utf-8"), json.dumps(after, indent=2, ensure_ascii=False) + "\n")
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (self.settings, run)], [0o640, 0o755])
        self.assertEqual(json.loads((self.folder / "previous.json").read_text()), old)
        self.assertEqual(self.line("status"), "on\nClaude's last reading: none\n")

        # A second run keeps the saved value and brings a lost script back.
        files = [path.read_bytes() for path in (self.settings, self.folder / "previous.json")]
        run.unlink()
        self.assertEqual(self.line("on"), ON)
        self.assertEqual([path.read_bytes() for path in (self.settings, self.folder / "previous.json")], files)
        self.assertTrue(os.access(run, os.X_OK))

        self.line("off")
        self.assertEqual((self.read(), list(self.read()["statusLine"])), (before, list(old)))
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o640)
        self.assertFalse(self.folder.exists())
        self.assertEqual([path.name for path in self.claude.iterdir()], ["settings.json"])
        self.assertTrue(self.line("status").startswith("off\n"))

    def test_a_missing_settings_file_counts_as_empty(self):
        self.line("on")
        self.assertEqual(self.read(), {"statusLine": {"type": "command", "command": shlex.quote(str(self.folder / "run.sh"))}})
        self.assertEqual((self.folder / "previous.json").read_text(), "null\n")
        self.assertEqual(self.show(self.payload()), "Claude 5h 22% · week 46%\n")
        self.line("off")
        self.assertEqual(self.read(), {})

    def test_an_invalid_settings_file_stays_as_it_is(self):
        for text in ("", "[]", '{"statusLine": ', '"text"', "// a comment\n{}"):
            for action in ("on", "off"):
                with self.subTest(text=text, action=action):
                    self.write(None, text)
                    self.assertIn("is not a JSON object, so relay changed nothing.", self.line(action, code=1))
                    self.assertEqual(self.settings.read_text(), text)
                    self.assertFalse(self.folder.exists())

    def test_a_symlink_stays_a_symlink(self):
        real = self.base / "dotfiles/claude.json"
        real.parent.mkdir()
        real.write_text('{"model": "m"}')
        self.settings.symlink_to(real)
        self.line("on")
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(list(json.loads(real.read_text())), ["model", "statusLine"])
        self.assertEqual([path.name for path in real.parent.iterdir()], ["claude.json"])
        self.line("off")
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"model": "m"})

    def test_the_settings_follow_claudes_config_folder(self):
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.base / "other")):
            self.line("on")
        self.assertFalse(self.settings.exists())
        self.assertIn("run.sh", (self.base / "other/settings.json").read_text())
        # From a shell without the variable, `off` finds no script and must not remove the one in use.
        self.line("off")
        self.assertTrue((self.folder / "run.sh").exists())

    def test_off_leaves_a_status_line_that_the_user_changed(self):
        self.line("on")
        self.write({"statusLine": {"type": "command", "command": "mine"}})
        text = self.settings.read_text()
        self.assertEqual(self.line("off"), "Your status line is no longer relay's, so the settings are unchanged.\n")
        self.assertEqual(self.settings.read_text(), text)
        # Turned on again, relay saves the new command in place of the first one.
        self.line("on")
        self.line("off")
        self.assertEqual(self.read()["statusLine"]["command"], "mine")

    def test_off_with_a_damaged_copy_of_the_old_value_changes_nothing(self):
        self.write({"statusLine": {"type": "command", "command": "mine"}})
        self.line("on")
        text = self.settings.read_text()
        (self.folder / "previous.json").write_text("{")
        self.assertIn("is missing or damaged, so the settings are unchanged", self.line("off", code=1))
        self.assertEqual((self.settings.read_text(), (self.folder / "command.sh").read_text()), (text, "mine\n"))

    def test_scripts_never_call_each_other(self):
        # Two relay homes on one computer, or a user's own wrapper, could make a loop.
        self.line("on")
        text = self.settings.read_text()
        with patch.dict(os.environ, RELAY_HOME=str(self.base / "second")):
            self.assertIn("already runs a relay script", self.line("on", code=1))
        self.assertEqual(self.settings.read_text(), text)
        self.write({"statusLine": {"type": "command", "command": f'"{self.folder}/run.sh" | cat'}})
        self.assertIn("already runs a relay script", self.line("on", code=1))

    # --- The script. ---

    def test_the_old_command_sees_the_same_input_and_shell(self):
        os.environ["COLOUR"] = "red"
        (Path(os.environ["HOME"]) / "my line").write_text("from home\n")
        payload = self.payload() + "\n\n"
        for text in ("""printf '%s|' "it's" '"$COLOUR"' "$COLOUR" 'a\\b' "$(cat | wc -c)" | tr a-z A-Z; exit 3""",
                     "cat ~/my\\ line; cat", "echo no input", "# a comment\necho two; echo lines | sed 's/l/L/'"):
            with self.subTest(text):
                self.write({"statusLine": {"type": "command", "command": text}})
                direct = subprocess.run(["sh", "-c", text], input=payload.encode(), capture_output=True)
                self.assertTrue(direct.stdout)
                self.line("on")
                shown = self.run_line(payload)[0]
                self.assertEqual((shown.stdout, shown.returncode, shown.stderr), (direct.stdout, direct.returncode, b""))
                self.line("off")
        self.assertEqual({name: window["used"] for name, window in self.reading()["windows"].items()}, {"5h": 22, "week": 46})

    def test_a_slow_relay_never_delays_the_status_line(self):
        self.write({"statusLine": {"type": "command", "command": "echo mine"}})
        self.line("on")
        ended = self.base / "ended"
        self.fake_relay(self.relay, f'cat >/dev/null; echo noise; echo noise >&2; sleep 2; touch "{ended}"')
        # The call returns only when nothing holds the outputs open.
        done, seconds = self.run_line(self.payload())
        self.assertEqual((done.stdout, done.stderr), (b"mine\n", b""))
        self.assertLess(seconds, 1.5)
        self.assertTrue(ended.exists())

    def test_a_relay_that_is_gone_is_replaced_by_the_newest_one(self):
        self.line("on")
        self.relay.unlink()
        self.assertEqual(self.show(self.payload()), "")
        # The newest is the last one installed, whatever the version numbers sort like.
        for version, age in (("0.9.0", 300), ("0.10.0", 100), ("0.8.0", 200)):
            found = self.fake_relay(self.claude / f"plugins/cache/a market/relay-machine/{version}/bin/relay",
                                    f'cat >/dev/null; [ "$2" = record ] || echo "{version} $* $RELAY_HOME"')
            os.utime(found, (self.t - age, self.t - age))
        self.assertEqual(self.show(self.payload()), f"0.10.0 statusline print {self.root}\n")

    def test_the_old_status_line_shows_without_any_relay(self):
        self.write({"statusLine": {"type": "command", "command": "echo mine"}})
        self.line("on")
        self.relay.unlink()
        self.assertEqual(self.show(self.payload()), "mine\n")

    # --- record and print. ---

    def test_print_shows_the_known_windows(self):
        self.assertEqual(self.hidden("print", self.payload(22.4, 46)), "Claude 5h 22% · week 46%\n")
        self.assertEqual(self.hidden("print", self.payload(five_hour=None)), "Claude week 46%\n")
        for text in ("", "[]", "{}", '{"rate_limits": null}', '{"rate_limits": {"five_hour": {"used_percentage": "x"}}}'):
            self.assertEqual(self.hidden("print", text), "")

    def test_record_stores_what_relay_limits_stores(self):
        with patch("relay.plans.claude_tokens", side_effect=AssertionError("record scanned the logs")):
            self.assertEqual(self.hidden("record", self.payload()), "")
        reading = self.reading()
        self.assertEqual(reading["windows"], {"5h": dict(used=22, resets_at=int(self.t + 3 * 3600)),
                                              "week": dict(used=46, resets_at=int(self.t + 50 * 3600))})
        self.assertEqual(self.line("status"), "off\nClaude's last reading: 0 min ago\n")
        plans.exhausted(self.space, "claude")
        self.hidden("record", self.payload(24))
        self.assertNotIn("exhausted", plans.load(self.space, "claude"))
        self.assertEqual(len((self.root / "state/plans/readings.jsonl").read_text().splitlines()), 2)

    def test_record_skips_what_says_nothing_new(self):
        steps = (((22, 46), 0, True), ((22.9, 46.9), 60, False), ((23, 46), 60, True), ((23, 47), 60, True),
                 ((23, 47), 590, False), ((23, 47), 30, True), ((23, 47, (3.1, 50)), 60, False),
                 ((23, 47, (3.2, 50)), 60, True))
        clock, base = self.t, now()
        for values, wait, stored in steps:
            clock += wait
            before = self.reading()
            with self.subTest(values), patch("relay.statusline.now", return_value=base.fromtimestamp(clock, base.tzinfo)):
                self.hidden("record", self.payload(*values))
                self.assertEqual(self.reading() != before, stored)

    def test_record_ignores_unusable_input(self):
        for text in ("", "{", "[]", "{}", self.payload(five_hour=None), self.payload(hours=(-1, 50)),
                     self.payload(seven_day={"used_percentage": "4", "resets_at": 5}),
                     self.payload(seven_day={"used_percentage": 4, "resets_at": self.t * 1000})):
            with self.subTest(text):
                self.assertEqual(self.hidden("record", text), "")
                self.assertIsNone(self.reading())
        # Even a broken installation stays silent.
        (self.root / "config.json").write_text("{")
        self.assertEqual(self.hidden("record", self.payload()), "")
        self.assertEqual(self.hidden("print", self.payload()), "Claude 5h 22% · week 46%\n")

    def test_record_gives_up_at_once_when_the_lock_is_taken(self):
        with plans.route_lock(self.space):
            tick = time.monotonic()
            self.assertEqual(self.hidden("record", self.payload()), "")
            self.assertLess(time.monotonic() - tick, 2)
        self.assertIsNone(self.reading())

    def test_many_sessions_can_record_at_once(self):
        env = dict(os.environ, RELAY_HOME=str(self.root))
        payloads = [self.payload(five, 46) for five in range(10, 26)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            done = list(pool.map(lambda text: subprocess.run(
                [sys.executable, str(RELAY), "statusline", "record"], input=text.encode(), env=env,
                capture_output=True), payloads))
        self.assertEqual({(run.returncode, run.stdout, run.stderr) for run in done}, {(0, b"", b"")})
        self.assertIn(self.reading()["windows"]["5h"]["used"], range(10, 26))
        for row in (self.root / "state/plans/readings.jsonl").read_text().splitlines():
            json.loads(row)

    def test_help_names_only_the_commands_for_people(self):
        done = subprocess.run([sys.executable, str(RELAY), "statusline", "--help"], capture_output=True, text=True,
                              env=dict(os.environ, RELAY_HOME=str(self.root)))
        self.assertIn("{on,off,status}", done.stdout)
        self.assertNotRegex(done.stdout, "record|print")


if __name__ == "__main__":
    unittest.main()
