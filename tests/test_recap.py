"""The recap: settings, calendar, log and git reading, figures and outputs.

Logs are synthetic and every repository is made in a temporary folder.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import assistant_lines, iso, load_module, touch, user_line, write_jsonl

cb = load_module()
from burn_cli import recap, recap_scan as scan  # noqa: E402
from burn_cli.recap_settings import (PRESETS, SettingsError, Zone, calendar_periods, resolve_settings,  # noqa: E402
                                     shipped_periods, sprint_at)

_DATA = tempfile.TemporaryDirectory()


def setUpModule():
    # Nothing a test runs may write to the real data folder.
    os.environ["XDG_DATA_HOME"] = _DATA.name


def tearDownModule():
    os.environ.pop("XDG_DATA_HOME", None)
    _DATA.cleanup()


NOW = datetime(2026, 1, 14, 12, 0, tzinfo=timezone.utc)  # a Wednesday
SPRINT = {"length_days": 10, "starts_on": "monday", "anchor": "2026-01-05"}
USAGE = {"input_tokens": 100, "output_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
MODEL = "claude-sonnet-4-6"


class Settings(unittest.TestCase):
    def bad(self, key, overrides, style=None):
        with self.assertRaises(SettingsError) as e:
            resolve_settings(overrides, style)
        self.assertTrue(str(e.exception).startswith(key + ":"), str(e.exception))

    def test_presets_resolve(self):
        self.assertEqual(resolve_settings()["style"], "xp")
        self.assertIsNone(resolve_settings()["iterations"])
        self.assertEqual(resolve_settings({"iterations": {"anchor": "2026-01-05"}}, "sprint")["_period"], ("sprint",))
        self.assertEqual(resolve_settings({}, "flowwip")["_period"], ("shipped", 100))
        self.assertEqual([p["wip"]["doing_total"] for p in PRESETS.values()], [6, 5, 4])

    def test_flag_beats_the_file(self):
        self.assertEqual(resolve_settings({"style": "xp"}, "flowwip")["style"], "flowwip")

    def test_every_setting_can_be_overridden(self):
        for key, value in {"period": "this week", "time_zone": "UTC+2", "week_starts": "saturday", "compare": 5,
                           "day_parts": 48, "sections": ["waiting", "grid"], "iterations": SPRINT,
                           "wip": {"per_assignee": 2, "doing_total": 9},
                           "phases": {"build": ["sat", "sun", "mon"]}}.items():
            with self.subTest(key):
                self.assertEqual(resolve_settings({key: value})[key], value)

    def test_nested_override_keeps_the_rest(self):
        self.assertEqual(resolve_settings({"wip": {"doing_total": 9}})["wip"], {"per_assignee": 3, "doing_total": 9})
        s = resolve_settings({"style": "sprint", "iterations": {"length_days": 5, "anchor": "2026-01-05"}})
        self.assertEqual(s["iterations"], {"length_days": 5, "starts_on": "monday", "anchor": "2026-01-05"})
        self.assertEqual(PRESETS["sprint"]["iterations"]["length_days"], 10)

    def test_bad_values_name_their_key(self):
        self.bad("recap.colour", {"colour": 1})
        self.bad("recap.wip.max", {"wip": {"max": 1}})
        self.bad("recap.style", {"style": "scrum"})
        self.bad("--style", {}, "scrum")
        self.bad("recap.period", {"period": "fortnight"})
        self.bad("recap.period", {"period": "last 0 days"})
        self.bad("recap.period", {"period": "current sprint"})
        self.bad("recap.time_zone", {"time_zone": "Mars/Olympus"})
        self.bad("recap.week_starts", {"week_starts": "someday"})
        self.bad("recap.wip.doing_total", {"wip": {"doing_total": 0}})
        self.bad("recap.wip.per_assignee", {"wip": {"per_assignee": True}})
        self.bad("recap.day_parts", {"day_parts": 23})
        self.bad("recap.day_parts", {"day_parts": 97})
        self.bad("recap.compare", {"compare": -1})
        self.bad("recap.sections", {"sections": ["grid", "charts"]})
        self.bad("recap.sections", {"sections": []})
        self.bad("recap.phases.build", {"phases": {"build": "monday"}})
        self.bad("recap.phases.review", {"phases": {"build": ["mon"], "review": ["monday"]}})
        self.bad("recap.iterations.anchor", {"style": "sprint"})
        with self.assertRaisesRegex(SettingsError, '"anchor": "YYYY-MM-DD"'):
            resolve_settings({}, "sprint")
        self.bad("recap.iterations.anchor", {"iterations": dict(SPRINT, anchor="2026-01-06")})
        self.bad("recap.iterations.length_days", {"iterations": {"starts_on": "monday", "anchor": "2026-01-05"}})
        self.bad("recap", [])

    @unittest.skipIf(sys.version_info < (3, 9), "zone names need zoneinfo")
    def test_named_zone(self):
        zone = Zone(resolve_settings({"time_zone": "America/New_York"})["_tz"])
        self.assertEqual(zone.day(datetime(2026, 1, 14, 3, tzinfo=timezone.utc).timestamp()), date(2026, 1, 13))


class Calendar(unittest.TestCase):
    utc = Zone(timezone.utc)

    def periods(self, **over):
        s = resolve_settings(dict({"compare": 1}, **over))
        return [tuple(self.utc.local(t).strftime("%m-%d %H") for t in p) for p in calendar_periods(s, self.utc, NOW.timestamp())]

    def test_earlier_periods_stop_at_the_same_point(self):
        self.assertEqual(self.periods(), [("01-08 00", "01-14 12"), ("01-01 00", "01-07 12")])
        self.assertEqual(self.periods(period="this week", week_starts="saturday"),
                         [("01-10 00", "01-14 12"), ("01-03 00", "01-07 12")])
        self.assertEqual(self.periods(style="sprint", iterations={"anchor": "2026-01-05"}),
                         [("01-05 00", "01-14 12"), ("12-22 00", "12-31 12")])

    def test_sprint_days_skip_the_weekend(self):
        s = resolve_settings({"iterations": SPRINT})
        sp = sprint_at(s, date(2026, 1, 14))
        self.assertEqual((sp["start"], sp["last_working_day"], sp["working_day"]), (date(2026, 1, 5), date(2026, 1, 16), 8))
        self.assertEqual(sprint_at(s, date(2025, 12, 31))["start"], date(2025, 12, 22))
        self.assertIsNone(sprint_at(resolve_settings(), date(2026, 1, 14)))

    def test_shipped_periods_hold_n_changes_each(self):
        s = resolve_settings({"period": "last 2 shipped", "compare": 3})
        periods, complete = shipped_periods(s, [10, 20, 30, 40, 50], 60, 0)
        self.assertEqual((periods, complete), ([(30, 60), (10, 30)], True))
        self.assertEqual(shipped_periods(s, [10], 60, 0), ([(0, 60)], False))


class TypedMessages(unittest.TestCase):
    def rec(self, text="hello", **extra):
        return dict(user_line(NOW, text), **extra)

    def test_only_a_person_counts(self):
        human = {"kind": "human"}
        self.assertIs(scan.typed_by_person(self.rec(origin=human)), True)
        self.assertIs(scan.typed_by_person(self.rec(origin={"kind": "peer"})), False)
        self.assertIs(scan.typed_by_person(self.rec(origin={"kind": "task-notification"})), False)
        self.assertIs(scan.typed_by_person(self.rec(origin=human, isMeta=True)), False)
        self.assertIs(scan.typed_by_person(self.rec(origin=human, textNotTyped=True)), False)
        self.assertIs(scan.typed_by_person(self.rec("<scheduled-task name='x'>", origin=human)), False)

    def test_no_origin_is_unknown_not_a_person(self):
        self.assertIsNone(scan.typed_by_person(self.rec()))
        self.assertIsNone(scan.typed_by_person(self.rec(turnOrigin="human")))
        self.assertIs(scan.typed_by_person(self.rec(turnOrigin="peer")), False)


class ChangeRecords(unittest.TestCase):
    def read(self, subject, body="", parents=2):
        return scan.read_change(["p"] * parents, subject, body, "main")

    def test_merge_styles(self):
        self.assertEqual(self.read("Merge branch 'feat/a' into 'main'", "Fix the login\n\nSee merge request g/p!7"),
                         ("Fix the login", "feat/a"))
        self.assertEqual(self.read("Merge pull request #4 from dev/feat/b", "Add search"), ("Add search", "feat/b"))
        self.assertEqual(self.read("Merge branch 'feat/c'"), ("feat/c", "feat/c"))
        self.assertEqual(self.read("Add export (#12)", parents=1), ("Add export (#12)", None))

    def test_not_a_shipped_change(self):
        self.assertIsNone(self.read("Add export", parents=1))
        self.assertIsNone(self.read("Merge branch 'main' into feat/a"))
        self.assertIsNone(self.read("Merge remote-tracking branch 'origin/main' into feat/a"))

    def test_rework_reads_the_first_word(self):
        for title, hit in (("fix(ui): x", 1), ("Revert \"y\"", 1), ("Fixes z", 1), ("Fixture cleanup", 0), ("Add fix", 0)):
            self.assertEqual(bool(scan.REWORK.match(title)), bool(hit), title)


class Repo:
    """A throwaway repository with a controllable clock."""

    def __init__(self, path):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "user.email", "dev@example.com")
        self.commit("start", NOW - timedelta(days=90))

    def git(self, *args, when=NOW):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                   GIT_AUTHOR_DATE=iso(when), GIT_COMMITTER_DATE=iso(when))
        for who in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{who}_NAME": "Dev", f"GIT_{who}_EMAIL": "dev@example.com"})
        subprocess.run(("git", "-C", str(self.path)) + args, check=True, env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def commit(self, name, when):
        (self.path / name.replace("/", "_")).write_text(name)
        self.git("add", ".", when=when)
        self.git("commit", "-q", "-m", name, when=when)

    def branch(self, name, when):
        self.git("checkout", "-q", "-b", name, "main")
        self.commit(name + " 1", when)
        self.commit(name + " 2", when)
        self.git("checkout", "-q", "main")

    def merge(self, name, title, when):
        self.branch(name, when)
        self.git("merge", "-q", "--no-ff", name, "-m", f"Merge branch '{name}' into 'main'\n\n{title}", when=when)


class World(unittest.TestCase):
    """Two weeks of synthetic work in one repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.projects = self.root / "projects"
        self.repo = Repo(self.root / "git" / "demo")
        self.cwd = str(self.repo.path)
        self.n = 0
        for patch in (mock.patch.object(cb, "_now", lambda: NOW),
                      mock.patch.object(recap.history, "cleanup_days", lambda: 30)):
            patch.start()
            self.addCleanup(patch.stop)

    def turn(self, ts, branch="main", cwd=None, model=MODEL, stop="end_turn"):
        self.n += 1
        recs = assistant_lines(ts, model, USAGE, f"m{self.n}", f"r{self.n}", cwd=cwd or self.cwd, branch=branch)
        for r in recs:
            r["message"]["stop_reason"] = stop
        return recs

    def typed(self, ts, kind="human"):
        return [dict(user_line(ts, "secret prompt text", cwd=self.cwd), origin={"kind": kind})]

    def chat(self, name, recs):
        touch(write_jsonl(self.projects / "-git-demo" / f"{name}.jsonl", recs), NOW)

    def report(self, style=None, day=None, project=None, **over):
        settings = resolve_settings(dict({"time_zone": "UTC", "compare": 0}, **over), style)
        return recap.make_report(settings, self.projects, project, day, self.root / "data")

    def test_waiting_ignores_other_sessions_and_unfinished_turns(self):
        t = NOW - timedelta(hours=8)
        h = lambda n: t + timedelta(hours=n)
        self.chat("a", self.typed(t) + self.turn(h(1)) + self.typed(h(2), "peer") + self.turn(h(3))
                  + self.typed(h(4)) + self.turn(h(5), stop="tool_use") + self.typed(h(6)))
        w = self.report()["waiting"]
        self.assertEqual(w["same_day"], {"count": 1, "total_s": 3600.0, "median_s": 3600.0})
        self.assertEqual(w["overnight"]["count"], 0)

    def test_overnight_is_told_apart(self):
        self.chat("a", self.turn(NOW - timedelta(hours=14)) + self.typed(NOW - timedelta(hours=2)))
        w = self.report()["waiting"]
        self.assertEqual((w["same_day"]["count"], w["overnight"]["median_s"]), (0, 12 * 3600))

    def test_waiting_is_unknown_when_the_log_has_no_origin(self):
        self.chat("a", self.turn(NOW - timedelta(hours=3)) + [user_line(NOW - timedelta(hours=2), "hi", cwd=self.cwd)])
        r = self.report()
        self.assertFalse(r["waiting"]["known"])
        self.assertEqual(r["waiting"]["unsure_messages"], 1)
        self.assertIn("WAITING ON YOU\n  unknown", re.sub(r"\x1b\[[0-9;]*m", "", recap.render_text(r)))

    def test_shipped_and_cost_per_change(self):
        for i, title in enumerate(("Add a", "fix: b")):
            self.repo.merge(f"feat/{i}", title, NOW - timedelta(days=1, hours=i))
        self.chat("a", [x for i in range(4) for x in self.turn(NOW - timedelta(hours=i + 1))])
        r = self.report()
        sh = r["shipped"]
        k = r["counted"]
        self.assertEqual((sh["count"], k["rework"], k["output_tokens_per_change"], k["repos"], k["left_out"]), (2, 1, 2000, 1, 0))
        self.assertAlmostEqual(k["cost_per_change_usd"], r["usage"]["cost_usd"] / 2)

    def test_fast_forward_only_is_unknown_not_zero(self):
        self.repo.commit("feat: straight to main", NOW - timedelta(days=1))
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        r = self.report()
        sh = r["shipped"]
        self.assertIsNone(sh["count"])
        self.assertIsNone(r["counted"]["output_tokens_per_change"])
        self.assertEqual((sh["commits_without_record"], sh["commits_by_others"]), (1, 0))
        self.repo.git("config", "user.email", "someone.else@example.com")
        r = self.report()
        self.assertEqual((r["shipped"]["count"], r["shipped"]["commits_by_others"]), (None, 1))
        self.assertIn("another address", recap.render_text(r))

    def test_nothing_shipped_is_zero(self):
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        r = self.report()
        self.assertEqual(r["shipped"]["count"], 0)
        self.assertIn("none shipped", recap.render_text(r))

    def test_lower_bound_count_is_marked_everywhere(self):
        self.repo.merge("feat/a", "Add a", NOW - timedelta(days=1))
        self.repo.commit("feat: straight to main", NOW - timedelta(days=1))
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        r = self.report()
        self.assertIn("1+ shipped", recap.render_text(r))
        self.assertEqual(recap.value_words(next(x for x in r["trend"]["rows"] if x["key"] == "shipped")), "1+")

    def test_no_overnight_waits_is_none_not_unknown(self):
        self.chat("a", self.turn(NOW - timedelta(hours=3)) + self.typed(NOW - timedelta(hours=2)))
        rows = {x["key"]: recap.value_words(x) for x in self.report()["trend"]["rows"]}
        self.assertEqual((rows["wait_same_day"], rows["wait_overnight"]), ("60m", "none"))

    def test_unpriced_tokens_carry_through(self):
        self.repo.merge("feat/a", "Add a", NOW - timedelta(days=1))
        with contextlib.redirect_stderr(io.StringIO()):
            self.chat("a", self.turn(NOW - timedelta(hours=1)) + self.turn(NOW - timedelta(hours=2), model="made-up-1"))
            r = self.report()
        self.assertEqual(r["usage"]["unpriced_tokens"], 1100)
        self.assertEqual(r["counted"]["unpriced_tokens"], 1100)
        self.assertIn("+ 1K unpriced", recap.render_html(r))

    def other_repo(self, name="other"):
        return Repo(self.root / "git" / name)

    def in_repo(self, repo, *days_ago):
        return [x for d in days_ago for x in self.turn(NOW - timedelta(days=d, hours=1), cwd=str(repo.path))]

    def test_share_and_per_change_leave_out_repos_that_cannot_be_counted(self):
        self.repo.merge("feat/a", "Add a", NOW - timedelta(days=1))
        self.repo.merge("feat/b", "fix: b", NOW - timedelta(days=1))
        ff = self.other_repo()
        ff.merge("fix/c", "fix: c", NOW - timedelta(days=2))
        for i in range(3):
            ff.commit(f"fix: straight to main {i}", NOW - timedelta(days=1))
        self.chat("a", self.in_repo(self.repo, 0) + self.in_repo(ff, 0, 0, 0))
        r = self.report()
        k = r["counted"]
        self.assertEqual((r["shipped"]["count"], k["changes"], k["rework_share"], k["output_tokens_per_change"]), (3, 2, .5, 500))
        self.assertEqual((k["repos"], k["left_out"]), (1, 1))
        for out in (recap.render_text(r), recap.render_html(r)):
            self.assertIn("1 repository, 1 left out", out)
            self.assertIn("1K of the 4K output tokens and 2 of the 3+ changes", out)

    def test_trend_uses_the_same_repos_in_every_period(self):
        # `other` merges with a record this week but went fast-forward before.
        other = self.other_repo()
        for week in range(3):
            self.repo.merge(f"feat/{week}", "Add", NOW - timedelta(days=7 * week + 1))
        for i in range(4):
            other.merge(f"fix/{i}", "fix: x", NOW - timedelta(days=1))
        other.commit("straight to main", NOW - timedelta(days=8))
        self.chat("a", self.in_repo(self.repo, 0, 7, 14, 21) + self.in_repo(other, 0, 7, 7, 7, 14))
        r = self.report(compare=2)
        rows = {x["key"]: x for x in r["trend"]["rows"]}
        self.assertEqual((r["counted"]["changes"], r["counted"]["repos"]), (5, 2))
        self.assertEqual(r["trend"]["same_repos"], {"repos": 1, "left_out": 1})
        self.assertEqual([rows[k]["value"] for k in ("shipped", "output_per_change", "rework_share")], [1, 1000, 0])
        self.assertEqual(rows["output_per_change"]["change"], 0)
        self.assertIn("In the 1 repository whose changes can be counted in every period (1 left out)", recap.render_text(r))

    def week_of_work(self, monday):
        """A merge with a fix title, two turns and one wait in the week starting `monday`."""
        self.repo.merge(f"fix/{monday:%m%d}", "fix: x", monday + timedelta(hours=10))
        self.repo.merge(f"feat/{monday:%m%d}", "Add", monday + timedelta(hours=11))
        t = monday + timedelta(hours=9)
        self.chat(f"w{monday:%m%d}", self.turn(t, cwd=self.cwd) + self.typed(t + timedelta(hours=1))
                  + self.turn(t + timedelta(hours=2)))

    def test_a_past_period_survives_its_logs(self):
        midnight = NOW.replace(hour=0)  # whole days only, so logs and day files cover the same time
        monday = midnight - timedelta(days=2)
        for week in range(3):
            self.week_of_work(monday - timedelta(days=7 * week))
        self.chat("w1228", self.turn(monday - timedelta(days=21)))  # the logs reach back past the oldest week
        with mock.patch.object(cb, "_now", lambda: midnight):
            before = self.report(compare=2)
            # Claude Code deletes the two older weeks' logs; only the day files remain.
            for name in (f"w{monday - timedelta(days=7 * week):%m%d}" for week in (1, 2)):
                (self.projects / "-git-demo" / f"{name}.jsonl").unlink()
            (self.projects / "-git-demo" / "w1228.jsonl").unlink()
            with mock.patch.object(recap.history, "cleanup_days", lambda: 3):
                after = self.report(compare=2)
                gone = recap.make_report(resolve_settings({"time_zone": "UTC", "compare": 2}), self.projects, None,
                                         None, self.root / "empty")
        self.assertEqual([p["source"] for p in before["trend"]["periods"]], ["logs"] * 3)
        self.assertEqual([p["source"] for p in after["trend"]["periods"]], ["logs", "history", "history"])
        rows = lambda r: [(x["key"], x["value"], x["median"], x["change"]) for x in r["trend"]["rows"]]
        self.assertEqual(rows(after), rows(before))
        self.assertEqual(after["trend"]["periods"][1]["output_tokens"], 2000)
        self.assertEqual(after["trend"]["periods"][1]["changes"], 2)
        self.assertIn("2 earlier periods come from burn's day files", recap.render_text(after))
        self.assertEqual((gone["trend"]["earlier_periods"], gone["trend"]["left_out"]), (0, 2))
        self.assertIn("2 earlier periods are left out", recap.render_text(gone))
        with mock.patch.object(recap.history, "cleanup_days", lambda: 3):
            noon = self.report(compare=2)  # mid-day: day files have no hours, so whole days are compared
        self.assertEqual((noon["trend"]["whole_days"], noon["trend"]["from_history"]), (True, 2))
        self.assertIn("Whole days through Tue Jan 13", recap.render_text(noon))

    def test_a_share_that_rounds_to_no_change_has_no_sign(self):
        row = {"format": "share", "value": 0.118, "median": 0.121, "change": None}
        self.assertEqual(recap.change_words(row), "0 points")
        self.assertEqual(recap.change_words(dict(row, value=0.15)), "+3 points")

    def test_a_day_file_is_small_and_holds_no_text(self):
        self.week_of_work(NOW.replace(hour=0) - timedelta(days=9))
        self.report()
        files = sorted((self.root / "data" / "UTC").glob("*.json"))
        self.assertEqual(len(files), 9)  # every finished day from the oldest log on, quiet ones too
        busy = (self.root / "data" / "UTC" / "2026-01-05.json").read_text()
        self.assertLess(len(busy), 1024)
        for word in ("secret prompt text", "fix: x", "fix/", "feat/", "Add", str(self.root), "dev@example.com"):
            self.assertNotIn(word, busy)
        rec = json.loads(busy)
        self.assertEqual(rec["rows"][0]["output_tokens"], 2000)
        self.assertEqual(rec["rows"][0]["waits_same_day"], [3600])
        self.assertEqual(list(rec["repos"].values())[0]["changes"], 2)
        before = {f.name: f.stat().st_mtime_ns for f in files}
        self.report()
        self.assertEqual({f.name: f.stat().st_mtime_ns for f in files}, before)  # unchanged days are not rewritten

    def test_day_files_never_go_inside_a_repository(self):
        self.week_of_work(NOW.replace(hour=0) - timedelta(days=9))
        settings = resolve_settings({"time_zone": "UTC", "compare": 0})
        r = recap.make_report(settings, self.projects, None, None, self.repo.path / "data")
        self.assertFalse((self.repo.path / "data").exists())
        self.assertIn("No day files are saved", recap.render_text(r))
        self.assertNotIn(str(self.repo.path), recap.render_text(recap.apply_redaction(r)))

    def test_a_shallow_clone_is_missing_history_not_zero_changes(self):
        for i, days in enumerate((15, 8, 2, 1)):
            self.repo.merge(f"feat/{i}", "Add", NOW - timedelta(days=days))
        clone = self.root / "git" / "clone"
        subprocess.run(("git", "clone", "-q", "--depth", "2", f"file://{self.repo.path}", str(clone)), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.chat("a", [x for d in (0, 7, 14, 21) for x in self.turn(NOW - timedelta(days=d, hours=1), cwd=str(clone))])
        r = self.report(compare=2)
        self.assertEqual((r["shipped"]["count"], r["shipped"]["is_lower_bound"]), (1, True))
        self.assertEqual((r["counted"]["repos"], r["counted"]["left_out"]), (0, 1))
        rows = {x["key"]: x for x in r["trend"]["rows"]}
        self.assertIsNone(rows["shipped"]["value"])
        self.assertIsNone(rows["output_per_change"]["change"])
        self.assertIn("starts on Mon Jan 12 (a shallow clone)", recap.render_text(r))

    def test_open_work_sees_merges_and_squashes(self):
        when = NOW - timedelta(days=1)
        self.repo.merge("feat/merged", "Add", when)
        self.repo.branch("feat/squashed", when)
        self.repo.git("merge", "-q", "--squash", "feat/squashed")
        self.repo.git("commit", "-q", "-m", "Squashed work", when=when)
        self.repo.branch("feat/open", when)
        self.chat("a", [x for i, b in enumerate(("merged", "squashed", "open", "gone"))
                        for x in self.turn(NOW - timedelta(hours=i + 1), branch=f"feat/{b}")])
        files = lambda: sorted(str(p) for p in (self.repo.path / ".git").rglob("*"))
        before = files()
        w = self.report()["wip"]
        self.assertEqual(files(), before, "the recap must not write to a repository")
        self.assertEqual([b["branch"] for b in w["open"]], ["feat/open"])
        self.assertEqual((w["shipped"], w["unknown"]), (2, 1))

    def test_grid_folds_projects_and_uses_the_zone(self):
        self.chat("a", self.turn(NOW - timedelta(hours=11)))  # 01:00 UTC
        labels = lambda r: [x["date"] for x, v in zip(r["grid"]["columns"], r["grid"]["total"]["cells"]) if v]
        self.assertEqual(labels(self.report()), ["2026-01-14"])
        self.assertEqual(labels(self.report(time_zone="UTC-5")), ["2026-01-13"])
        for i in range(12):
            self.chat(f"p{i}", self.turn(NOW - timedelta(hours=1), cwd=f"/gone/p{i:02}"))
        rows = self.report()["grid"]["rows"]
        self.assertEqual((len(rows), rows[-1]["project"], rows[-1]["projects"]), (11, "other", 3))
        self.assertEqual(sum(x["output_tokens"] for x in rows), 13000)

    def test_a_copied_history_counts_once(self):
        recs = self.turn(NOW - timedelta(hours=3)) + self.typed(NOW - timedelta(hours=2))
        self.chat("a", recs)
        self.chat("b", recs)
        r = self.report()
        self.assertEqual((r["usage"]["output_tokens"], r["waiting"]["same_day"]["count"]), (1000, 1))

    def test_day_zoom(self):
        self.chat("a", self.turn(NOW - timedelta(hours=2)))
        g = self.report(day="2026-01-14", day_parts=96)["grid"]
        self.assertEqual((len(g["columns"]), g["total"]["cells"].index(1000)), (96, 40))
        with self.assertRaises(SettingsError):
            self.report(day="2026-01-15")

    def test_trend_needs_two_earlier_periods(self):
        ago = lambda days: self.turn(NOW - timedelta(days=days))
        self.chat("a", ago(21) + ago(15) + ago(8) + ago(8) + ago(1) + ago(1) + ago(1))
        row = lambda r: next(x for x in r["trend"]["rows"] if x["key"] == "output_tokens")
        r = row(self.report(compare=2))
        self.assertEqual((r["value"], r["median"], r["change"]), (3000, 1500, 1.0))
        self.assertIsNone(row(self.report(compare=1))["median"])
        self.assertIn("not enough history", recap.render_text(self.report(compare=1)))

    def test_periods_older_than_the_logs_are_not_history(self):
        self.chat("a", self.turn(NOW - timedelta(days=1)))
        self.assertEqual(self.report(compare=3)["trend"]["earlier_periods"], 0)

    def test_phases_split_the_period(self):
        self.chat("a", self.turn(NOW - timedelta(days=2)) + self.turn(NOW - timedelta(hours=1)))  # Mon, Wed
        p = self.report(phases={"build": ["sat", "sun", "mon"], "review": ["tue", "wed"]})["phases"]
        self.assertEqual([p[k]["output_tokens"] for k in ("build", "review")], [1000, 1000])

    def test_sections_and_sprint_follow_settings_not_the_preset(self):
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        text = recap.render_text(self.report(sections=["waiting"], iterations=SPRINT))
        self.assertIn("working day 8 of 10", text)
        self.assertNotIn("SHIPPED", text)
        self.assertNotIn("Sprint ", recap.render_text(self.report("sprint", iterations=None, period="this week")))

    def test_shipped_period(self):
        for i in range(5):
            self.repo.merge(f"feat/{i}", f"Add {i}", NOW - timedelta(days=5 - i))
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        r = self.report("flowwip", period="last 2 shipped")
        self.assertEqual((r["shipped"]["count"], r["period"]["start"][:10]), (2, "2026-01-11"))
        self.assertEqual(r["grid"]["unit"], "day")
        self.repo.merge("feat/5", "Add 5", NOW - timedelta(hours=6))
        r = self.report("flowwip", period="last 1 shipped")  # one day: 12:00 to 12:00
        self.assertEqual((r["grid"]["unit"], len(r["grid"]["columns"])), ("hour", 25))
        self.assertEqual(r["grid"]["columns"][0]["label"], "Tue 12:00")
        self.assertEqual(r["grid"]["total"]["cells"][23], 1000)
        self.assertIn("Output tokens by hour", recap.render_html(r))
        r = self.report("flowwip")
        self.assertFalse(r["period"]["complete"])
        self.assertIn("Fewer changes than", recap.render_text(r))

    def test_redaction_and_private_text(self):
        self.repo.branch("feat/private-name", NOW - timedelta(days=1))
        self.repo.merge("feat/x", "Private title", NOW - timedelta(days=1))
        self.chat("a", self.turn(NOW - timedelta(hours=2), branch="feat/private-name") + self.typed(NOW - timedelta(hours=1)))
        plain = self.report()
        self.assertIn("feat/private-name", recap.render_html(plain))
        hidden = recap.apply_redaction(self.report())
        for out in (recap.render_text(hidden), recap.render_html(hidden), json.dumps(hidden)):
            for secret in ("private-name", "demo", "Private title", "secret prompt"):
                self.assertNotIn(secret, out)

    def test_page_is_self_contained_and_escaped(self):
        self.chat("a", self.turn(NOW - timedelta(hours=1), cwd="/gone/<img src=x>"))
        page = recap.render_html(self.report())
        self.assertNotRegex(page, r"<script|<link|<img|https?://|url\(|@import")
        self.assertIn("prefers-color-scheme:dark", page)

    def test_command_line(self):
        self.chat("a", self.turn(NOW - timedelta(hours=1)))
        (self.root / ".claude").mkdir()
        self.projects.rename(self.root / ".claude" / "projects")
        cfg, page = self.root / "c.json", self.root / "out.html"

        def run(config, *args):
            cfg.write_text(json.dumps(config))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(Path, "home", lambda: self.root), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e, \
                    mock.patch.object(sys, "argv", ["burn", "--config", str(cfg)] + list(args)):
                cb.main()
            return e.exception.code, out.getvalue(), err.getvalue()

        code, out, _ = run({"recap": {"time_zone": "UTC"}}, "--recap", "--json", "--html", str(page))
        self.assertEqual((code, json.loads(out)["usage"]["output_tokens"]), (0, 1000))
        self.assertTrue(page.read_text().startswith("<!DOCTYPE html>"))
        code, _, err = run({"recap": {"perod": "x"}}, "--recap")
        self.assertEqual(code, 2)
        self.assertIn("recap.perod", err)
        self.assertEqual(run({}, "--day", "2026-01-14")[0], 2)


if __name__ == "__main__":
    unittest.main()
