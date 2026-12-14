import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import assistant_lines, load_module, user_line, write_jsonl

cb = load_module()

TS = datetime(2026, 1, 10, 9, 0, tzinfo=timezone.utc)
USAGE = {"input_tokens": 100, "output_tokens": 50,
         "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 2000}


def parse(records):
    with tempfile.TemporaryDirectory() as tmp:
        path = write_jsonl(Path(tmp) / "s.jsonl", records)
        return cb._parse_jsonl(path, "-x", None)


class LookupPricing(unittest.TestCase):
    def test_exact_and_date_stripped(self):
        self.assertIsNotNone(cb._lookup_pricing("claude-sonnet-4-6"))
        self.assertIsNotNone(cb._lookup_pricing("claude-sonnet-4-6-20991231"))

    def test_unknown_returns_none_not_a_fallback_rate(self):
        self.assertIsNone(cb._lookup_pricing("claude-made-up-9"))
        self.assertIsNone(cb._lookup_pricing("sonnet"))
        self.assertFalse(hasattr(cb, "_FALLBACK_PRICING"))


class UnpricedModels(unittest.TestCase):
    def setUp(self):
        cb._warned_models.clear()

    def test_unknown_model_is_counted_but_not_priced(self):
        records = [user_line(TS, "hello")]
        records += assistant_lines(TS, "claude-made-up-9", USAGE, "m1", "r1")
        records += assistant_lines(TS + timedelta(minutes=1), "claude-sonnet-4-6", USAGE, "m2", "r2")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = parse(records)
        self.assertEqual(s["messages"], 2)
        self.assertEqual(s["unpriced_tokens"], 3150)
        self.assertEqual(s["unpriced_models"], ["claude-made-up-9"])
        p = cb.PRICING["claude-sonnet-4-6"]
        only_known = (100 * p["input"] + 50 * p["output"] + 1000 * p["cache_write"]
                      + 2000 * p["cache_read"]) / 1e6
        self.assertAlmostEqual(s["cost"], only_known, places=9)
        self.assertIn("claude-made-up-9", err.getvalue())

    def test_warning_is_emitted_once_per_model(self):
        records = []
        for i in range(5):
            records += assistant_lines(TS + timedelta(minutes=i), "claude-made-up-9", USAGE, f"m{i}", f"r{i}")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            parse(records)
            parse(records)
        self.assertEqual(err.getvalue().count("claude-made-up-9"), 1)

    def test_synthetic_is_zero_cost_silent_and_not_dominant(self):
        records = assistant_lines(TS, "<synthetic>", {"input_tokens": 0, "output_tokens": 0}, "m0", "r0")
        records += assistant_lines(TS + timedelta(minutes=1), "<synthetic>", {"input_tokens": 0, "output_tokens": 0}, "m1", "r1")
        records += assistant_lines(TS + timedelta(minutes=2), "claude-sonnet-4-6", USAGE, "m2", "r2")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = parse(records)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(s["unpriced_tokens"], 0)
        self.assertEqual(s["model"], "claude-sonnet-4-6")

    def test_cost_marker_names_the_unpriced_tokens(self):
        self.assertEqual(cb.fmt_cost(240.23, unpriced=576_000, width=0), "$240.23 + 576K unpriced")
        self.assertEqual(cb.fmt_cost(1.5, width=0), "$1.50")
        self.assertNotIn("unpriced", cb.fmt_cost(1.5, unpriced=0, mark_w=14))
        # nothing priced at all: no dollar figure that could pass for a total
        self.assertEqual(cb.fmt_cost(0.0, unpriced=47_100_000, width=0), "— + 47.1M unpriced")

    def test_marker_column_keeps_rows_aligned(self):
        mw = cb.mark_width([0, 576_000, 47_100_000])
        rows = [cb.fmt_cost(d, u, mark_w=mw) for d, u in ((12.0, 0), (3.5, 576_000), (0.0, 47_100_000))]
        self.assertEqual(len({len(r) for r in rows}), 1, rows)
        self.assertEqual(cb.mark_width([0, 0]), 0)


class OneHourCacheWrites(unittest.TestCase):
    def setUp(self):
        cb._warned_models.clear()
        cb.PRICING["claude-test-model"] = {"input": 1.0, "output": 10.0,
                                           "cache_write": 1.25, "cache_read": 0.1}

    def tearDown(self):
        cb.PRICING.pop("claude-test-model", None)

    def test_split_prefers_breakdown(self):
        u = {"cache_creation_input_tokens": 1000,
             "cache_creation": {"ephemeral_5m_input_tokens": 400, "ephemeral_1h_input_tokens": 600}}
        self.assertEqual(cb.cache_write_split(u), (400, 600))

    def test_split_without_breakdown_is_all_5m(self):
        self.assertEqual(cb.cache_write_split({"cache_creation_input_tokens": 1000}), (1000, 0))

    def test_missing_1h_rate_is_unpriced_and_loud_not_guessed(self):
        """Earlier code billed 1h writes at 2x the 5m rate when the entry had no
        cache_write_1h (2.5x input, not the official 2x). A missing rate is
        now never guessed."""
        u1 = {"cache_creation_input_tokens": 1_000_000,
              "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1_000_000}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(cb.calc_cost("claude-test-model", u1))
        self.assertIn("cache_write_1h", err.getvalue())

    def test_missing_rate_only_matters_when_used(self):
        u5 = {"input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000,
              "cache_creation": {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 0}}
        self.assertAlmostEqual(cb.calc_cost("claude-test-model", u5), 1.0 + 1.25)

    def test_explicit_cache_write_1h_rate_wins(self):
        cb.PRICING["claude-test-model"]["cache_write_1h"] = 3.0
        u1 = {"cache_creation_input_tokens": 1_000_000,
              "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
        self.assertAlmostEqual(cb.calc_cost("claude-test-model", u1), 3.0)

    def test_shipped_rates_bill_1h_writes_at_the_1h_price(self):
        """Regression for the 2026-10-06 finding: 1h writes priced at the 5m rate."""
        # 100K tokens: at (not over) Claude Haiku 5.5's long-prompt threshold
        one_hour = {"cache_creation_input_tokens": 100_000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100_000}}
        five_min = {"cache_creation_input_tokens": 100_000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 100_000, "ephemeral_1h_input_tokens": 0}}
        for model, rate_5m, rate_1h in (("claude-opus-5-5", 5.0, 8.0), ("claude-fable-5-2", 10.0, 16.0),
                                        ("claude-sonnet-5-5", 2.5, 4.0), ("claude-haiku-5-5", 0.125, 0.2)):
            self.assertAlmostEqual(cb.calc_cost(model, five_min), rate_5m / 10, msg=model)
            self.assertAlmostEqual(cb.calc_cost(model, one_hour), rate_1h / 10, msg=model)

    def test_session_tracks_1h_tokens(self):
        usage = dict(USAGE)
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": 250, "ephemeral_1h_input_tokens": 750}
        cb.PRICING["claude-test-model"]["cache_write_1h"] = 2.0
        s = parse(assistant_lines(TS, "claude-test-model", usage, "m1", "r1", blocks=2))
        self.assertEqual(s["cache_creation_tokens"], 1000)
        self.assertEqual(s["cache_creation_1h_tokens"], 750)


class RateModifiers(unittest.TestCase):
    def setUp(self):
        cb._warned_models.clear()
        cb.PRICING["claude-tiered"] = {
            "input": 0.1, "output": 0.5, "cache_write": 0.125, "cache_write_1h": 0.2, "cache_read": 0.01,
            "long_prompt": {"above_tokens": 100_000, "input": 0.5, "output": 2.5, "cache_write": 0.625,
                            "cache_write_1h": 1.0, "cache_read": 0.05},
        }
        cb.PRICING["claude-fast"] = {"input": 4.0, "output": 20.0, "cache_write": 5.0,
                                     "cache_write_1h": 8.0, "cache_read": 0.2, "fast_multiplier": 2.0}

    def tearDown(self):
        cb.PRICING.pop("claude-tiered", None)
        cb.PRICING.pop("claude-fast", None)

    def test_prompt_at_threshold_uses_base_rates(self):
        u = {"input_tokens": 0, "cache_read_input_tokens": 100_000, "output_tokens": 1_000_000}
        self.assertAlmostEqual(cb.calc_cost("claude-tiered", u), 100_000 / 1e6 * 0.01 + 0.5)

    def test_prompt_over_threshold_uses_long_prompt_rates_for_every_bucket(self):
        # prompt length counts input + cache reads + cache writes
        u = {"input_tokens": 10, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 0,
             "output_tokens": 1_000_000}
        expected = 10 / 1e6 * 0.5 + 100_000 / 1e6 * 0.05 + 2.5
        self.assertAlmostEqual(cb.calc_cost("claude-tiered", u), expected)
        self.assertAlmostEqual(cb.calc_uncached_cost("claude-tiered", u), 100_010 / 1e6 * 0.5 + 2.5)

    def test_fast_mode_applies_the_entry_multiplier(self):
        u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "speed": "fast"}
        self.assertAlmostEqual(cb.calc_cost("claude-fast", u), 2 * (4.0 + 20.0))
        u["speed"] = "standard"
        self.assertAlmostEqual(cb.calc_cost("claude-fast", u), 4.0 + 20.0)

    def test_fast_mode_without_multiplier_is_unpriced_and_loud(self):
        u = {"input_tokens": 1_000_000, "output_tokens": 0, "speed": "fast"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIsNone(cb.calc_cost("claude-tiered", u))
        self.assertIn("fast mode", err.getvalue())

    def test_us_inference_geo_uses_the_file_modifier(self):
        u = {"input_tokens": 1_000_000, "output_tokens": 0, "inference_geo": "us"}
        with mock.patch.dict(cb.PRICING_META, {"_modifiers": {"inference_geo_us": 1.1}}):
            self.assertAlmostEqual(cb.calc_cost("claude-fast", u), 4.4)
        with mock.patch.dict(cb.PRICING_META, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(cb.calc_cost("claude-fast", u))
        u["inference_geo"] = "global"
        self.assertAlmostEqual(cb.calc_cost("claude-fast", u), 4.0)


if __name__ == "__main__":
    unittest.main()
