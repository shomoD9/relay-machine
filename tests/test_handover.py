"""Exercise jobs that a Claude agent does, and the move of cut-off work to another agent."""

import fcntl
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from unittest.mock import patch

from relay import claude, codex, git as g
from relay.common import Workspace, instant
from support import command, commit, create_repo, relay_space, route_to, write_jsonl


# The wording Codex used on 2026-12-25.
LIMIT = "You\u2019ve hit your usage limit. Upgrade to Pro, or try again at 2:41 AM."
FAKE = r"""
# Stand-in for codex exec that can run out of its limit, or finish another agent's job.
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
job = Path(args[args.index("--add-dir") + 1])
prompt = sys.stdin.read()
scenario = os.environ["FAKE_SCENARIO"]
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
if scenario in ("limit", "limit-first"):
    if scenario == "limit":
        Path("codex.txt").write_text("codex\n")
        Path("tracked.txt").write_text("half done\n")
        emit("item.completed", item={"type": "agent_message", "text": "The parser works. The writer is next."})
    emit("error", message=os.environ["FAKE_LIMIT"])
    emit("turn.failed", error={"message": os.environ["FAKE_LIMIT"]})
    sys.exit(1)
if scenario == "fail":
    Path("codex.txt").write_text("codex\n")
    sys.exit(9)
if scenario == "finish":
    # The second agent starts on top of the first one's files.
    assert "## Work so far" in prompt and "GPT - Codex CLI" in prompt
    assert Path("claude.txt").read_text() == "claude\n"
Path("codex.txt").write_text("codex finished\n")
(job / "report.md").write_text("Finished.\n")
"""


class HandoverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = relay_space(self, base)
        self.space = Workspace(self.root)
        self.repo = create_repo(base / "target repo")
        (self.repo / "tracked.txt").write_text("original\n")
        (self.repo / ".gitignore").write_text("cache/\n")
        self.base = commit(self.repo, "Initial checkout")
        self.brief = base / "brief.md"
        self.brief.write_text("Write the parser and the writer.\n")
        fake = base / "fake-codex"
        fake.write_text(f"#!{sys.executable}\n" + FAKE)
        fake.chmod(0o755)
        env = patch.dict(os.environ, {"RELAY_CODEX_BIN": str(fake), "FAKE_LIMIT": LIMIT, "FAKE_SCENARIO": "",
                                      "CLAUDE_CODE_SESSION_ID": "claude-one", "RELAY_NO_PING": "1"})
        env.start()
        self.addCleanup(env.stop)
        # Tests change the answer between two calls through this mock.
        self.route = route_to(self, "claude")
        exhausted = patch("relay.jobs.plans.exhausted")
        self.exhausted = exhausted.start()
        self.addCleanup(exhausted.stop)

    def answer(self, agent=None, action="run", wait_until=None):
        self.route.return_value = dict(action=action, agent=agent, reasons=["codex: no room"], wait_until=wait_until)

    def relay(self, *args, code=0, scenario=""):
        with patch.dict(os.environ, {"FAKE_SCENARIO": scenario}):
            actual, output, errors = command(self.root, *args)
        self.assertEqual(code, actual, f"{output}\n{errors}")
        return output + errors

    def run_job(self, *extra, code=0, scenario=""):
        return self.relay("run", "--repo", self.repo, "--brief", self.brief, "--class", "build",
                          "--title", "Parse and write", *extra, code=code, scenario=scenario)

    def codex_then_claude(self):
        # The first routing call picks Codex. Its handover then picks Claude.
        decisions = [dict(action="run", agent=agent, reasons=[f"{agent}: has room"], wait_until=None)
                     for agent in ("codex", "claude")]
        self.route.side_effect = lambda *args, **kwargs: decisions.pop(0)

    def branches(self):
        return g.value(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()

    def write_transcript(self, start, name="agent-a", text=None, final=()):
        # A background agent's own log: harness rows first, then its instructions.
        reply = {"id": "one", "model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "Half way there."}],
                 "usage": dict(zip(claude.USAGE_FIELDS, (100, 20, 30, 10)))}
        prompt = text or f"Read {self.root}/jobs/{start['job']}/prompt.md and carry it out."
        write_jsonl(self.space.path("claude_projects") / f"project/session/subagents/{name}.jsonl", [
            {"type": "attachment", "message": None},
            {"type": "user", "isMeta": True, "message": {"content": "Harness text."}},
            {"type": "user", "message": {"content": prompt}},
            {"type": "assistant", "message": reply},
            {"type": "assistant", "message": reply},
            {"type": "assistant", "message": dict(reply, id=f"two-{name}")},
            *({"type": "assistant", "message": {"content": content}} for content in final),
            {"type": "assistant", "message": {"id": "end", "model": "<synthetic>", "content": "Limit reached.",
                                              "usage": {"output_tokens": 9}}},
        ])

    def test_run_prepares_a_claude_job_and_releases_every_lock(self):
        output = self.run_job("--mode", "in-place", "--where", "mac", "--why", "Codex skips the tests")
        start, = self.space.rows()
        job, workdir = start["job"], Path(start["workdir"])
        folder = self.root / "jobs" / job
        self.assertEqual((start["agent"], start["route"], start["why"]),
                         ("claude", ["claude: chosen by the test"], "Codex skips the tests"))
        self.assertEqual((start["mode"], start["where"], start["model"], start["pid"]), ("worktree", "mac", None, None))
        self.assertEqual(instant(start["lease_until"]) - instant(start["ts"]) > timedelta(hours=2.9), True)
        # The user's checkout stays where it was.
        self.assertEqual((g.branch(self.repo), g.branch(workdir)), ("main", start["branch"]))
        prompt = (folder / "prompt.md").read_text()
        for text in ("Write the parser and the writer.", f"Work only in `{workdir}`", "Do not commit",
                     "that checkout except temporary files.", "Put the report in your final message.",
                     "Do not write a report file.", "`Claude - relay agent`"):
            self.assertIn(text, prompt)
        self.assertNotIn(str(folder / "report.md"), prompt)
        self.assertNotIn("only write outside that checkout", prompt)
        for text in (job, str(folder / "prompt.md"), str(workdir), f"relay done {job}"):
            self.assertIn(text, output)
        self.assertFalse((self.root / f"state/running/{job}.lock").exists())
        self.assertIn("build\tclaude\trunning", self.relay("status", "--all"))
        # A second job in the same repo can start while this one runs.
        self.run_job()
        self.assertEqual(len(self.space.rows()), 2)

    def test_run_names_the_agent_and_holds_the_route_lock_until_the_start_row(self):
        def locked():
            with (self.root / "state/locks/route").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
            return False

        seen = []
        decision = dict(action="run", agent="claude", reasons=[], wait_until=None)
        self.route.side_effect = lambda *args, **kwargs: seen.append(("route", locked(), kwargs)) or decision
        record = Workspace.record

        def spy(space, event, *args, **fields):
            row = record(space, event, *args, **fields)
            seen.append((event, locked()))
            return row

        with patch("relay.common.Workspace.record", spy):
            self.run_job("--agent", "claude")
        self.assertEqual(seen, [("route", True, {"agent": "claude"}), ("start", True)])
        self.assertFalse(locked())

    def test_no_room_starts_nothing(self):
        for action, code, text in (("thread", 3, "relay keep --reason plans-full"), ("wait", 4, "Room opens at")):
            with self.subTest(action=action):
                self.answer(action=action, wait_until="2026-12-25T14:00:00+05:30")
                output = self.run_job(code=code)
                for part in ("codex: no room", "2026-12-25T14:00:00+05:30", text):
                    self.assertIn(part, output)
                self.assertEqual((self.space.rows(), self.branches()), ([], ["main"]))
                self.assertFalse((self.root / "jobs").exists())
        self.relay("keep", "--reason", "plans-full", "--lines", "300", "--note", "No plan has room")

    def test_done_commits_counts_tokens_and_lands(self):
        self.run_job()
        start, = self.space.rows()
        job = start["job"]
        (Path(start["workdir"]) / "claude.txt").write_text("claude\n")
        self.write_transcript(start)
        # A longer job id that starts with this one belongs to another job.
        self.write_transcript(start, "agent-b", f"Read jobs/{job}-2/prompt.md")
        output = self.relay("done", job, "--note", "Tests pass")
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["note"], end["codex_tokens"], end["files_changed"]),
                         ("done", "Tests pass", None, 1))
        # Two API messages: 178 weighted at the Sonnet multiplier of 0.6, twice.
        self.assertEqual(end["claude_tokens"], dict(input=200, cache_write=40, cache_read=60, output=20, weighted=213.6))
        self.assertGreater(end["duration_s"], 0)
        self.assertIn("Claude tokens input 200", output)
        self.assertEqual(json.loads((self.root / f"jobs/{job}/summary.json").read_bytes())["commit"], end["commit"])
        self.assertFalse((self.root / f"state/running/{job}.lock").exists())
        self.assertIn("already ended with status done", self.relay("done", job, code=1))
        self.assertIn("is done. Review it", self.relay("handover", job, code=1))
        self.relay("verdict", job, "accepted")
        self.relay("land", job)
        self.assertEqual(g.value(self.repo, "rev-parse", "HEAD"), end["commit"])
        self.assertEqual(g.value(self.repo, "log", "-1", "--format=%(trailers:key=Relay-Job,valueonly)"), job)

    def test_a_reply_counts_once_with_its_largest_numbers(self):
        # A terminal session logs a placeholder first and the real output on a later line.
        log = self.root / "agent.jsonl"
        rows = [("m1", 8), ("m1", 3393), ("m2", 40), ("m2", 40), (None, 5), (None, 5)]
        log.write_text("".join(json.dumps({"type": "assistant", "message": {
            "id": name, "model": "claude-opus", "content": [],
            "usage": dict(zip(claude.USAGE_FIELDS, (1, 0, 0, output)))}}) + "\n" for name, output in rows))
        tokens = claude.job_tokens([log], self.space.config)
        self.assertEqual((tokens["input"], tokens["output"]), (4, 3443))

    def test_done_saves_the_last_text_or_handback_from_this_jobs_log(self):
        text = [{"type": "text", "text": "Finished the parser.\n"}, {"type": "text", "text": "Tests passed.\n"}]
        handback = [{"type": "tool_use", "name": "SubagentHandback",
                     "input": {"message": "Finished the writer.\n\nTests passed.\n"}}]
        for final, expected in (([text, handback], "Finished the writer.\n\nTests passed.\n"),
                                ([handback, text], "Finished the parser.\n\nTests passed.\n")):
            with self.subTest(expected=expected):
                self.run_job()
                start = self.space.rows()[-1]
                job = start["job"]
                report = self.root / "jobs" / job / "report.md"
                report.write_text("  \n")
                self.write_transcript(start, final=final)
                # This second agent answered in the same session, for another job.
                self.write_transcript(start, "agent-b", "Read jobs/other-job/prompt.md",
                                      final=[[{"type": "text", "text": "Another report."}]])
                output = self.relay("done", job)
                self.assertEqual(report.read_text(), expected)
                self.assertIn(str(report), output)
                self.assertNotIn(expected.splitlines()[0], output)

    def test_done_prefers_an_explicit_report_then_a_file_the_agent_wrote(self):
        for explicit, expected in ((True, "From the reviewer.\n"), (False, "From the agent.\n")):
            with self.subTest(explicit=explicit):
                self.run_job()
                start = self.space.rows()[-1]
                job = start["job"]
                report = self.root / "jobs" / job / "report.md"
                report.write_text("From the agent.\n")
                supplied = self.root / "supplied report.md"
                supplied.write_text("From the reviewer.\n")
                self.write_transcript(start)
                output = self.relay("done", job, *(("--report", supplied) if explicit else ()))
                self.assertEqual(report.read_text(), expected)
                self.assertNotIn(expected.strip(), output)

    def test_done_reads_a_report_from_stdin(self):
        self.run_job()
        job = self.space.rows()[-1]["job"]
        report = self.root / "jobs" / job / "report.md"
        text = "Report from stdin.\n\nAll checks passed.\n"
        with patch("sys.stdin", StringIO(text)):
            output = self.relay("done", job, "--report", "-")
        self.assertEqual(report.read_text(), text)
        self.assertNotIn(text.splitlines()[0], output)

    def test_done_rejects_an_invalid_explicit_report_and_leaves_the_job_open(self):
        self.run_job()
        start, = self.space.rows()
        job = start["job"]
        worktree = Path(start["workdir"])
        (worktree / "claude.txt").write_text("Work in progress.\n")
        report = self.root / "jobs" / job / "report.md"
        report.write_text("From the agent.\n")
        missing = self.root / "missing report.md"
        empty = self.root / "empty report.md"
        empty.touch()
        blank = self.root / "blank report.md"
        blank.write_text(" \n")
        unreadable = self.root / "report directory"
        unreadable.mkdir()
        # Even with a report already on disk, an explicit error prevents log
        # lookup, a commit, or an end row for any of the three completion modes.
        # Python sets stdin to None when the caller closed it.
        blank_input = StringIO("")
        cases = ((missing, (), None), (empty, (), None), (blank, (), None), (unreadable, (), None),
                 ("-", (), blank_input), ("-", (), None), (missing, ("--failed",), None), (missing, ("--limit",), None))
        for source, flags, stdin in cases:
            with self.subTest(source=source, flags=flags, stdin=stdin), patch("sys.stdin", stdin), \
                    patch("relay.jobs.transcripts") as logs:
                output = self.relay("done", job, "--report", source, *flags, code=1)
                label = "stdin" if source == "-" else source
                self.assertIn(f"Can't read a report from {label}. The job is still open.", output)
                logs.assert_not_called()
                self.assertEqual(self.space.rows(), [start])
                self.assertEqual(g.value(worktree, "rev-parse", "HEAD"), self.base)
                self.assertEqual(report.read_text(), "From the agent.\n")

    def test_done_replaces_invalid_utf8_in_explicit_reports(self):
        raw = b"Finished: \xff\n"
        supplied = self.root / "supplied report.md"
        supplied.write_bytes(raw)
        for source in (supplied, "-"):
            # A byte stream with strict text decoding would reject these bytes
            # if Relay read stdin through its text wrapper.
            with self.subTest(source=source), TextIOWrapper(BytesIO(raw), encoding="utf-8") as stream:
                self.run_job()
                job = self.space.rows()[-1]["job"]
                with patch("sys.stdin", stream):
                    self.relay("done", job, "--report", source)
                report = self.root / "jobs" / job / "report.md"
                self.assertEqual(report.read_text(encoding="utf-8"), "Finished: \ufffd\n")
                self.assertEqual(self.space.rows()[-1]["status"], "done")

    def test_done_leaves_a_job_open_without_a_report(self):
        self.run_job()
        start, = self.space.rows()
        job = start["job"]
        worktree = Path(start["workdir"])
        (worktree / "claude.txt").write_text("claude\n")
        output = self.relay("done", job, code=1)
        self.assertIn("No report from this job's agent. Save its final message to a file and run: "
                      f"relay done {job} --report FILE. If it stopped early, run: relay done {job} --failed", output)
        self.assertEqual(self.space.rows(), [start])
        self.assertEqual(g.value(worktree, "rev-parse", "HEAD"), self.base)
        self.relay("done", job, "--failed")
        self.assertEqual(self.space.rows()[-1]["status"], "failed")
        self.assertFalse((self.root / "jobs" / job / "report.md").exists())

    def test_done_without_changes_and_after_a_refused_commit(self):
        self.run_job()
        start, = self.space.rows()
        workdir = Path(start["workdir"])
        report = self.root / "jobs" / start["job"] / "report.md"
        report.write_text("Finished.\n")
        # An agent that committed against its rules leaves the job open for a fix.
        (workdir / "claude.txt").write_text("claude\n")
        commit(workdir, "Against the rules")
        self.assertIn("HEAD changed while the agent worked", self.relay("done", start["job"], code=1))
        self.assertEqual(self.space.rows(), [start])
        self.assertFalse((self.root / f"state/running/{start['job']}.lock").exists())
        g.git(workdir, "reset", "--hard", self.base)
        self.assertIn("Claude tokens unknown", self.relay("done", start["job"]))
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["commit"], end["claude_tokens"]), ("done", None, None))

    def test_codex_limit_hands_over_to_claude_and_lands_both_commits(self):
        for mode in ("in-place", "worktree"):
            with self.subTest(mode=mode):
                before = g.value(self.repo, "rev-parse", "HEAD")
                self.codex_then_claude()
                self.exhausted.reset_mock()
                output = self.run_job("--mode", mode, scenario="limit")
                old, end, new, drop = self.space.rows()[-4:]
                self.assertEqual((old["agent"], end["status"], end["limit"], end["codex_errors"]),
                                 ("codex", "failed", True, [LIMIT]))
                self.exhausted.assert_called_once()
                self.assertEqual(self.exhausted.call_args.args[1], "codex")
                self.assertEqual(self.route.call_args.kwargs, {"exclude": ("codex",)})
                self.assertEqual((new["agent"], new["continues"], new["base"], new["first_base"]),
                                 ("claude", old["job"], end["commit"], before))
                self.assertEqual([new[key] for key in ("class", "title", "original_branch", "mode")],
                                 ["build", "Parse and write", "main", "worktree"])
                self.assertEqual((drop["event"], drop["job"], drop["superseded_by"]), ("drop", old["job"], new["job"]))
                # The user's checkout is back, and only the new branch is left.
                self.assertEqual((g.branch(self.repo), g.dirty_paths(self.repo)), ("main", set()))
                self.assertEqual(sorted(self.branches()), ["main", new["branch"]])
                self.assertEqual(Path(old["workdir"]).exists(), mode == "in-place")
                self.assertIn(f"{old['job']}  failed", output)
                self.assertIn(f"relay done {new['job']}", output)
                prompt = (self.root / "jobs" / new["job"] / "prompt.md").read_text()
                for text in ("Write the parser and the writer.", f"Codex started this job as `{old['job']}`",
                             "it hit its plan's usage limit", "codex.txt", end["commit"][:7],
                             "> The parser works. The writer is next.", f"git diff {before} HEAD"):
                    self.assertIn(text, prompt)
                # Claude sees the partial files, adds its own, and one landing keeps both.
                workdir = Path(new["workdir"])
                self.assertEqual((workdir / "tracked.txt").read_text(), "half done\n")
                (workdir / "claude.txt").write_text(f"claude {mode}\n")
                self.write_transcript(new)
                self.relay("done", new["job"])
                last = self.space.rows()[-1]
                self.assertEqual(last["files_changed"], 1)
                self.relay("land", new["job"])
                self.assertEqual(g.value(self.repo, "rev-list", f"{before}..HEAD").splitlines(),
                                 [last["commit"], end["commit"]])
                self.assertEqual((self.repo / "codex.txt").read_text(), "codex\n")
                # Undo the landing, so that the next mode changes the same files again.
                g.git(self.repo, "reset", "--hard", before)

    def test_a_limit_with_no_other_plan_keeps_the_branch_and_names_the_command(self):
        for action, code in (("wait", 4), ("thread", 3)):
            with self.subTest(action=action):
                answers = [dict(action="run", agent="codex", reasons=[], wait_until=None),
                           dict(action=action, agent=None, reasons=["claude: no room"],
                                wait_until="2026-12-25T14:00:00+05:30")]
                self.route.side_effect = lambda *args, **kwargs: answers.pop(0)
                output = self.run_job("--mode", "worktree", scenario="limit", code=code)
                start, end = self.space.rows()[-2:]
                self.assertIn(f"after 2026-12-25T14:00:00+05:30 with: relay handover {start['job']}", output)
                self.assertIn("claude: no room", output)
                self.assertEqual((end["event"], end["limit"]), ("end", True))
                self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), end["commit"])
                self.assertTrue(Path(start["workdir"]).is_dir())
                # The printed command works once a plan has room.
                self.route.side_effect = None
                self.answer("claude")
                self.relay("handover", start["job"])
                self.assertEqual(self.space.rows()[-2]["continues"], start["job"])

    def test_a_limit_before_any_change_still_hands_over(self):
        self.codex_then_claude()
        self.run_job(scenario="limit-first")
        old, end, new, _ = self.space.rows()
        self.assertEqual((end["commit"], new["base"], new["continues"]), (None, self.base, old["job"]))
        self.assertIn("It left no changes.", (self.root / "jobs" / new["job"] / "prompt.md").read_text())
        self.assertEqual(self.branches(), ["main", new["branch"]])

    def test_a_failed_handover_keeps_the_work_and_the_first_failure(self):
        self.answer("codex")
        self.exhausted.side_effect = KeyError("plans")
        output = self.run_job("--mode", "worktree", scenario="limit", code=1)
        start, end = self.space.rows()
        self.assertIn(LIMIT, output)
        self.assertIn(f"Try again with: relay handover {start['job']}", output)
        self.assertEqual(g.value(self.repo, "rev-parse", start["branch"]), end["commit"])
        self.assertEqual((Path(start["workdir"]) / "codex.txt").read_text(), "codex\n")

    def test_an_expired_lease_interrupts_and_hands_over_uncommitted_work(self):
        self.run_job()
        start, = self.space.rows()
        job, lease = start["job"], instant(start["lease_until"])
        (Path(start["workdir"]) / "claude.txt").write_text("claude\n")
        self.write_transcript(start)
        # No lock and a later boot are both normal while the lease lasts.
        with patch("relay.jobs.boot_time", return_value=lease):
            self.assertIn("claude\trunning", self.relay("status", "--all"))
        self.assertIn("is still running", self.relay("handover", job, code=1))
        with patch("relay.jobs.now", return_value=lease + timedelta(minutes=1)):
            self.assertIn("claude\tinterrupted", self.relay("status", "--all"))
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["detected_by"], end["codex_tokens"], end["claude_tokens"]["input"]),
                         ("interrupted", "status", None, 200))
        self.assertIn("without relay done", end["reason"])
        self.assertTrue((Path(start["workdir"]) / "claude.txt").is_file())

        # Codex takes over, on top of files that nobody had committed yet.
        self.answer("codex")
        self.relay("handover", job, scenario="finish")
        _, _, new, drop, last = self.space.rows()
        self.assertEqual(self.route.call_args.kwargs, {"exclude": ()})
        self.assertEqual((new["agent"], new["continues"], last["job"], last["status"]),
                         ("codex", job, new["job"], "done"))
        self.assertEqual(drop["superseded_by"], new["job"])
        prompt = (self.root / "jobs" / new["job"] / "prompt.md").read_text()
        self.assertIn("A Claude agent started this job", prompt)
        self.assertIn("> Half way there.", prompt)
        self.assertIn("already been landed or dropped", self.relay("handover", job, code=1))
        self.relay("land", new["job"])
        self.assertEqual(((self.repo / "claude.txt").read_text(), (self.repo / "codex.txt").read_text()),
                         ("claude\n", "codex finished\n"))

    def test_done_with_limit_hands_over_and_close_works_any_time(self):
        self.run_job()
        start, = self.space.rows()
        (Path(start["workdir"]) / "claude.txt").write_text("claude\n")
        self.answer("codex")
        self.relay("done", start["job"], "--limit", scenario="finish")
        end, new = self.space.rows()[1:3]
        self.assertEqual((end["status"], end["limit"], new["agent"]), ("failed", True, "codex"))
        self.assertEqual(self.exhausted.call_args.args[1], "claude")
        self.assertEqual(self.route.call_args.kwargs, {"exclude": ("claude",)})

        self.answer("claude")
        self.run_job()
        start = self.space.rows()[-1]
        self.relay("close", start["job"], "--reason", "The agent was stopped")
        end = self.space.rows()[-1]
        self.assertEqual((end["status"], end["reason"]), ("interrupted", "The agent was stopped"))

    def test_old_rows_without_an_agent_are_codex_jobs(self):
        self.answer("codex")
        self.run_job("--mode", "worktree", scenario="fail", code=1)
        rows = self.space.rows()
        for key in ("agent", "route"):
            rows[0].pop(key)
        write_jsonl(self.space.ledger, rows)
        job = rows[0]["job"]
        self.assertIn("build\tcodex\tfailed", self.relay("status", "--all"))
        self.assertIn("is Codex's", self.relay("done", job, code=1))
        # Naming an agent skips the exclusion, and files that Git ignores survive.
        cache = Path(rows[0]["workdir"]) / "cache/data"
        cache.parent.mkdir()
        cache.write_text("downloaded\n")
        self.answer("claude")
        output = self.relay("handover", job, "--agent", "claude")
        new, drop = self.space.rows()[-2:]
        self.assertEqual(self.route.call_args.kwargs, {"agent": "claude"})
        self.assertEqual((new["continues"], drop["superseded_by"], drop["kept_worktree"]),
                         (job, new["job"], rows[0]["workdir"]))
        self.assertIn("worktree remove --force", output)
        self.assertEqual(cache.read_text(), "downloaded\n")
        self.assertEqual(sorted(self.branches()), ["main", new["branch"]])

    def test_only_a_usage_limit_counts_as_one(self):
        self.assertTrue(codex.hit_limit(["Reconnecting", LIMIT]))
        self.assertFalse(codex.hit_limit(["The model `x` does not exist."]))
        self.assertFalse(codex.hit_limit([]))
