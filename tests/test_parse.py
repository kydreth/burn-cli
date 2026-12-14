import unittest
from pathlib import Path

from tests.helpers import FIXTURES, load_module

cb = load_module()


class MultiBlockDedupe(unittest.TestCase):
    """Claude Code writes one JSONL line per content block of an assistant
    message and repeats message.id / requestId / usage on each line. Usage
    must be counted once per message, not once per line."""

    def setUp(self):
        self.session = cb._parse_jsonl(FIXTURES / "multiblock.jsonl", "-home-dev-git-demo", None)
        self.assertIsNotNone(self.session)

    def test_three_block_message_counted_once(self):
        s = self.session
        # msg_fixture_1 (3 lines) + msg_fixture_2 (1 line) = 2 messages
        self.assertEqual(s["messages"], 2)
        self.assertEqual(s["input_tokens"], 100 + 10)
        self.assertEqual(s["output_tokens"], 50 + 20)
        self.assertEqual(s["cache_creation_tokens"], 1000)
        self.assertEqual(s["cache_read_tokens"], 2000 + 3000)

    def test_cost_is_for_unique_messages_only(self):
        p = cb.PRICING["claude-sonnet-4-6"]
        expected = (
            110 / 1e6 * p["input"]
            + 70 / 1e6 * p["output"]
            + 1000 / 1e6 * p["cache_write"]
            + 5000 / 1e6 * p["cache_read"]
        )
        self.assertAlmostEqual(self.session["cost"], expected, places=9)

    def test_metadata(self):
        s = self.session
        self.assertEqual(s["project"], "git/demo")
        self.assertEqual(s["git_branch"], "main")
        self.assertEqual(s["model"], "claude-sonnet-4-6")
        self.assertEqual(s["first_task"], "Add a unit test for the parser")


class DedupeFallbacks(unittest.TestCase):
    def _parse(self, tmp, records):
        from tests.helpers import write_jsonl
        path = write_jsonl(Path(tmp) / "s.jsonl", records)
        return cb._parse_jsonl(path, "-x", None)

    def test_same_message_id_without_request_id_is_one_message(self):
        import tempfile
        from datetime import datetime, timezone
        from tests.helpers import assistant_lines
        ts = datetime(2026, 1, 10, tzinfo=timezone.utc)
        usage = {"input_tokens": 5, "output_tokens": 5}
        lines = assistant_lines(ts, "claude-sonnet-4-6", usage, "msg_a", None, blocks=2)
        for l in lines:
            del l["requestId"]
        with tempfile.TemporaryDirectory() as tmp:
            s = self._parse(tmp, lines)
        self.assertEqual(s["messages"], 1)
        self.assertEqual(s["output_tokens"], 5)

    def test_distinct_messages_are_all_counted(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        from tests.helpers import assistant_lines
        ts = datetime(2026, 1, 10, tzinfo=timezone.utc)
        usage = {"input_tokens": 1, "output_tokens": 2}
        lines = []
        for i in range(4):
            lines += assistant_lines(ts + timedelta(minutes=i), "claude-sonnet-4-6", usage,
                                     f"msg_{i}", f"req_{i}", blocks=2)
        with tempfile.TemporaryDirectory() as tmp:
            s = self._parse(tmp, lines)
        self.assertEqual(s["messages"], 4)
        self.assertEqual(s["output_tokens"], 8)

    def test_lines_without_any_id_are_each_counted(self):
        import tempfile
        from datetime import datetime, timezone
        from tests.helpers import assistant_lines
        ts = datetime(2026, 1, 10, tzinfo=timezone.utc)
        usage = {"input_tokens": 1, "output_tokens": 2}
        lines = assistant_lines(ts, "claude-sonnet-4-6", usage, None, None, blocks=3)
        for l in lines:
            del l["requestId"]
            del l["message"]["id"]
        with tempfile.TemporaryDirectory() as tmp:
            s = self._parse(tmp, lines)
        # Older logs without ids: nothing to dedupe on, keep the old behaviour
        self.assertEqual(s["messages"], 3)



class StreamedUsage(unittest.TestCase):
    """While a reply streams, Claude Code writes a line per content block; an
    early line can carry a partial output_tokens count. The final (largest)
    figures must win, not the first line's."""

    def test_later_block_with_final_output_count_wins(self):
        import tempfile
        from datetime import datetime, timezone
        from tests.helpers import assistant_lines, write_jsonl
        ts = datetime(2026, 1, 10, tzinfo=timezone.utc)
        lines = assistant_lines(ts, "claude-sonnet-4-6",
                                {"input_tokens": 3, "output_tokens": 8,
                                 "cache_read_input_tokens": 1000}, "m", "r", blocks=3)
        lines[1]["message"]["usage"]["output_tokens"] = 120
        lines[2]["message"]["usage"]["output_tokens"] = 450
        with tempfile.TemporaryDirectory() as tmp:
            s = cb._parse_jsonl(write_jsonl(Path(tmp) / "s.jsonl", lines), "-x", None)
        self.assertEqual(s["messages"], 1)
        self.assertEqual(s["output_tokens"], 450)
        self.assertEqual(s["input_tokens"], 3)
        self.assertEqual(s["cache_read_tokens"], 1000)

    def test_merge_usage_is_field_wise_max(self):
        a = {"input_tokens": 5, "output_tokens": 10, "cache_creation_input_tokens": 100,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100}}
        b = {"input_tokens": 0, "output_tokens": 30, "cache_creation_input_tokens": 0, "cache_creation": {}}
        m = cb.merge_usage(a, b)
        self.assertEqual((m["input_tokens"], m["output_tokens"], m["cache_creation_input_tokens"]), (5, 30, 100))
        self.assertEqual(m["cache_creation"]["ephemeral_1h_input_tokens"], 100)


