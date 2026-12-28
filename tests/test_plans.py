"""Tests for relay/plans.py: the choice between plans, and what it reads and stores."""

import io
import json
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from relay import plans
from relay.common import RelayError, Workspace, now
from support import codex_login, command, commit, create_repo, no_codex, relay_space


def plan(five=0, week=0, five_hours=5, week_hours=100, t=0, **changes):
    # One plan's state, with room for work unless a test says otherwise.
    state = dict(windows={"5h": dict(used=five, resets_at=t + five_hours * 3600),
                          "week": dict(used=week, resets_at=t + week_hours * 3600)},
                 cost={"5h": 10, "week": 2}, own={"5h": 0, "week": 0}, margin={"5h": 0, "week": 0},
                 running=0, accept=None)
    return {**state, **changes}


class Choice(unittest.TestCase):
    def test_takes_the_plan_that_would_lose_more(self):
        # The state of both plans at noon on 2026-12-25.
        state = dict(codex=plan(60, 90, week_hours=45), claude=plan(25, 32, week_hours=14.5))
        self.assertEqual(plans.choose(state, 0)["agent"], "claude")
        # After Codex's week resets and Claude's is mostly spent, it turns round.
        state = dict(codex=plan(0, 0, week_hours=168), claude=plan(25, 80, week_hours=100))
        self.assertEqual(plans.choose(state, 0)["agent"], "codex")

    def test_near_tie_goes_to_the_better_reviewed_plan(self):
        state = dict(codex=plan(accept=0.9), claude=plan(week=10, accept=0.5))
        self.assertEqual(plans.choose(state, 0)["agent"], "codex")
        state = dict(codex=plan(week=10, accept=0.5), claude=plan(accept=0.4))
        self.assertEqual(plans.choose(state, 0)["agent"], "codex")

    def test_running_jobs_hold_their_room(self):
        # Three sessions shared one 5-hour limit on 2026-12-25 and all three jobs died.
        self.assertEqual(plans.choose(dict(codex=plan(five=65, running=2)), 0)["agent"], "codex")
        self.assertEqual(plans.choose(dict(codex=plan(five=65, running=3)), 0)["action"], "wait")

    def test_the_users_own_use_is_kept_free(self):
        busy = plan(five=60, own={"5h": 7, "week": 0})
        decision = plans.choose(dict(claude=busy), 0)
        # A background job doesn't fit, but the user's thread may still do the work.
        self.assertEqual((decision["action"], decision["agent"]), ("thread", None))

    def test_wait_gives_the_first_time_a_plan_has_room(self):
        state = dict(codex=plan(100, 50, five_hours=2), claude=plan(100, 100, five_hours=1, week_hours=9))
        decision = plans.choose(state, 0)
        self.assertEqual(decision["action"], "wait")
        self.assertEqual(datetime.fromisoformat(decision["wait_until"]).timestamp(), 2 * 3600)

    def test_unknown_plan_is_skipped_with_its_reason(self):
        decision = plans.choose(dict(codex=plan(), claude=plan(windows=None, missing="no reading yet")), 0)
        self.assertEqual(decision["agent"], "codex")
        self.assertIn("claude: skipped, no reading yet", decision["reasons"])
        self.assertEqual(plans.choose({}, 0)["action"], "wait")

    def test_a_plan_without_a_reading_is_the_last_resort(self):
        unread = plan(windows=None, missing=plans.CLAUDE_UNREAD, last_resort=True)
        reason = "claude: no reading, so it only takes jobs that no other plan has room for"
        # Any other plan with room comes first, however little it would lose.
        decision = plans.choose(dict(codex=plan(five=80, week=95), claude=unread), 0)
        self.assertEqual((decision["agent"], decision["reasons"][1]), ("codex", reason))
        for other in (dict(codex=plan(100, 100)), dict(codex=plan(windows=None, missing="Codex is not installed")), {}):
            decision = plans.choose({**other, "claude": unread}, 0)
            self.assertEqual((decision["action"], decision["agent"], decision["wait_until"]), ("run", "claude", None))
            self.assertEqual(decision["reasons"][-1], reason)

    def test_an_assumed_window_shows_no_number(self):
        decision = plans.choose(dict(codex=plan(assumed=["5h", "week"])), 0)
        self.assertEqual(decision["reasons"], ["codex: has room, its limits are unknown until a job reports them"])
        # Running jobs can fill a plan that nobody has measured.
        decision = plans.choose(dict(codex=plan(assumed=["5h", "week"], running=10)), 0)
        self.assertEqual(decision["reasons"], ["codex: no room, 5h has 0% to spare"])

    def test_guarantees_hold_in_random_states(self):
        rng = random.Random(7)
        for _ in range(20000):
            state = {name: plan(rng.uniform(0, 100), rng.uniform(0, 100), rng.uniform(0, 5), rng.uniform(0, 168),
                                cost={"5h": rng.uniform(.1, 40), "week": rng.uniform(.1, 9)}, running=rng.randrange(4),
                                own={"5h": rng.uniform(0, 8), "week": rng.uniform(0, .5)},
                                accept=rng.choice([None, rng.random()]))
                     for name in rng.sample(["codex", "claude", "third"], rng.randrange(1, 4))}
            decision = plans.choose(state, 0)
            fits = {name for name, p in state.items()
                    if all(plans.forecast(p, 0)[0][w] >= p["cost"][w] for w in p["windows"])}
            # It never picks a full plan, and never turns work away while one has room.
            self.assertEqual(decision["agent"] in fits, bool(fits))
            self.assertEqual(decision["action"] == "run", bool(fits))
            self.assertEqual(len(decision["reasons"]), len(state))
            if not fits:
                self.assertIsNotNone(decision["wait_until"])


