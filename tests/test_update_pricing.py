import contextlib
import importlib.machinery
import importlib.util
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.helpers import REPO_ROOT, assistant_lines, write_jsonl


def load_update_pricing():
    path = REPO_ROOT / "update-pricing"
    loader = importlib.machinery.SourceFileLoader("update_pricing_under_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


up = load_update_pricing()

# Synthetic page in the official Markdown layout (made-up model names and rates).
PAGE = """\
# Pricing

## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Alpha 9.5 | $8 / MTok | $10 / MTok | $16 / MTok | $0.20 / MTok<sup>1</sup> | $40 / MTok |
| Claude Beta 9 | $5 / MTok | $6.25 / MTok | $10 / MTok | $0.50 / MTok | $25 / MTok |
| Claude Gamma 8.1 ([retired, except on Cloud X (managed) and Y](https://example.invalid/d)) | $15 / MTok | $18.75 / MTok | $30 / MTok | $1.50 / MTok | $75 / MTok |
| Claude Delta 9.5 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |
| Claude Delta 9.5 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |
| Claude Epsilon 9 | $3 / MTok | $3.75 / MTok | $6 / MTok | $0.30 / MTok | $15 / MTok |

*<sup>1 footnote</sup>*

## Feature-specific pricing

### Data residency pricing

US-only inference incurs a 1.1x multiplier on all token pricing categories.

### Fast mode pricing

| Model | Input | Output |
| ----- | ----- | ----- |
| Claude Alpha 9.5 | $16 USD / MTok | $80 USD / MTok |
"""


class ParseOfficial(unittest.TestCase):
    def setUp(self):
        self.models, self.modifiers = up.parse_official(PAGE)

    def test_rows_become_ids_with_all_five_rates(self):
        self.assertEqual(sorted(self.models), ["claude-alpha-9-5", "claude-beta-9", "claude-delta-9-5",
                                               "claude-epsilon-9", "claude-gamma-8-1"])
        self.assertEqual({f: self.models["claude-alpha-9-5"][f] for f in up.FIELDS},
                         {"input": 8.0, "output": 40.0, "cache_write": 10.0,
                          "cache_write_1h": 16.0, "cache_read": 0.2})
        self.assertTrue(all(m["source"] == "anthropic" for m in self.models.values()))

    def test_nested_parentheses_in_notes_do_not_leak_into_the_id(self):
        self.assertEqual(self.models["claude-gamma-8-1"]["cache_write_1h"], 30.0)

    def test_long_prompt_tier(self):
        d = self.models["claude-delta-9-5"]
        self.assertEqual(d["input"], 0.1)
        self.assertEqual(d["long_prompt"], {"above_tokens": 100_000, "input": 0.5, "output": 2.5,
                                            "cache_write": 0.625, "cache_write_1h": 1.0,
                                            "cache_read": 0.05})

    def test_fast_mode_and_residency_modifiers(self):
        self.assertEqual(self.models["claude-alpha-9-5"]["fast_multiplier"], 2.0)
        self.assertNotIn("fast_multiplier", self.models["claude-beta-9"])
        self.assertEqual(self.modifiers, {"inference_geo_us": 1.1})

    def test_changed_page_format_is_an_error_not_partial_rates(self):
        with self.assertRaises(up.PageFormatError):
            up.parse_official("# Pricing\n\nNo table here.\n")
        broken = PAGE.replace("| Claude Beta 9 | $5 / MTok |", "| Claude Beta 9 | contact sales |")
        with self.assertRaises(up.PageFormatError):
            up.parse_official(broken)


class MergeAndDiff(unittest.TestCase):
    def test_official_wins_and_litellm_only_fills_gaps(self):
        official, _ = up.parse_official(PAGE)
        existing = {
            "claude-beta-9": {"input": 4.0, "output": 25.0, "cache_write": 6.25, "cache_read": 0.5},
            "claude-beta-9-20990101": {"input": 4.0, "output": 25.0},     # stale dated alias
            "claude-old-1": {"input": 1.0, "output": 2.0},                # not on the page
            "claude-hand-2": {"input": 1.0, "output": 2.0, "source": "manual"},
        }
        litellm = {
            "claude-alpha-9-5": {"input": 99.0, "output": 99.0},          # official wins
            "claude-alpha-9-5-20990101": {"input": 99.0, "output": 99.0},  # covered by official base
            "claude-old-1": {"input": 1.5, "output": 3.0},                # fills a legacy gap
            "claude-hand-2": {"input": 9.0, "output": 9.0},               # manual entries stay
            "claude-new-3": {"input": 2.0, "output": 4.0},
        }
        merged, report = up.merge(existing, official, litellm)
        self.assertEqual(merged["claude-beta-9"]["input"], 5.0)
        self.assertEqual(merged["claude-alpha-9-5"]["input"], 8.0)
        self.assertNotIn("claude-beta-9-20990101", merged)
        self.assertNotIn("claude-alpha-9-5-20990101", merged)
        self.assertEqual(merged["claude-old-1"], {"input": 1.5, "output": 3.0, "source": "litellm"})
        self.assertEqual(merged["claude-hand-2"]["input"], 1.0)
        self.assertEqual(merged["claude-new-3"]["source"], "litellm")
        self.assertEqual(report["removed"], {"claude-beta-9-20990101": "claude-beta-9"})
        self.assertEqual(report["litellm_superseded"], 2)

    def test_kept_entries_are_counted_not_listed_as_changes(self):
        official, _ = up.parse_official(PAGE)
        existing = dict(official)
        existing.update({f"claude-legacy-{i}": {"input": 1.0, "output": 2.0, "source": "legacy"}
                         for i in range(9)})
        merged, report = up.merge(existing, official)
        lines, changed = up.diff(existing, merged, report)
        self.assertFalse(changed)
        self.assertEqual(len(lines), 1)
        self.assertIn("rates unchanged: 14 entries (5 anthropic, 9 legacy)", lines[0])
        self.assertNotIn("kept", "\n".join(lines))

    def test_a_rate_change_is_listed(self):
        official, _ = up.parse_official(PAGE)
        existing = {k: dict(v) for k, v in official.items()}
        existing["claude-beta-9"]["cache_read"] = 0.4
        merged, report = up.merge(existing, official)
        lines, changed = up.diff(existing, merged, report)
        self.assertTrue(changed)
        self.assertIn("~ claude-beta-9  cache_read: 0.4 → 0.5", "\n".join(lines))


class LogCheck(unittest.TestCase):
    def _logs(self, tmp, models):
        ts = datetime.now(tz=timezone.utc)
        lines = []
        for i, m in enumerate(models):
            lines += assistant_lines(ts, m, {"input_tokens": 1, "output_tokens": 1}, f"m{i}", f"r{i}", blocks=2)
        write_jsonl(Path(tmp) / "-proj" / "s.jsonl", lines)
        return Path(tmp)

    def test_unpriced_models_are_found_once_per_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            counts = up.models_in_logs(self._logs(tmp, ["claude-beta-9", "claude-zeta-1", "claude-zeta-1",
                                                        "<synthetic>"]), days=30)
        self.assertEqual(counts["claude-zeta-1"], 2)
        official, _ = up.parse_official(PAGE)
        self.assertEqual(up.unpriced_in_logs(official, counts), {"claude-zeta-1": 2})

    def test_main_exits_3_when_a_logged_model_stays_unpriced(self):
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "pricing.md"
            page.write_text(PAGE)
            out = Path(tmp) / "pricing.json"
            out.write_text("{}")
            logs = self._logs(Path(tmp) / "logs", ["claude-alpha-9-5", "claude-zeta-1"])
            saved = up.PRICING_FILE
            up.PRICING_FILE = out
            try:
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    code = up.main(["--official-file", str(page), "--logs", str(logs), "--yes"])
                written = json.loads(out.read_text())
                with contextlib.redirect_stdout(io.StringIO()) as again:
                    second = up.main(["--official-file", str(page), "--no-log-check"])
            finally:
                up.PRICING_FILE = saved
        self.assertEqual(code, 3)
        self.assertIn("claude-zeta-1 (1 msgs)", err.getvalue())
        self.assertEqual(written["claude-alpha-9-5"]["source"], "anthropic")
        self.assertEqual(written["_sources"]["anthropic"]["url"], up.OFFICIAL_PAGE)
        self.assertRegex(written["_sources"]["anthropic"]["retrieved"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(written["_modifiers"]["inference_geo_us"], 1.1)
        self.assertEqual(second, 0)
        self.assertIn("no rate changes", again.getvalue())


class Extract(unittest.TestCase):
    def test_extract_maps_fields_and_skips_aliases(self):
        data = {
            "claude-x": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
                         "cache_creation_input_token_cost": 1.25e-6,
                         "cache_creation_input_token_cost_above_1hr": 2e-6,
                         "cache_read_input_token_cost": 1e-7},
            "claude-y": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},
            "claude-x-v1:0": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},
            "claude-x@2026": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},
            "claude-nocost": {"litellm_provider": "anthropic"},
            "gpt-whatever": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},
        }
        fresh, skipped = up.extract(data)
        self.assertEqual(sorted(fresh), ["claude-x", "claude-y"])
        self.assertEqual(fresh["claude-x"], {"input": 1.0, "output": 5.0, "cache_write": 1.25,
                                             "cache_write_1h": 2.0, "cache_read": 0.1})
        # rates LiteLLM lacks stay absent (burn reports them unpriced), never None or guessed
        self.assertEqual(fresh["claude-y"], {"input": 1.0, "output": 5.0})
        self.assertEqual(skipped, ["claude-nocost"])

    def test_litellm_pin_is_explicit_and_dated(self):
        self.assertRegex(up.LITELLM_COMMIT, r"^[0-9a-f]{40}$")
        self.assertRegex(up.LITELLM_COMMIT_DATE, r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("{ref}", up.LITELLM_URL_TEMPLATE)


class PricingFile(unittest.TestCase):
    """The shipped pricing.json: official rates for every model seen in the
    operator's logs on 2026-12-14."""

    def setUp(self):
        self.pricing = json.loads((REPO_ROOT / "burn_cli" / "pricing.json").read_text())

    def test_logged_models_have_official_rates(self):
        for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2",
                      "claude-opus-5", "claude-sonnet-5", "claude-fable-5-1", "claude-fable-5",
                      "claude-sonnet-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-haiku-4-5"):
            entry = self.pricing.get(model)
            self.assertIsNotNone(entry, model)
            self.assertEqual(entry.get("source"), "anthropic", model)
            for f in up.FIELDS:
                self.assertIsInstance(entry.get(f), (int, float), f"{model}.{f}")

    def test_spot_rates_from_the_official_page(self):
        p = self.pricing
        self.assertEqual([p["claude-fable-5-2"][f] for f in up.FIELDS], [8.0, 40.0, 10.0, 16.0, 0.2])
        self.assertEqual([p["claude-opus-5-5"][f] for f in up.FIELDS], [4.0, 20.0, 5.0, 8.0, 0.2])
        self.assertEqual(p["claude-sonnet-5-5"]["cache_read"], 0.1)
        self.assertEqual(p["claude-haiku-5-5"]["long_prompt"]["above_tokens"], 100_000)

    def test_source_note_and_date(self):
        src = self.pricing["_sources"]["anthropic"]
        self.assertEqual(src["url"], "https://platform.claude.com/docs/en/about-claude/pricing")
        self.assertRegex(src["retrieved"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertNotIn("_source", self.pricing)


if __name__ == "__main__":
    unittest.main()
