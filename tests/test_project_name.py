import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import load_module

cb = load_module()


class ProjectName(unittest.TestCase):
    def setUp(self):
        cb.CONFIG = {}

    def test_plain_repo(self):
        self.assertEqual(cb.project_name("/home/dev/git/demo", "x"), "git/demo")

    def test_claude_worktree_collapses_to_parent(self):
        self.assertEqual(
            cb.project_name("/home/dev/git/demo/.claude/worktrees/brave-gould-6c5d7a", "x"),
            "git/demo")

    def test_sibling_worktree_with_task_id(self):
        self.assertEqual(cb.project_name("/home/dev/git/org/converge-wcs36-wt", "x"), "org/converge")

    def test_sibling_worktree_plain(self):
        self.assertEqual(cb.project_name("/home/dev/git/org/converge-wt", "x"), "org/converge")

    def test_hyphenated_repo_not_mangled(self):
        self.assertEqual(cb.project_name("/home/dev/git/my-workspace", "x"), "git/my-workspace")
        self.assertEqual(cb.project_name("/home/dev/git/wt", "x"), "git/wt")

    def test_nested_repo_and_its_worktrees_are_one_project_apart_from_the_outer_repo(self):
        """Decision (2026-12-14): a repository nested inside another one (its own
        .git and origin, e.g. <workspace>/flutter) is its own project. Its
        worktrees fold into it, and the outer repo's worktrees fold into the
        outer repo; the two are not merged. Use project_map to merge them."""
        outer = "/home/dev/git/ws"
        self.assertEqual(cb.project_name(outer, "x"), "git/ws")
        self.assertEqual(cb.project_name(outer + "/.claude/worktrees/quiet-hopper-0a1b2c", "x"), "git/ws")
        self.assertEqual(cb.project_name(outer + "/.claude/worktrees/tidy-lovelace-3d4e5f/backend/graphql",
                                         "x"), "git/ws")
        self.assertEqual(cb.project_name(outer + "/flutter", "x"), "ws/flutter")
        self.assertEqual(cb.project_name(outer + "/flutter/.claude/worktrees/calm-turing-6a7b8c", "x"),
                         "ws/flutter")

    def test_slug_fallback(self):
        self.assertEqual(cb.project_name(None, "-home-dev-git-demo"), "demo")


class ProjectMapConfig(unittest.TestCase):
    def tearDown(self):
        cb.CONFIG = {}

    def test_regex_rule_rewrites_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"project_map": [
                {"pattern": r"^org/(.*)-feature-.*$", "replace": r"org/\1"},
                {"pattern": r"^git/scratch.*$", "replace": "scratch"},
            ]}))
            cb.CONFIG = cb.load_config(cfg)
        self.assertEqual(cb.project_name("/home/dev/git/org/converge-feature-login", "x"), "org/converge")
        self.assertEqual(cb.project_name("/home/dev/git/scratch-42", "x"), "scratch")
        self.assertEqual(cb.project_name("/home/dev/git/demo", "x"), "git/demo")

    def test_missing_config_is_empty(self):
        self.assertEqual(cb.load_config(Path("/nonexistent/burn.json")).get("_project_rules", []), [])

    def test_bad_rule_is_ignored(self):
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text(json.dumps({"project_map": [{"pattern": "("}]}))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                c = cb.load_config(cfg)
        self.assertEqual(c["_project_rules"], [])
        self.assertIn("ignoring", err.getvalue())