class CrossFileDedupe(unittest.TestCase):
    """Resuming or forking a session copies its history (same uuid, timestamp,
    message.id and requestId) into a new file, possibly under another project
    directory. Each API message must be counted once overall."""

    def _write(self, root, slug, sid, lines, mtime):
        from tests.helpers import touch, write_jsonl
        path = write_jsonl(root / slug / f"{sid}.jsonl", lines)
        touch(path, mtime)
        return path

    def test_copied_history_is_counted_once_in_the_original(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        from tests.helpers import assistant_lines
        t0 = datetime(2026, 1, 10, 9, tzinfo=timezone.utc)
        u = {"input_tokens": 10, "output_tokens": 100}
        original = assistant_lines(t0, "claude-sonnet-4-6", u, "m1", "r1", blocks=2)
        original += assistant_lines(t0 + timedelta(minutes=1), "claude-sonnet-4-6", u, "m2", "r2")
        resumed = [dict(l) for l in original]  # verbatim copy of the history
        resumed += assistant_lines(t0 + timedelta(hours=1), "claude-sonnet-4-6", u, "m3", "r3")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "-home-dev-git-demo", "orig", original, t0 + timedelta(minutes=2))
            self._write(root, "-home-dev-git-demo--claude-worktrees-x", "resumed", resumed,
                        t0 + timedelta(hours=1))
            sessions = {s["id"]: s for s in cb.parse_sessions(root)}
        self.assertEqual(sessions["orig"]["messages"], 2)
        self.assertEqual(sessions["resumed"]["messages"], 1)
        self.assertEqual(sum(s["output_tokens"] for s in sessions.values()), 300)

    def test_file_holding_only_copies_is_dropped(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        from tests.helpers import assistant_lines
        t0 = datetime(2026, 1, 10, 9, tzinfo=timezone.utc)
        lines = assistant_lines(t0, "claude-sonnet-4-6", {"input_tokens": 1, "output_tokens": 1}, "m1", "r1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "-a", "first", lines, t0)
            self._write(root, "-b", "copy", lines, t0 + timedelta(hours=2))
            sessions = cb.parse_sessions(root)
        self.assertEqual([s["id"] for s in sessions], ["first"])

    def test_distinct_messages_in_two_files_are_both_counted(self):
        import tempfile
        from datetime import datetime, timezone
        from tests.helpers import assistant_lines
        t0 = datetime(2026, 1, 10, 9, tzinfo=timezone.utc)
        u = {"input_tokens": 1, "output_tokens": 1}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "-a", "one", assistant_lines(t0, "claude-sonnet-4-6", u, "m1", "r1"), t0)
            self._write(root, "-a", "two", assistant_lines(t0, "claude-sonnet-4-6", u, "m2", "r2"), t0)
            self.assertEqual(sum(s["messages"] for s in cb.parse_sessions(root)), 2)


class PerDayPerModel(unittest.TestCase):
    def test_turns_are_attributed_to_their_own_day_and_model(self):
        import tempfile
        from datetime import datetime, timedelta, timezone
        from tests.helpers import assistant_lines, write_jsonl
        d1 = datetime(2026, 1, 10, 23, 50, tzinfo=timezone.utc)
        d2 = d1 + timedelta(minutes=20)  # crosses midnight into 2026-01-11
        u = {"input_tokens": 10, "output_tokens": 10}
        lines = assistant_lines(d1, "claude-sonnet-4-6", u, "m1", "r1", blocks=2)
        lines += assistant_lines(d2, "claude-opus-4-7", u, "m2", "r2")
        lines += assistant_lines(d2 + timedelta(minutes=1), "claude-opus-4-7", u, "m3", "r3")
        with tempfile.TemporaryDirectory() as tmp:
            s = cb._parse_jsonl(write_jsonl(Path(tmp) / "s.jsonl", lines), "-x", None)
        self.assertEqual(sorted(s["days"]), ["2026-01-10", "2026-01-11"])
        self.assertEqual(s["days"]["2026-01-10"]["messages"], 1)
        self.assertEqual(s["days"]["2026-01-11"]["messages"], 2)
        self.assertEqual(s["models"]["claude-opus-4-7"]["messages"], 2)
        self.assertEqual(s["models"]["claude-sonnet-4-6"]["output"], 10)
        self.assertAlmostEqual(sum(b["cost"] for b in s["days"].values()), s["cost"])
        self.assertAlmostEqual(sum(b["cost"] for b in s["models"].values()), s["cost"])
        self.assertEqual(s["model"], "claude-opus-4-7")

    def test_uncached_cost_treats_all_context_as_fresh_input(self):
        import tempfile
        from datetime import datetime, timezone
        from tests.helpers import assistant_lines, write_jsonl
        ts = datetime(2026, 1, 10, tzinfo=timezone.utc)
        u = {"input_tokens": 0, "output_tokens": 0,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1_000_000}
        with tempfile.TemporaryDirectory() as tmp:
            s = cb._parse_jsonl(write_jsonl(Path(tmp) / "s.jsonl",
                                            assistant_lines(ts, "claude-sonnet-4-6", u, "m", "r")), "-x", None)
        p = cb.PRICING["claude-sonnet-4-6"]
        self.assertAlmostEqual(s["cost"], p["cache_read"])
        self.assertAlmostEqual(s["uncached_cost"], p["input"])


if __name__ == "__main__":
    unittest.main()
