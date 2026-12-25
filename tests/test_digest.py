"""Verify relay.digest against temporary session logs, a ledger and Git histories."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from relay import claude, codex
from relay.common import Workspace
from relay.digest import SessionIndex, Window, attribute, load_jobs, metrics
from relay.git import value
from relay.history import history
from support import change_config, clone, command, commit, create_repo, relay_space, write_jsonl


CLOCK = datetime(2026, 12, 2, tzinfo=timezone.utc)
RECENT = CLOCK - timedelta(days=1)
SESSION = "session-one"


def line(kind, at, content, **flags):
    return dict(type=kind, timestamp=at.isoformat(), cwd="/projects/example",
                sessionId=SESSION, message={"content": content}, **flags)


def user(at, content, **flags):
    return line("user", at, content, **flags)


def assistant(at, id_, content="", model="claude-sonnet-4-5", usage=(100, 20, 30, 10)):
    row = line("assistant", at, content)
    row["message"].update(id=id_, model=model, usage=dict(zip(claude.USAGE_FIELDS, usage)))
    return row


def tool(name, id_, **arguments):
    return {"type": "tool_use", "name": name, "id": id_, "input": arguments}


def tool_result(id_, content, **flags):
    # Claude links a user-side tool result to the assistant's tool-use ID.
    return {"type": "tool_result", "tool_use_id": id_, "content": content, **flags}


def event(kind, job, timestamp, **fields):
    return dict(event=kind, job=job, ts=timestamp.isoformat(), **fields)


class DigestTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = relay_space(self, self.base)
        self.space = Workspace(self.root)
        self.projects = self.space.path("claude_projects")
        self.transcript = self.projects / "example" / f"{SESSION}.jsonl"

    def sessions(self):
        return list(claude.scan_sessions(self.projects, self.space.config, RECENT - timedelta(days=1), {SESSION}))

    def test_dedupe_and_weighting_by_api_message(self):
        write_jsonl(self.transcript, [
            user(RECENT, "The first user message."),
            assistant(RECENT, "same-id", [{"type": "thinking", "thinking": "ignored"}]),
            assistant(RECENT, "same-id", "The visible answer."),
            assistant(RECENT, "opus", model="claude-opus-5-5"),
            assistant(RECENT, "haiku", model="claude-haiku-4-5"),
            assistant(RECENT, "unknown", model="other-model"),
            assistant(RECENT, "synthetic", model="<synthetic>", usage=(999, 999, 999, 999)),
        ])
        agents = self.transcript.with_suffix("") / "subagents"
        write_jsonl(agents / "agent-a.jsonl", [assistant(RECENT, "same-id"), assistant(RECENT, "agent-id")])
        session, = self.sessions()
        self.assertEqual(len(session.usage), 5)
        weights = [entry[3] for entry in session.usage]
        self.assertEqual(weights, [106.8, 178, 35.6, 178, 106.8])
        values = metrics(Window(RECENT, CLOCK), [], [session], [])
        self.assertEqual(values["Claude spend (input / cache writes / cache reads / output)"],
                         "500 / 100 / 150 / 50 · 605.2 weighted")
        self.assertEqual(values["Claude spend · claude-sonnet-4-5"], "200 / 40 / 60 / 20 · 213.6 weighted")
        # Copying the transcript into another session cannot bill the same
        # API message twice in the digest.
        write_jsonl(self.transcript.with_name("fork.jsonl"), [assistant(RECENT, "same-id")])
        self.assertEqual(sum(len(sess.usage) for sess in self.sessions()), 5)

    def test_typed_messages_strip_wrappers_ignore_automated_turns_and_redact(self):
        text = [
            user(RECENT, "<system-reminder>automatic</system-reminder>"),
            user(RECENT, "skip meta", isMeta=True),
            user(RECENT, "skip compaction", isCompactSummary=True),
            user(RECENT, "skip sidechain", isSidechain=True),
            user(RECENT, [{"type": "tool_result", "content": "skip tool"},
                          {"type": "text", "text": "skip mixed result"}]),
            user(RECENT, "<command-name>/context</command-name><local-command-stdout>done</local-command-stdout>"),
            user(RECENT, "actual one"),
            assistant(RECENT, "reply", "The answer " + "x" * 500),
            user(RECENT, "First part <system-reminder>hide</system-reminder> second part " + "y" * 800),
            user(RECENT, "API_KEY=example-secret"),
        ]
        write_jsonl(self.transcript, text)
        title = self.transcript.with_suffix("") / "custom-title.json"
        title.parent.mkdir()
        title.write_text(json.dumps({"customTitle": "Custom session title"}))
        session, = self.sessions()
        messages = [entry[2] for entry in session.messages]
        self.assertEqual(session.title, "Custom session title")
        self.assertEqual(messages[0], "actual one")
        self.assertTrue(messages[1].startswith("First part  second part "))
        self.assertEqual(len(messages[1]), 600)
        self.assertEqual(len(session.messages[1][1]), 300)
        self.assertEqual(messages[2], "API_KEY=[redacted]")

    def test_harness_tags_and_notification_lines_are_removed(self):
        # Cover the shipped tags and a local addition, using both transcript
        # text formats and a nested block with angle brackets in an attribute.
        tags = (
            "system-reminder", "task-notification", "ci-monitor-event", "side-sessions-event",
            "command-name", "command-message", "command-args", "local-command-stdout",
            "local-command-stderr", "local-command-caveat", "user-prompt-submit-hook", "local-hook",
        )
        change_config(self.root, harness_tags=[*self.space.config["harness_tags"], "local-hook"])
        self.space = Workspace(self.root)
        write_jsonl(self.transcript, [
            *(user(RECENT, f'<{tag} info="a > b">ignore\nthis</{tag}>') for tag in tags),
            user(RECENT, "[SYSTEM NOTIFICATION background task finished]"),
            user(RECENT, [
                {"type": "text", "text": "Keep this\n[SYSTEM NOTIFICATION background task finished]"},
                {"type": "text", "text": (
                    '<task-notification>outer<task-notification id="inner">inner</task-notification>'
                    'outer</task-notification><local-hook />Keep that <literal>markup</literal>'
                )},
            ]),
        ])
        session, = self.sessions()
        self.assertEqual([entry[2] for entry in session.messages], ["Keep this\nKeep that <literal>markup</literal>"])

    def test_card_answers_use_paired_tools_and_the_user_excerpt_limit(self):
        # One card predates the scan window. A regular tool with the same
        # result prefix and a failed card should both stay out of the digest.
        earlier = RECENT - timedelta(days=3)
        choice_time = RECENT + timedelta(minutes=1)
        long_time = RECENT + timedelta(minutes=2)
        write_jsonl(self.transcript, [
            user(earlier, "First typed prompt"),
            assistant(earlier, "ask-first", [tool("AskUserQuestion", "choice")]),
            assistant(RECENT, "ask-more", [
                {"type": "text", "text": "A question for you."},
                tool("AskUserQuestion", "long"), tool("Bash", "unrelated"), tool("AskUserQuestion", "failed"),
            ]),
            user(RECENT, [tool_result("unrelated", "The user answered: wrong tool")]),
            user(RECENT, [tool_result("failed", "The user answered: failed card", is_error=True)]),
            user(RECENT, [tool_result("missing", "The user answered: unknown card")]),
            user(choice_time, [tool_result("choice", [
                {"type": "text", "text": 'The user answered: "Legacy question"="Legacy choice", '
                 '"Second question"="Second choice". You can continue.'},
            ])]),
            user(long_time, [tool_result("long", 'Your questions have been answered: "Card question"="placeholder".')],
                 sourceToolAssistantUUID="assistant-uuid", toolUseResult={"answers": {
                     "Card question": ["One", "Two"], "Long response": "API_KEY=example-secret " + "x" * 800,
                 }}),
        ])
        session, = claude.scan_sessions(self.projects, self.space.config, RECENT, set())
        first, second = session.answers
        self.assertEqual(first, (choice_time, "A question for you.", "Legacy choice\nSecond choice"))
        self.assertEqual(second[:2], (long_time, ""))
        self.assertTrue(second[2].startswith("One, Two\nAPI_KEY=[redacted] "))
        self.assertEqual(len(second[2]), 600)
        self.assertEqual(SessionIndex.from_session(session).users, [])

        with patch("relay.digest.now", return_value=CLOCK):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        self.assertIn("(answer) Legacy choice Second choice", output)
        self.assertIn("(answer) One, Two API_KEY=[redacted] ", output)
        self.assertLess(output.index("(answer) One, Two"), output.index("(answer) Legacy choice"))
        for machine_text in ("Legacy question", "Card question", "wrong tool", "failed card", "unknown card"):
            self.assertNotIn(machine_text, output)

    def test_untitled_sessions_use_the_first_real_prompt_or_the_id(self):
        # An older real prompt still titles a session that has recent activity.
        earlier = RECENT - timedelta(days=5)
        prompt = "API_KEY=example-secret " + "first request " * 10
        write_jsonl(self.transcript, [
            user(earlier, "<task-notification>automatic</task-notification>"),
            user(earlier, "automatic summary", isCompactSummary=True),
            user(earlier, prompt + "<system-reminder>hidden</system-reminder>"),
            user(RECENT, "Follow-up in the window"),
        ])
        write_jsonl(self.transcript.with_name("no-prompt.jsonl"), [
            user(RECENT, "[SYSTEM NOTIFICATION event]"), assistant(RECENT, "no-prompt"),
        ])
        sessions = {session.session_id: session for session in
                    claude.scan_sessions(self.projects, self.space.config, RECENT, set())}
        expected = ("API_KEY=[redacted] " + "first request " * 10)[:60]
        self.assertEqual(sessions[SESSION].title, expected)
        self.assertEqual([entry[2] for entry in sessions[SESSION].messages], ["Follow-up in the window"])
        self.assertEqual(sessions["no-prompt"].title, "no-prompt")

    def test_writes_that_changed_nothing_are_not_counted(self):
        # A refused or failed edit and a refused command wrote nothing. A command that failed by itself may have.
        heredoc = "cat > src/{}.py <<'EOF'\nx\nEOF"
        write_jsonl(self.transcript, [
            user(RECENT, "Build it"),
            assistant(RECENT, "calls", [
                tool("Write", "refused", file_path="src/refused.py", content="x\n" * 90),
                tool("Edit", "failed", file_path="src/failed.py", new_string="x\n" * 9),
                tool("Write", "good", file_path="src/good.py", content="x\n" * 7),
                tool("Bash", "stopped", command=heredoc.format("stopped")),
                tool("Bash", "crashed", command=heredoc.format("crashed")),
            ]),
            user(RECENT, [
                tool_result("refused", "relay gate: 0 of 40 code lines used", is_error=True),
                tool_result("failed", "String to replace not found", is_error=True),
                tool_result("good", "File created"),
                tool_result("stopped", "relay gate: 0 of 40 code lines used", is_error=True),
                tool_result("crashed", "Exit code 1", is_error=True),
            ]),
        ])
        written = {Path(path).name: count for _, path, count, _, _ in self.sessions()[0].writes}
        self.assertEqual(written, {"good.py": 7, "crashed.py": 1})

    def test_visual_paths_count_toward_visual_lines_and_stay_out_of_miss_rows(self):
        # Use each package glob, including a docs extension under brand and a
        # shallow relative path with no working directory.
        paths = (
            "repo/design/screens/kit/model.json", "repo/brand/kit/readme.md",
            "repo/pieces/nested/Makefile", "repo/site/export.sh", "brand/logo.py",
        )
        visual = assistant(RECENT, "visual-writes", [
            tool("Write", f"visual-{i}", file_path=path, content="line\n" * 50) for i, path in enumerate(paths)
        ])
        visual.pop("cwd")
        write_jsonl(self.transcript, [user(RECENT, "Visual work only"), visual])
        write_jsonl(self.transcript.with_name("mixed.jsonl"), [
            user(RECENT, "Backend and a visual piece"),
            assistant(RECENT, "mixed-writes", [
                tool("Write", "core", file_path="src/core.py", content="x\n" * 45),
                tool("Write", "site", file_path="site/build.js", content="y\n" * 500),
            ]),
        ])
        with patch("relay.digest.now", return_value=CLOCK):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        self.assertIn("Claude-written lines · visual (UI and design pieces) | 750", output)
        self.assertIn("Claude-written lines · docs | 0", output)
        self.assertIn("Claude-written lines · other code | 45", output)
        misses = output.split("## Delegation misses")[1].split("## User messages")[0]
        self.assertNotIn("Visual work only", misses)
        self.assertIn("Backend and a visual piece | example | 45 | /projects/example/src/core.py (45)", misses)
        self.assertNotIn("site/build.js", misses)

    def test_attribution_uses_previous_event_or_last_user_and_verdict_session(self):
        def when(minutes):
            return RECENT + timedelta(minutes=minutes)

        # After the previous verdict at t=5, job B starts at t=8, then ends
        # at t=10. Its reviewer in a different session records a fix at t=15.
        write_jsonl(self.transcript, [
            user(when(0), "Initial request"),
            assistant(when(0.5), "brief-a", usage=(1, 0, 0, 0)),
            assistant(when(2), "during-run-a", usage=(16, 0, 0, 0)),
            assistant(when(4), "review-a", usage=(2, 0, 0, 0)),
            assistant(when(6), "after-previous", usage=(4, 0, 0, 0)),
            assistant(when(8), "at-start", usage=(8, 0, 0, 0), model="claude-opus-5-5"),
            assistant(when(9), "during-run-b", usage=(16, 0, 0, 0)),
            assistant(when(12), "different-session", usage=(32, 0, 0, 0)),
            user(when(17), "New typed request"),
            assistant(when(18), "new-brief", usage=(64, 0, 0, 0)),
        ])
        write_jsonl(self.transcript.with_name("review.jsonl"), [
            assistant(when(9), "before-end", usage=(80, 0, 0, 0)),
            assistant(when(10), "at-end", usage=(1, 2, 3, 4)),
            assistant(when(15), "at-verdict", usage=(10, 0, 0, 0)),
            assistant(when(16), "after-verdict", usage=(40, 0, 0, 0)),
        ])
        rows = [
            dict(event="keep", ts=when(0.75).isoformat(), claude_session=SESSION, reason="small", lines=20),
            event("start", "a", when(1), claude_session=SESSION),
            event("end", "a", when(3), codex_tokens={"input": 10, "cached": 3, "output": 4, "reasoning": 2}),
            event("verdict", "a", when(5), verdict="accepted", claude_session=SESSION),
            event("start", "b", when(8), claude_session=SESSION),
            event("end", "b", when(10), codex_tokens={"input": 22, "cached": 6, "output": 4, "reasoning": 1}),
            event("verdict", "b", when(15), verdict="fixed", claude_session="review"),
            event("start", "c", when(19), claude_session=SESSION),
        ]
        jobs = load_jobs(rows)
        sessions = self.sessions()
        attribute(jobs, rows, {sess.session_id: SessionIndex.from_session(sess) for sess in sessions})
        self.assertEqual([(job.brief, job.review) for job in jobs], [(1, 2), (12, 20), (64, None)])
        values = metrics(Window(RECENT, CLOCK), jobs, sessions, [])
        self.assertEqual(values["Claude brief tokens/job (median / total)"], "12 / 77")
        self.assertEqual(values["Claude review tokens/job (median / total)"], "11 / 22")
        self.assertEqual(values["Claude rework tokens/job (median / total)"], "20 / 20")
        self.assertEqual(values["Claude brief weighted tokens/job (median / total)"], "10.4 / 49.4")
        self.assertEqual(values["Claude review weighted tokens/job (median / total)"], "10.7 / 21.5")
        self.assertEqual(values["Claude rework weighted tokens/job (median / total)"], "20.3 / 20.3")
        self.assertEqual(values["Codex tokens/job (median / total)"], "20 / 40")
        self.assertEqual(values["First-pass accept rate"], "50.0%")

    def test_digest_counts_legacy_jobs_on_mac_and_omits_cloud_token_counts(self):
        # A historical start has no where field. A cloud end has no local usage.
        fields = {"repo": "/projects/example", "class": "backend"}
        write_jsonl(self.space.ledger, [
            event("start", "mac-job", RECENT, **fields),
            event("end", "mac-job", RECENT, status="done", codex_tokens={"input": 10, "output": 8}),
            event("start", "cloud-job", RECENT, where="codex-cloud", **fields),
            event("end", "cloud-job", RECENT, status="done", codex_tokens=None),
        ])
        with patch("relay.digest.now", return_value=CLOCK):
            code, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("Cloud jobs have no Codex token counts.", output)
        self.assertIn("| Jobs on mac | 1 | 1 | 0 |", output)
        self.assertIn("| Jobs on codex-cloud | 1 | 1 | 0 |", output)
        self.assertIn("| Codex tokens/job (median / total) | 18 / 18 |", output)
        self.assertIn("| Codex input tokens/job (median / total) | 10 / 10 |", output)
        self.assertIn("| mac-job | example | backend | done | — | — | 18 | — / — | — / — | — | mac |", output)
        self.assertIn("| cloud-job | example | backend | done | — | — | — | — / — | — / — | — | codex-cloud |", output)

    def test_digest_keeps_claude_jobs_out_of_codex_token_counts(self):
        # An older relay that recovers a Claude job writes zeros for Codex tokens.
        fields = {"repo": "/projects/example", "class": "backend"}
        zeros = dict.fromkeys(("input", "cached", "output", "reasoning"), 0)
        used = dict(input=5, cache_write=0, cache_read=0, output=1, weighted=10)
        write_jsonl(self.space.ledger, [
            event("start", "codex-job", RECENT, agent="codex", **fields),
            event("end", "codex-job", RECENT, status="done", codex_tokens={"input": 10, "output": 8}),
            event("start", "claude-job", RECENT, agent="claude", where="mac", **fields),
            event("end", "claude-job", RECENT, status="done", codex_tokens=None, claude_tokens=used),
            event("start", "recovered", RECENT, agent="claude", where="mac", **fields),
            event("end", "recovered", RECENT, status="interrupted", codex_tokens=zeros),
            event("start", "waiting", RECENT, agent="claude", where="mac", **fields),
        ])
        with patch("relay.digest.now", return_value=CLOCK):
            code, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("| Codex tokens/job (median / total) | 18 / 18 |", output)
        self.assertIn("| claude-job | example | backend | done | — | — | — |", output)
        self.assertIn("| Job outcomes (done / failed / stalled / interrupted / running) | 2 / 0 / 0 / 1 / 1 |", output)

    def test_digest_counts_claude_cloud_jobs_beside_the_other_machines(self):
        fields = {"repo": "/projects/example", "class": "backend"}
        used = dict(input=500, cache_write=0, cache_read=0, output=100, weighted=1000)
        write_jsonl(self.space.ledger, [
            event("start", "codex-job", RECENT, agent="codex", where="codex-cloud", **fields),
            event("start", "claude-job", RECENT, agent="claude", where="claude-cloud", **fields),
            event("end", "claude-job", RECENT, status="done", codex_tokens=None, claude_tokens=used),
        ])
        with patch("relay.digest.now", return_value=CLOCK):
            code, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual((code, errors), (0, ""))
        for machine, count in (("mac", 0), ("codex-cloud", 1), ("claude-cloud", 1)):
            self.assertIn(f"| Jobs on {machine} | {count} | {count} | 0 |", output)
        self.assertIn("| Codex tokens/job (median / total) | — / 0 |", output)
        self.assertIn("| claude-job | example | backend | done | — | — | — | — / — | — / — | — | claude-cloud |", output)

    def stays(self, *starts):
        """Run the digest on these start rows and return the whole output and the lines of the reasons section.

        Each row is (job, fields) or (job, fields, time). Every job gets an end row, so the digest has none to recover.
        """
        rows = []
        for job, fields, *at in starts:
            at = at[0] if at else RECENT
            rows.append(event("start", job, at, repo="/projects/example", **{"class": "backend"}, **fields))
            rows.append(event("end", job, at, status="done"))
        write_jsonl(self.space.ledger, rows)
        with patch("relay.digest.now", return_value=CLOCK):
            code, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual((code, errors), (0, ""))
        # The section sits between the metrics, which count jobs per machine, and the list of jobs.
        before, _, after = output.partition("\n## Why jobs stayed on this computer\n\n")
        self.assertTrue(before.splitlines()[-1].startswith("| Unprompted handoff rate |"))
        return output, after.partition("\n## Jobs since the cutoff\n")[0].splitlines()

    def test_reasons_for_staying_come_from_the_kind_the_text_or_neither(self):
        def mac(reason, **fields):
            return dict(where="mac", where_reasons=[f"mac: {reason}", "codex-cloud: skipped"], **fields)

        later = RECENT + timedelta(minutes=1)
        _, lines = self.stays(
            # Two details of one kind share a row. The newest job is the example, whatever the ledger's order.
            ("kind-new", mac("required by the job (system: a window)", needs_mac="system: a window"), later),
            ("kind-old", mac("required by the job (system: signs: the app)", needs_mac="system: signs: the app")),
            # A null kind falls back to the reason. An old reason loses only its outer wrapper.
            ("short", mac("selected for a 1-minute job", needs_mac=None)),
            ("wrapped", mac("required by the job (Blood (0.0.19) lives here)")),
            # Rows from before placement have neither field. An empty list says as little.
            ("ancient-a", {}), ("ancient-b", {}), ("ancient-c", {"where": "mac", "where_reasons": []}),
            # Cloud jobs stay out, also when they carry a kind or a reason for the Mac.
            ("codex-away", dict(mac("skipped"), where="codex-cloud")),
            ("claude-away", dict(mac("skipped"), where="claude-cloud", needs_mac="device: Simulator")),
        )
        # The largest count comes first, and equal counts follow the reason's text.
        self.assertEqual(lines, [
            "| Reason | Jobs | Example job |", "| --- | --- | --- |",
            "| not recorded | 3 | ancient-c |",
            "| system | 2 | kind-new |",
            "| Blood (0.0.19) lives here | 1 | wrapped |",
            "| selected for a 1-minute job | 1 | short |",
        ])

    def test_reasons_for_staying_fit_one_cell_of_80_characters(self):
        def mac(reason):
            return {"where": "mac", "where_reasons": [f"mac: {reason}"]}

        _, lines = self.stays(
            # A line break is the only difference between these two, so they are one reason.
            ("broken", mac("required by the job (tools | that\nneed <this> Mac)")),
            ("joined", mac("required by the job (tools | that need <this> Mac)")),
            # The cut comes after the wrapper is gone, and texts that match up to it count together.
            ("long-a", mac(f"required by the job ({'x' * 80}a)")), ("long-b", mac("x" * 80 + "b")),
            ("exact", mac("y" * 80)),
        )
        self.assertEqual(lines[2:], [
            "| tools \\| that need &lt;this&gt; Mac | 2 | joined |",
            f"| {'x' * 80} | 2 | long-b |",
            f"| {'y' * 80} | 1 | exact |",
        ])

    def test_reasons_for_staying_say_none_when_no_job_in_the_window_stayed(self):
        # A job on this computer before the cutoff belongs to an earlier digest.
        cases = {"no jobs": (), "only cloud jobs": (("away", {"where": "codex-cloud"}),),
                 "an earlier job": (("earlier", {"where": "mac"}, RECENT - timedelta(hours=1)),)}
        for name, starts in cases.items():
            with self.subTest(name):
                self.assertEqual(self.stays(*starts)[1], ["None."])

    def test_reasons_for_staying_keep_a_full_digest_under_its_size_limit(self):
        # Fill the digest with messages alone, then add more reasons than it can hold.
        write_jsonl(self.transcript, [user(RECENT + timedelta(minutes=i), "🚀" * 600) for i in range(150)])
        for count in (0, 300):
            with self.subTest(jobs=count):
                output, lines = self.stays(*(
                    (f"job-{i:03}", {"where": "mac", "where_reasons": [f"mac: {i:03} " + "🚀" * 90]})
                    for i in range(count)))
                self.assertLessEqual(len(output.encode("utf-8")), self.space.config["max_digest_bytes"])
                self.assertIn("Additional entries omitted", output)
                # Only whole rows appear.
                self.assertTrue(lines == ["None."] if not count else all(line.endswith(" |") for line in lines))

    def test_digest_counts_interrupted_jobs_without_counting_their_verdicts_or_rework(self):
        start = RECENT + timedelta(minutes=1)
        end = start + timedelta(minutes=1)
        verdict = end + timedelta(minutes=1)
        write_jsonl(self.transcript, [
            user(RECENT, "Start the interrupted job"),
            assistant(start, "brief", usage=(20, 0, 0, 0)),
            assistant(end, "review", usage=(40, 0, 0, 0)),
        ])
        fields = {"repo": "/projects/example", "class": "backend"}
        write_jsonl(self.space.ledger, [
            event("start", "done", start, **fields),
            event("end", "done", end, status="done"),
            event("verdict", "done", verdict, verdict="accepted"),
            event("start", "failed", start, **fields),
            event("end", "failed", end, status="failed"),
            event("start", "interrupted", start, claude_session=SESSION, **fields),
        ])
        events = self.root / "jobs/interrupted/events.jsonl"
        write_jsonl(events, [
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 8}},
        ])
        last_activity = start.timestamp() + 15
        os.utime(events, (last_activity, last_activity))
        # Run the digest before the verdict so it supplies the interrupted end.
        with patch("relay.digest.now", return_value=CLOCK), patch("relay.common.now", return_value=end), patch(
            "relay.jobs.boot_time", return_value=start + timedelta(seconds=10)
        ):
            result, _, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        recovered = self.space.rows()[-1]
        self.assertEqual((recovered["job"], recovered["status"], recovered["detected_by"]),
                         ("interrupted", "interrupted", "digest"))
        self.space.record("verdict", "interrupted", ts=verdict.isoformat(), verdict="redone")
        with patch("relay.digest.now", return_value=CLOCK):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        self.assertIn("| Job outcomes (done / failed / stalled / interrupted / running) | 1 / 1 / 0 / 1 / 0 |"
                      " 1 / 1 / 0 / 1 / 0 | 0 / 0 / 0 / 0 / 0 |\n| Jobs accepted | 1 |", output)
        self.assertIn("| Jobs fixed | 0 |", output)
        self.assertIn("| Jobs redone | 0 |", output)
        self.assertIn("| First-pass accept rate | 100.0% |", output)
        self.assertIn("| Claude rework tokens/job (median / total) | — / 0 |", output)
        self.assertIn("| Claude rework weighted tokens/job (median / total) | — / 0 |", output)
        self.assertIn("| Claude brief tokens/job (median / total) | 20 / 20 |", output)
        self.assertIn("| Claude review tokens/job (median / total) | 40 / 40 |", output)
        self.assertIn("| Codex tokens/job (median / total) | 18 / 18 |", output)
        self.assertIn("| interrupted | example | backend | interrupted | redone | 15 | 18 | 20 / 40 | 12 / 24 | — |",
                      output)

    def test_digest_sections_writes_steward_exclusion_and_mark(self):
        noise = [tool("Write", f"temp-{i}", file_path=path, content="ignore\n" * 100)
                 for i, path in enumerate(("/tmp/file.py", "/private/tmp/file.py", "~/.claude/file.py"))]
        write_jsonl(self.transcript, [
            user(RECENT, "First typed message"),
            assistant(RECENT, "tools", [
                tool("Edit", "edit", file_path="app.tsx", new_string="x\ny\n", old_string="z\n"),
                tool("MultiEdit", "multi", file_path="readme.md", edits=[{"new_string": "a\nb"}, {"new_string": "c"}]),
                tool("Write", "write", file_path="core.py", content="x = 1\n" * 41),
                tool("NotebookEdit", "notebook", notebook_path="notes.ipynb", new_source="a\nb\n"),
                *noise,
            ], usage=(20, 0, 0, 0)),
            user(RECENT + timedelta(minutes=1), "Last typed message"),
        ])
        write_jsonl(self.transcript.with_name("steward.jsonl"), [
            user(RECENT, "[relay-steward] internal text"),
            assistant(RECENT, "steward", "internal reply", usage=(40, 0, 0, 0)),
        ])
        write_jsonl(self.root / "ledger.jsonl", [
            event("start", "fixture-job", RECENT + timedelta(seconds=1), repo="/projects/example",
                  claude_session=SESSION, **{"class": "backend"}),
            event("end", "fixture-job", RECENT + timedelta(seconds=2), status="done", duration_s=1,
                  codex_tokens={"input": 10, "output": 8, "cached": 3, "reasoning": 2}),
        ])
        output = self.root / "digest.md"
        with patch("relay.digest.now", return_value=CLOCK):
            result, _, errors = command(self.root, "digest", "--since", "last", "--out", output, "--mark")
        self.assertEqual(result, 0, errors)
        content = output.read_text()
        self.assertIn("Claude spend · steward | 40 / 0 / 0 / 0 · 24 weighted", content)
        self.assertIn("Claude-written lines · visual (UI and design pieces) | 2", content)
        self.assertIn("Claude-written lines · docs | 3", content)
        self.assertIn("Claude-written lines · other code | 43", content)
        self.assertIn("fixture-job | example | backend | done | — | 1 | 18 | 20 / —", content)
        self.assertIn("core.py (41), /projects/example/notes.ipynb (2)", content)
        # The first prompt also appears as the session title. Compare the
        # message cells at the ends of the rows.
        self.assertLess(content.index(" | Last typed message |\n"), content.index(" | First typed message |\n"))
        self.assertNotIn("internal text", content)
        self.assertNotIn("internal reply", content)
        sections = ["## Metrics", "## Why jobs stayed on this computer", "## Jobs", "## Decisions",
                    "## Delegation misses", "## User messages"]
        self.assertEqual(sorted(sections, key=content.index), sections)
        self.assertEqual(json.loads(self.space.path("steward_state").read_bytes()), {"last_run": CLOCK.isoformat()})
        with patch("relay.digest.now", return_value=CLOCK + timedelta(days=1)):
            result, second, errors = command(self.root, "digest", "--since", "last")
        self.assertEqual(result, 0, errors)
        self.assertNotIn("Last typed message", second)
        self.assertIn(f"Since {CLOCK:%Y-%m-%d %H:%M:%S UTC}", second)

    def test_decisions_outcomes_shell_classification_and_window_metrics(self):
        before = CLOCK - timedelta(days=20)
        previous = CLOCK - timedelta(days=8)
        start = RECENT + timedelta(minutes=1)
        write_jsonl(self.transcript.with_name("unprompted.jsonl"), [
            user(before, "Independent handoff"),
            user(before, "<system-reminder>Codex</system-reminder>"),
            user(previous + timedelta(minutes=1), "Mentioned Codex after the first job"),
        ])
        write_jsonl(self.transcript.with_name("mentioned.jsonl"), [
            user(before, "Earlier mention"),
            user(before + timedelta(seconds=1), "x" * 650 + " API_KEY=sample-secret Ask CoDeX about the build " + "y" * 200),
            user(RECENT, "Try relay now"),
        ])
        write_jsonl(self.transcript.with_name("kept.jsonl"), [
            user(RECENT, "Recorded reason"),
            assistant(RECENT, "kept", [tool("Write", "kept-file", file_path="lib.py", content="x\n" * 40)]),
        ])
        write_jsonl(self.transcript.with_name("undecided.jsonl"), [user(RECENT, "Shell code")])
        script = ""
        shell_paths = ("src/core.py", "docs/readme.md", "brand/logo.py", "/tmp/out.py", "/private/tmp/out.py",
                       "/var/folders/out.py", "/private/var/folders/out.py", "~/.claude/out.py", "scratchpad/out.py")
        for path in shell_paths:
            script += f"cat > {path} <<END\n" + "line\n" * 40 + "END\n"
        # The parent's decision includes subagent code, but subagent prompts do not count as mentions.
        write_jsonl(self.transcript.with_name("undecided") / "subagents/child.jsonl", [
            user(RECENT, "Ask relay"), assistant(RECENT, "subagent-shell", [tool("Bash", "shell", command=script)]),
        ])
        # A script alone can create an opportunity. The earlier window also
        # shows its own route count even when it falls short of the threshold.
        python = "python3 - <<'E'\nopen('script.py', 'w')\n"
        write_jsonl(self.transcript.with_name("python.jsonl"), [
            user(previous, "Inline edit"),
            assistant(previous, "earlier-script", [tool("Bash", "python-old", command=python + "# pad\n" * 9 + "E")]),
            assistant(RECENT, "recent-script", [tool("Bash", "python-new", command=python + "# pad\n" * 81 + "E")]),
        ])
        write_jsonl(self.transcript.with_name("steward.jsonl"), [user(RECENT, "[relay-steward] Steward")])

        def job(id_, session, timestamp):
            return event("start", id_, timestamp, claude_session=session, repo="/project", **{"class": "backend"})

        rows = [job("first", "unprompted", previous), job("second", "unprompted", start),
                job("third", "mentioned", start), job("steward-job", "steward", start)]
        rows.extend(dict(event="keep", ts=start.isoformat(), claude_session=session, reason=reason, lines=40)
                    for session, reason in (("unprompted", "small"), ("kept", "taste"), ("kept", "judgement"),
                                            ("ignored", "accounts")))
        write_jsonl(self.space.ledger, rows)
        # These fixture starts represent jobs still running on the same boot.
        with patch("relay.digest.now", return_value=CLOCK), patch("relay.jobs.boot_time", return_value=before):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        detail = output.split("## Decisions\n")[1].split("## Delegation misses")[0]
        self.assertIn("| Independent handoff | 0 | 1 | small | handed off, unprompted | — |", detail)
        self.assertIn("| Recorded reason | 40 | 0 | taste, judgement | kept, with a reason | — |", detail)
        self.assertIn("| Shell code | 40 | 0 | — | no decision | — |", detail)
        self.assertIn("| Inline edit | 41 | 0 | — | no decision | — |", detail)
        mention = next(line for line in detail.splitlines() if "Earlier mention" in line)
        self.assertIn("| Earlier mention | 0 | 1 | — | handed off, after a mention |", mention)
        self.assertIn("API_KEY=[redacted] Ask CoDeX", mention)
        self.assertLessEqual(len(mention.split(" | ")[-1].removesuffix(" |")), 160)
        self.assertNotIn("sample-secret", output)
        self.assertNotIn("Steward", detail)
        self.assertNotIn("accounts", detail)
        for row in ("Opportunities | 5 | 5 | 1", "Handed off, unprompted | 1 | 1 | 1",
                    "Handed off, after a mention | 1 | 1 | 0", "Kept, with a reason | 1 | 1 | 0",
                    "No decision | 2 | 2 | 0", "Unprompted handoff rate | 20.0% | 20.0% | 100.0%",
                    "Other code · edit tools | 40 | 40 | 0", "Other code · shell heredocs | 40 | 40 | 0",
                    "Other code · inline Python scripts | 41 | 41 | 5"):
            self.assertIn(f"| {row} |", output)
        self.assertIn("Inline Python edit line counts are estimates.", output)
        self.assertIn("Claude-written lines · docs | 40", output)
        self.assertIn("Claude-written lines · visual (UI and design pieces) | 40", output)
        self.assertIn("Claude-written lines · other code | 121", output)

    def test_a_brief_from_another_session_is_not_shomo_asking(self):
        # Only the opening message can be a brief; a typed reminder after it still counts.
        brief = "Background (from the session that started this one): load the relay skill first."
        write_jsonl(self.transcript.with_name("briefed.jsonl"), [user(RECENT, brief)])
        # A "Task" label from the session tools is a brief too.
        write_jsonl(self.transcript.with_name("tasked.jsonl"), [
            user(RECENT, "Task (from the session that started this one): " + brief)])
        write_jsonl(self.transcript.with_name("reminded.jsonl"), [
            user(RECENT, brief), user(RECENT + timedelta(seconds=1), "Give this to Codex")])
        start = RECENT + timedelta(minutes=1)
        write_jsonl(self.space.ledger, [
            event("start", name, start, claude_session=name, repo="/project", **{"class": "build"})
            for name in ("briefed", "tasked", "reminded")])
        with patch("relay.digest.now", return_value=CLOCK), \
                patch("relay.jobs.boot_time", return_value=RECENT - timedelta(days=1)):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        self.assertIn("handed off, unprompted | (brief from another session) ", output)
        self.assertIn("handed off, after a mention | Give this to Codex |", output)
        self.assertEqual(output.count("(brief from another session)"), 2)
        self.assertIn("| Unprompted handoff rate | 66.7% |", output)

    def test_digest_caps_utf8_bytes_and_keeps_newest_messages(self):
        write_jsonl(self.transcript, [
            user(RECENT + timedelta(minutes=i), f"message {i:03} " + "🚀" * 590) for i in range(200)
        ])
        with patch("relay.digest.now", return_value=CLOCK):
            result, output, errors = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertEqual(result, 0, errors)
        self.assertLess(len(output.encode("utf-8")), 60000)
        self.assertIn(" | — | message 199 ", output)
        self.assertNotIn(" | — | message 000 ", output)
        self.assertIn("Additional entries omitted", output)
        change_config(self.root, max_messages=2)
        with patch("relay.digest.now", return_value=CLOCK):
            _, output, _ = command(self.root, "digest", "--since", RECENT.isoformat())
        self.assertIn(" | — | message 199 ", output)
        self.assertIn(" | — | message 198 ", output)
        self.assertNotIn(" | — | message 197 ", output)

    def test_codex_usage_stdout_and_matching_rollout_and_newest_rates(self):
        thread = "00000000-0000-0000-0000-000000000000"
        events = self.root / "events.jsonl"
        write_jsonl(events, [
            {"type": "thread.started", "thread_id": thread},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 15}},
        ])
        sessions = self.space.path("codex_sessions")
        usage = {"input_tokens": 102, "cached_input_tokens": 22, "output_tokens": 17, "reasoning_output_tokens": 5}
        primary = {"used_percent": 11.5, "window_minutes": 300, "resets_at": 1796175600}
        secondary = {"used_percent": 44, "window_minutes": 10080, "resets_at": 1796175600}
        rollout = sessions / "2026/11/rollout-x-{}.jsonl".format(thread)
        payload = {"type": "token_count", "info": {"total_token_usage": usage},
                   "rate_limits": {"primary": primary, "secondary": secondary, "credits": {"secret": "ignored"}}}
        write_jsonl(rollout, [{"type": "event_msg", "payload": payload}] * 2)
        older = sessions / "2026/11/rollout-old.jsonl"
        write_jsonl(older, [])
        os.utime(older, (1, 1))
        self.assertEqual(codex.usage(events, sessions), dict(input=100, cached=20, output=15, reasoning=5))
        self.assertEqual(codex.rate_limits(sessions), {"primary": primary, "secondary": secondary})
        self.assertIn("11.5% used, 300 min, resets", codex.format_rate(primary))
        write_jsonl(events, [{"type": "thread.started", "thread_id": thread}, {"type": "turn.failed"}])
        self.assertEqual(codex.usage(events, sessions), dict(input=102, cached=22, output=17, reasoning=5))

    def test_rate_limits_skip_placeholders_and_fill_both_windows(self):
        sessions = self.space.path("codex_sessions")
        rows = [
            {"primary": {"used_percent": 71}, "secondary": {"used_percent": 9}},
            {"primary": {"used_percent": 0}, "secondary": None},
            {"limit_id": "premium", "primary": None, "secondary": None},
        ]
        for index, rates in enumerate(rows, 1):
            path = sessions / f"rollout-{index}.jsonl"
            write_jsonl(path, [{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rates}}])
            os.utime(path, (index, index))
        self.assertEqual(codex.rate_limits(sessions), {"primary": {"used_percent": 0}, "secondary": {"used_percent": 9}})

    def test_git_share_parses_trailers_dedupes_and_omits_merges_and_exclusions(self):
        repo = create_repo(self.root / "dev-home")
        (repo / "work.py").write_text("one\ntwo\n")
        commit(repo, "Initial work")
        # Run the log parser through a commit whose diff has no numstat records.
        commit(repo, "Empty")
        value(repo, "switch", "-c", "feature")
        (repo / "work.py").write_text("one\nchanged\n")
        (repo / "package-lock.json").write_text("generated\n" * 100)
        (repo / "pkg/build").mkdir(parents=True)
        (repo / "pkg/build/output.js").write_text("compiled\n" * 100)
        (repo / "binary.bin").write_bytes(b"\0binary")
        commit(repo, "Real delegated job", "Relay-Job: job-a")
        value(repo, "switch", "main")
        (repo / "other.py").write_text("own work\n")
        commit(repo, "Relay-Job: in the subject")
        value(repo, "merge", "--no-commit", "--no-ff", "feature")
        (repo / "merge-only.py").write_text("merge work\n" * 100)
        commit(repo, "Merge branch feature")
        # The same commits in a separate repository should be counted once.
        copied = clone(repo, self.base / "cloned checkout")
        settings = self.space.path("index_settings")
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"permissions": {"additionalDirectories": [
            str(repo), str(copied), str(self.base / "missing checkout"),
        ]}}))
        horizon = datetime.now(timezone.utc)
        commits = list(history(settings, horizon - timedelta(minutes=30), self.space.config["line_ignore_globs"]))
        self.assertCountEqual([(count, tagged) for _, count, tagged in commits],
                              [(2, False), (0, False), (2, True), (1, False)])
        self.assertEqual(metrics(Window(horizon - timedelta(hours=1), horizon + timedelta(minutes=1)),
                                 [], [], commits)["Codex share of committed lines"], "40.0% (2 / 5)")
        # The same trailer on a job that Claude did adds nothing to Codex's share.
        by_claude = history(settings, horizon - timedelta(minutes=30), (), {"job-a"})
        self.assertFalse(any(tagged for _, _, tagged in by_claude))