class State(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.space = Workspace(relay_space(self, self.base))
        self.t = now().timestamp()
        self.login = codex_login(self, self.base)

    def usage(self, five, week, hours=(3, 50)):
        # The shape get_usage returns in the Claude app.
        at = [(datetime.now(timezone.utc) + timedelta(hours=h)).isoformat() for h in hours]
        return json.dumps({"plan": {"windows": [
            {"label": "5-hour limit", "percentUsed": five, "resetsAt": at[0]},
            {"label": "Weekly · all models", "percentUsed": week, "resetsAt": at[1]},
            {"label": "Weekly · Fable", "percentUsed": 99, "resetsAt": at[1]}]}})

    def codex_log(self, five, week, reset_hours=(3, 50)):
        path = self.space.path("codex_sessions") / "a.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        limits = {key: dict(used_percent=used, window_minutes=minutes, resets_at=self.t + hours * 3600)
                  for key, used, minutes, hours in zip(("primary", "secondary"), (five, week), (300, 10080), reset_hours)}
        path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}))

    def spend(self, tokens, ago=0, name="s", message="m"):
        path = self.space.path("claude_projects") / "p" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        at = datetime.fromtimestamp(self.t - ago, timezone.utc).isoformat()
        row = json.dumps({"type": "assistant", "timestamp": at, "message": {
            "id": message, "model": "claude-opus-5-6", "usage": {"input_tokens": tokens, "output_tokens": 0}}})
        # Claude logs one message on several lines. It must count once.
        path.write_text(row.replace('": ', '":') + "\n" + row.replace('": ', '":') + "\n")

    def claude(self, t=None):
        return plans.claude_windows(self.space, self.space.config["plans"]["claude"], t or self.t)

    def test_claude_use_is_counted_on_from_one_reading(self):
        plans.record_reading(self.space, self.usage(20, 30), self.t - 60)
        self.assertEqual(round(self.claude()["5h"]["used"]), 20)
        self.spend(8600000)
        windows = self.claude()
        self.assertEqual((round(windows["5h"]["used"]), round(windows["week"]["used"], 1)), (30, 31.9))

    def test_cloud_sessions_count_from_the_time_their_job_ended(self):
        plans.record_reading(self.space, self.usage(20, 30), self.t - 3600)
        for job, where, ago in (("before", "claude-cloud", 7200), ("after", "claude-cloud", 60),
                                ("local", "mac", 60), ("unknown", "claude-cloud", 60), ("open", "claude-cloud", None)):
            self.space.record("start", job, agent="claude", where=where, **{"class": "build"})
            if ago is not None:
                at = datetime.fromtimestamp(self.t - ago, timezone.utc).isoformat()
                tokens = None if job == "unknown" else {"weighted": 4300000}
                self.space.record("end", job, status="done", claude_tokens=tokens, ts=at)
        windows = self.claude()
        self.assertEqual((round(windows["5h"]["used"]), round(windows["week"]["used"], 1)), (25, 31.0))
        # A second reading learns the plan's size from the same tokens.
        self.spend(700000)
        plans.record_reading(self.space, self.usage(30, 31), self.t)
        self.assertEqual(plans.load(self.space, "claude")["unit"], {"5h": 500000})

    def test_claude_windows_roll_over_after_a_reset(self):
        plans.record_reading(self.space, self.usage(90, 80, hours=(-6, -2)), self.t - 8 * 3600)
        windows = self.claude()
        self.assertEqual((windows["5h"]["used"], windows["week"]["used"]), (0, 0))
        self.assertEqual(round((windows["week"]["resets_at"] - self.t) / 3600), 166)

    def test_two_readings_measure_the_plan(self):
        plans.record_reading(self.space, self.usage(10, 10), self.t - 600)
        self.spend(5000000)
        plans.record_reading(self.space, self.usage(20, 11), self.t)
        # Ten points of the 5-hour window took 5M tokens. One point of the week is too few to learn from.
        self.assertEqual(plans.load(self.space, "claude")["unit"], {"5h": 500000})

    def windows(self, five, week, hours=(3, 50)):
        return {name: dict(used=used, resets_at=self.t + hour * 3600)
                for name, used, hour in zip(("5h", "week"), (five, week), hours)}

    def test_many_small_readings_measure_the_plan(self):
        # The status line stores a reading after most messages. No two neighbours are 5% apart.
        with patch("relay.plans.claude_tokens", side_effect=AssertionError("a reading scanned the logs")):
            for n in range(13):
                plans.store_reading(self.space, self.windows(10 + n / 2, 40), self.t - 1300 + n * 100)
        state = plans.load(self.space, "claude")
        self.assertEqual((state["anchors"]["5h"]["used"], state["reading"]["windows"]["5h"]["used"]), (10, 16))
        self.assertNotIn("unit", state)
        self.spend(600000, ago=700, name="counted", message="a")
        # Tokens from before the anchor and after the last reading belong to neither.
        self.spend(9000000, ago=5000, name="before", message="b")
        self.spend(9000000, ago=10, name="after", message="c")
        plans.route(self.space, "build")
        state = plans.load(self.space, "claude")
        self.assertEqual((state["unit"], state["anchors"]["5h"]["used"]), ({"5h": 100000}, 16))
        self.assertEqual(state["anchors"]["week"]["used"], 40)
        # The next measurement starts at the last one. Too little growth scans no log for it.
        plans.store_reading(self.space, self.windows(20.5, 40), self.t)
        with patch("relay.plans.claude_tokens", side_effect=AssertionError("too little growth")):
            plans.measure(self.space)
        plans.store_reading(self.space, self.windows(21, 40), self.t)
        plans.measure(self.space)
        self.assertEqual(plans.load(self.space, "claude")["unit"], {"5h": 1800000})

    def test_a_reset_or_use_elsewhere_moves_the_anchor(self):
        plans.store_reading(self.space, self.windows(80, 40), self.t - 900)
        # A small shift is the same window. A larger one is a new window.
        plans.store_reading(self.space, self.windows(81, 40, hours=(3.1, 50)), self.t - 800)
        self.assertEqual(plans.load(self.space, "claude")["anchors"]["5h"]["used"], 80)
        plans.store_reading(self.space, self.windows(2, 40, hours=(5, 50)), self.t - 700)
        self.assertEqual(plans.load(self.space, "claude")["anchors"]["5h"]["used"], 2)
        # No tokens were used here, so this growth came from another place.
        plans.store_reading(self.space, self.windows(30, 40, hours=(5, 50)), self.t - 600)
        plans.measure(self.space)
        state = plans.load(self.space, "claude")
        self.assertEqual((state.get("unit"), state["anchors"]["5h"]["used"]), (None, 30))

    def test_use_on_another_computer_does_not_shrink_the_plan(self):
        # Each round grows the 5-hour window by 10%. The tokens seen here differ, because
        # claude.ai caused part of the growth in some rounds.
        def sizes(rounds):
            for tokens in rounds:
                with patch("relay.plans.claude_tokens", return_value=[(self.t - 5, tokens)]):
                    plans.store_reading(self.space, self.windows(10, 40), self.t - 10)
                    state = plans.load(self.space, "claude")
                    state["anchors"]["5h"] = dict(state["reading"]["windows"]["5h"], at=state["reading"]["read_at"])
                    plans.write_json(plans.state_path(self.space.home, "claude"), state)
                    plans.store_reading(self.space, self.windows(20, 40), self.t)
                    plans.measure(self.space)
            return plans.load(self.space, "claude")["unit"]["5h"]

        # Almost all of the first growth came from claude.ai, so the floor holds.
        self.assertEqual(sizes([1000]), 34400)
        self.assertEqual(sizes([5000000, 700000]), 500000)
        # A smaller plan shows once five measurements in a row agree.
        self.assertEqual(sizes([600000] * 3), 500000)
        self.assertEqual(sizes([600000]), 70000)

    def test_the_measured_size_sets_what_a_claude_job_costs(self):
        plans.store_reading(self.space, self.windows(10, 10), self.t - 600)
        self.spend(430000)
        plans.store_reading(self.space, self.windows(20, 11), self.t)
        # This plan's 5-hour window is a twentieth of the one that the defaults come from.
        with redirect_stdout(io.StringIO()):
            plans.limits(self.space, SimpleNamespace(json=None))
        self.assertEqual(plans.load(self.space, "claude")["unit"], {"5h": 43000})
        self.assertEqual(plans.snapshot(self.space, "tests", self.t)["claude"]["cost"], {"5h": 80, "week": 0.8})
        for n in range(5):
            self.space.record("start", f"j{n}", agent="claude", **{"class": "tests"})
            self.space.record("end", f"j{n}", status="done", claude_tokens={"weighted": 430000})
        view = plans.snapshot(self.space, "tests", self.t)
        self.assertEqual(view["claude"]["cost"]["5h"], 10)
        self.assertEqual(view["codex"]["cost"], self.space.config["plans"]["codex"]["job_cost"])

    def test_damaged_state_does_not_stop_a_job(self):
        path = plans.state_path(self.space.home, "claude")
        path.parent.mkdir(parents=True)
        good = dict(read_at=now().isoformat(), windows=self.windows(20, 30))
        for text in ("", "{", "[]", "null", "\x00\xff", *map(json.dumps, (
                {"reading": 5}, {"reading": {"read_at": "yesterday", "windows": good["windows"]}},
                {"reading": {**good, "windows": {"5h": {"used": 1}}}},
                {"reading": {**good, "windows": self.windows("full", 3)}},
                {"exhausted": {"window": ["5h"], "until": self.t + 60}}, {"exhausted": {"window": "5h", "until": "soon"}},
                {"exhausted": {"window": "5h", "until": 1e300}},
                {"exhausted": True, "unit": [], "anchors": 7}))):
            with self.subTest(text):
                path.write_text(text, encoding="latin-1")
                (path.parent / "codex.json").write_text(text, encoding="latin-1")
                self.assertEqual(plans.route(self.space, "build")["agent"], "codex")
                self.assertEqual(len(self.limits()), 2)
        # One damaged part leaves the others in use.
        path.write_text(json.dumps({"reading": good, "unit": {"5h": 0, "week": 9}, "anchors": {"5h": {"used": 1}}}))
        self.assertEqual(plans.load(self.space, "claude"), {"reading": good, "unit": {"week": 9}, "anchors": {}})
        plans.store_reading(self.space, self.windows(21, 30), self.t)
        self.assertEqual(set(plans.load(self.space, "claude")["anchors"]), {"5h", "week"})

    def test_a_bad_reading_is_refused(self):
        for text in ("", "[]", "{}", '{"plan": {"windows": []}}', '{"plan": {"windows": [{"label": "5-hour limit"}]}}'):
            with self.assertRaises(RelayError):
                plans.record_reading(self.space, text, self.t)
        self.assertIsNone(self.claude())

    def test_codex_alone_works_as_before(self):
        self.codex_log(10, 20)
        decision = plans.route(self.space, "build")
        self.assertEqual(decision["agent"], "codex")
        self.assertEqual(decision["reasons"][1],
                         "claude: no reading, so it only takes jobs that no other plan has room for")
        # Both windows are known, so relay didn't start Codex to check the sign-in.
        self.assertFalse(self.login.exists())

    def test_codex_that_is_not_installed_is_skipped_even_with_old_readings(self):
        no_codex(self, self.base)
        for readings in (False, True):
            if readings:
                self.codex_log(10, 20)
            decision = plans.route(self.space, "build")
            self.assertEqual((decision["action"], decision["agent"]), ("run", "claude"))
            self.assertEqual(decision["reasons"][0], "codex: skipped, Codex is not installed")

    def test_a_new_users_first_job_starts_without_codex(self):
        no_codex(self, self.base)
        repo = create_repo(self.base / "repo")
        commit(repo, "First")
        brief = self.base / "brief.md"
        brief.write_text("Do it.\n")
        code, output, errors = command(self.space.root, "run", "--repo", repo, "--brief", brief, "--class", "other",
                                       "--title", "First job", "--where", "mac")
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("ready for a Claude agent", output)
        self.assertEqual(self.space.rows()[-1]["agent"], "claude")

    def test_codex_that_is_signed_out_is_skipped(self):
        codex_login(self, self.base, signed_in=False)
        decision = plans.route(self.space, "build")
        self.assertEqual(decision["agent"], "claude")
        self.assertEqual(decision["reasons"][0], "codex: skipped, Codex is signed out: run codex login")
        self.assertEqual(self.login.read_text(), "login status\n")

    def test_codex_without_limits_counts_as_unused_on_every_job(self):
        # An account with an API key never reports limits, so finished jobs change nothing.
        for n in range(3):
            decision = plans.route(self.space, "build")
            self.assertEqual(decision["agent"], "codex")
            self.assertEqual(decision["reasons"][0],
                             "codex: has room, its limits are unknown until a job reports them")
            self.space.record("start", f"j{n}", agent="codex", **{"class": "build"})
            self.space.record("end", f"j{n}", status="done", codex_tokens=None)
        view = plans.snapshot(self.space, "build", self.t)["codex"]
        self.assertEqual(view["windows"], {"5h": dict(used=0, resets_at=self.t + 5 * 3600),
                                           "week": dict(used=0, resets_at=self.t + 7 * 24 * 3600)})

    def test_one_reported_window_still_counts(self):
        path = self.space.path("codex_sessions") / "a.jsonl"
        path.parent.mkdir(parents=True)
        for used, agent, start in ((40, "codex", "codex: has room, its limits are unknown"),
                                   (99, "claude", "codex: no room, week has 0% to spare (week 99% used)")):
            weekly = dict(used_percent=used, window_minutes=10080, resets_at=self.t + 50 * 3600)
            path.write_text(json.dumps({"type": "event_msg", "payload": {
                "type": "token_count", "rate_limits": {"primary": weekly}}}))
            decision = plans.route(self.space, "build")
            self.assertEqual(decision["agent"], agent)
            self.assertTrue(decision["reasons"][0].startswith(start), decision["reasons"][0])
        # A refusal with one window unknown blocks Codex for five hours, not for the week.
        plans.exhausted(self.space, "codex")
        stop = plans.load(self.space, "codex")["exhausted"]
        self.assertEqual((stop["window"], round((stop["until"] - self.t) / 3600)), ("5h", 5))

    def test_a_stopped_plan_is_not_the_last_resort(self):
        no_codex(self, self.base)
        self.assertEqual(plans.route(self.space, "build")["agent"], "claude")
        plans.exhausted(self.space, "claude")
        decision = plans.route(self.space, "build")
        self.assertEqual((decision["action"], decision["agent"]), ("wait", None))
        self.assertEqual(decision["reasons"][1], "claude: no room, 5h has 0% to spare (5h 100% used)")
        self.assertAlmostEqual(datetime.fromisoformat(decision["wait_until"]).timestamp(), self.t + 5 * 3600, delta=60)
        # Once the stop has ended, Claude takes the job again.
        view = plans.snapshot(self.space, "build", self.t + 5 * 3600 + 60)
        self.assertEqual(plans.choose(view, self.t + 5 * 3600 + 60)["agent"], "claude")

    def test_leaving_claude_out_beats_the_last_resort(self):
        no_codex(self, self.base)
        decision = plans.route(self.space, "build", exclude=("claude",))
        self.assertEqual((decision["action"], decision["agent"]), ("wait", None))
        self.assertIn("claude: left out, it just hit its limit", decision["reasons"])
        self.assertEqual(plans.route(self.space, "build", agent="codex")["agent"], "codex")
        self.space.config["plans"]["claude"]["enabled"] = False
        decision = plans.route(self.space, "build")
        self.assertEqual((decision["action"], decision["reasons"]), ("wait", ["codex: skipped, Codex is not installed"]))

    def test_a_refused_plan_is_blocked_until_its_window_resets(self):
        # The log says 50%, but Codex has just refused a job.
        self.codex_log(50, 20)
        plans.record_reading(self.space, self.usage(0, 90), self.t)
        self.assertEqual(plans.route(self.space, "build")["agent"], "codex")
        plans.exhausted(self.space, "codex")
        self.assertNotEqual(plans.route(self.space, "build")["agent"], "codex")
        # Once that window has reset, the block is gone.
        view = plans.snapshot(self.space, "build", self.t + 4 * 3600)
        self.assertEqual(view["codex"]["windows"]["5h"]["used"], 0)

    def test_a_week_that_resets_early_ends_the_stop(self):
        # On 2026-12-26 Codex opened a new week a day before the time it had announced.
        self.codex_log(10, 100, (3, 24))
        plans.exhausted(self.space, "codex")
        used = lambda: plans.snapshot(self.space, "build", self.t)["codex"]["windows"]["week"]["used"]
        # A report on the same week leaves the stop in place, even below 100%.
        self.codex_log(10, 99, (3, 24))
        self.assertEqual(used(), 100)
        self.codex_log(10, 3, (3, 160))
        self.assertEqual(used(), 3)
        # An old log only lets relay assume a fresh week. That proves nothing.
        self.codex_log(10, 100, (3, -1))
        self.assertEqual(used(), 100)

    def test_naming_an_agent_overrides_and_keeps_what_the_rule_said(self):
        self.codex_log(100, 100)
        decision = plans.route(self.space, "build", agent="codex")
        self.assertEqual((decision["action"], decision["agent"]), ("run", "codex"))
        self.assertIn("the rule said claude", decision["reasons"][0])

    def test_costs_are_learned_from_finished_jobs_of_the_same_class(self):
        for n in range(6):
            self.space.record("start", f"j{n}", agent="claude", **{"class": "tests"})
            self.space.record("end", f"j{n}", status="done", claude_tokens={"weighted": 860000 * (n + 1)})
        self.space.record("start", "limit", agent="claude", **{"class": "tests"})
        self.space.record("end", "limit", status="failed", claude_tokens={"weighted": 1})
        cost = plans.snapshot(self.space, "tests", self.t)["claude"]["cost"]
        self.assertEqual(round(cost["5h"], 1), 4.0)

    def test_commands_print_both_plans(self):
        self.codex_log(10, 20)
        output = io.StringIO()
        with redirect_stdout(output):
            plans.limits(self.space, SimpleNamespace(json=self.usage(25, 32)))
            plans.route_command(self.space, SimpleNamespace(job_class="build", json=False))
        text = output.getvalue()
        self.assertIn("claude\tweek\t32% used", text)
        self.assertIn("codex\t5h\t10% used", text)

    def limits(self):
        output = io.StringIO()
        with redirect_stdout(output):
            plans.limits(self.space, SimpleNamespace(json=None))
        return output.getvalue().splitlines()

    def test_limits_prints_a_line_for_a_plan_with_nothing_to_show(self):
        unread = "claude\tno reading, so it only takes jobs that no other plan has room for"
        self.assertEqual(self.limits(), ["codex\tlimits unknown until a job reports them", unread])
        # A stop is known even when the limits are not.
        plans.exhausted(self.space, "claude")
        lines = self.limits()
        self.assertEqual((len(lines), lines[1]), (3, "claude\tno reading"))
        self.assertIn("claude\t5h\t100% used", lines[2])
        no_codex(self, self.base)
        self.assertEqual(self.limits()[0], "codex\tCodex is not installed")


if __name__ == "__main__":
    unittest.main()
