#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the inference meter's agent side: the reading priced from credproxy's token counts
(.nsight/meters/inference/counts.json) and the preset's prices (.nsight/prices.json), its coverage, the
`(estimate)` marker on the cost banner, and the config tool's view of the meter.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "agent" / "hooks"
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import _nsight_limits as LM  # noqa: E402
import _nsight_session_config as sc  # noqa: E402
import nsight_provider  # noqa: E402

PRICES = {"version": 1, "format": "anthropic", "as_of": "2026-12-02", "source": "test",
          "models": {"claude-opus-5*": {"input": 5.0, "output": 25.0, "cache_read": 0.5,
                                        "cache_write_5m": 6.25, "cache_write_1h": 10.0},
                     "claude-opus-5-5*": {"input": 10.0, "output": 50.0}}}
FALLBACK = {"input": 1.0, "output": 2.0}


def counts(models, incomplete=0, unparsed=0, updated=1234.5):
    return {"version": 1, "models": models, "incomplete": incomplete, "unparsed": unparsed,
            "updated": updated}


class Clone(unittest.TestCase):
    """A session clone with the prices file, the counters file and a host record."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "clone"
        self.inf = self.root / ".nsight" / "meters" / "inference"
        self.inf.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)

    def write(self, count_doc=None, prices=None):
        if count_doc is not None:
            (self.inf / "counts.json").write_text(
                count_doc if isinstance(count_doc, str) else json.dumps(count_doc))
        if prices is not None:
            (self.root / ".nsight" / "prices.json").write_text(
                prices if isinstance(prices, str) else json.dumps(prices))

    def caps(self, caps):
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"limits": {"cost_usd": caps}}))

    def reading(self):
        return LM.inference_reading(self.root)


class Pricing(Clone):
    def test_pricing_arithmetic_is_count_times_price_per_million(self):
        self.write(counts({"claude-opus-5-20260101": {"input": 1_000_000, "output": 200_000,
                                                      "cache_read": 4_000_000,
                                                      "cache_write_5m": 100_000,
                                                      "cache_write_1h": 50_000}}), PRICES)
        r = self.reading()
        want = 5.0 + 0.2 * 25.0 + 4 * 0.5 + 0.1 * 6.25 + 0.05 * 10.0
        self.assertAlmostEqual(r.pop("spent"), want, places=9)
        self.assertEqual(r, {"meter": "inference", "essential": True, "unit": "usd", "cap": None,
                             "coverage": "complete", "as_of": 1234.5})

    def test_a_model_priced_by_the_fallback_is_assumed(self):
        self.write(counts({"claude-opus-5": {"input": 1_000_000},
                           "mystery": {"input": 1_000_000, "output": 1_000_000}}),
                   {**PRICES, "models": {**PRICES["models"], "*": FALLBACK}})
        r = self.reading()
        self.assertEqual(r["coverage"], "assumed")
        self.assertAlmostEqual(r["spent"], 5.0 + 1.0 + 2.0)

    def test_the_shipped_openai_table_prices_cache_writes_as_complete_coverage(self):
        with tempfile.TemporaryDirectory() as home:
            models = nsight_provider.load_presets("codex", Path(home), REPO_ROOT / "libexec")["openai"].prices["models"]
        self.write(counts({"gpt-5.3-codex": {"input": 1_000_000, "cache_read": 1_000_000,
                                             "cache_write": 1_000_000, "output": 1_000_000}}),
                   {"version": 1, "format": "openai", "as_of": "2026-12-02", "source": "test",
                    "models": models})
        r = self.reading()
        self.assertEqual(r["coverage"], "complete")
        self.assertAlmostEqual(r["spent"], 1.75 + 0.175 + 1.75 + 14.0)

    def test_a_model_with_no_price_and_no_fallback_is_partial_and_contributes_zero(self):
        self.write(counts({"claude-opus-5": {"input": 1_000_000},
                           "mystery": {"input": 9_000_000}}), PRICES)
        r = self.reading()
        self.assertEqual(r["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 5.0)
        # A bucket the model's row does not price contributes 0 and is partial too.
        self.write(counts({"claude-opus-5-5": {"input": 1_000_000, "cache_read": 1_000_000}}))
        r = self.reading()
        self.assertEqual(r["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 10.0)

    def test_a_proxy_file_with_models_folded_into_other_is_read(self):
        # credproxy keeps 64 model keys; the rest go under _other, priced by the "*" row.
        sys.path.insert(0, str(REPO_ROOT / "harness" / "images" / "proxy"))
        try:
            import counters
            from usage_tap import Measured
        finally:
            sys.path.pop(0)
        store = counters.Counters(str(self.inf))
        for i in range(100):
            store.add(Measured("claude-opus-5-%03d-%s" % (i, "x" * 200),
                               {"input": 1_000_000, "output": 0}, True), "anthropic")
        store.flush()
        self.assertIn(counters.OTHER, json.loads((self.inf / "counts.json").read_text())["models"])
        self.write(prices={**PRICES, "models": {**PRICES["models"], "*": FALLBACK}})
        r = self.reading()
        self.assertEqual(r["coverage"], "assumed")
        self.assertAlmostEqual(r["spent"], 64 * 5.0 + 36 * 1.0)
        self.write(prices=PRICES)
        r = self.reading()
        self.assertEqual(r["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 64 * 5.0)

    def test_incomplete_or_unparsed_makes_partial(self):
        for inc, unp in ((1, 0), (0, 1), (2, 5)):
            with self.subTest(incomplete=inc, unparsed=unp):
                self.write(counts({"claude-opus-5": {"input": 1_000_000}}, inc, unp), PRICES)
                r = self.reading()
                self.assertEqual(r["coverage"], "partial")
                self.assertAlmostEqual(r["spent"], 5.0)
        self.write(counts({}), PRICES)
        self.assertEqual(self.reading()["coverage"], "complete")
        self.assertEqual(self.reading()["spent"], 0.0)

    def test_bad_values_are_ignored_not_fatal(self):
        bad_counts = counts({"claude-opus-5": {"input": 1_000_000, "output": -5,
                                               "cache_read": "9", "cache_write_5m": True,
                                               "cache_write_1h": None},
                             "claude-opus-5-5": "junk"},
                            incomplete="x", unparsed=-1)
        self.write(json.dumps(bad_counts).replace('"input": 1000000',
                                                  '"input": 1000000, "x": NaN'), PRICES)
        r = self.reading()
        self.assertAlmostEqual(r["spent"], 5.0)
        prices = {**PRICES, "models": {"claude-opus-5*": {"input": 5.0, "output": float("inf")},
                                       "bad*": "junk"}}
        self.write(counts({"claude-opus-5": {"input": 1_000_000, "output": 1}, "bad": {"input": 1}}),
                   json.dumps(prices))  # inf is written as Infinity
        r = self.reading()
        self.assertAlmostEqual(r["spent"], 5.0)
        self.assertEqual(r["coverage"], "partial")


class NoReading(Clone):
    def test_missing_or_corrupt_or_symlinked_or_oversized_files_give_no_reading(self):
        good = counts({"claude-opus-5": {"input": 1}})
        self.write(good, PRICES)
        self.assertIsNotNone(self.reading())
        prices_path = self.root / ".nsight" / "prices.json"
        counts_path = self.inf / "counts.json"
        cases = {
            "prices absent": lambda: prices_path.unlink(),
            "counts absent": lambda: counts_path.unlink(),
            "prices corrupt": lambda: self.write(prices="{nope"),
            "counts corrupt": lambda: self.write("[1, 2"),
            "counts not an object": lambda: self.write([1, 2]),
            "prices wrong version": lambda: self.write(prices={**PRICES, "version": 2}),
            "prices bool version": lambda: self.write(prices={**PRICES, "version": True}),
            "counts wrong version": lambda: self.write({**good, "version": 2}),
            "prices unknown format": lambda: self.write(prices={**PRICES, "format": "gemini"}),
            "prices models not a table": lambda: self.write(prices={**PRICES, "models": []}),
            "counts models not a table": lambda: self.write({**good, "models": "x"}),
            "prices oversized": lambda: self.write(
                prices={**PRICES, "source": "x" * (64 << 10)}),
            "counts oversized": lambda: self.write({**good, "pad": "x" * (64 << 10)}),
        }
        for label, breaking in cases.items():
            with self.subTest(label):
                self.write(good, PRICES)
                breaking()
                self.assertIsNone(self.reading())
                self.assertNotIn("inference", LM.meter_readings(self.root))
        # A symlink (to a valid file) is not read, nor is a directory or a FIFO in its place.
        for path in (prices_path, counts_path):
            with self.subTest(symlink=path.name):
                self.write(good, PRICES)
                real = Path(self._tmp.name) / ("real-" + path.name)
                real.write_text(path.read_text())
                path.unlink()
                path.symlink_to(real)
                self.assertIsNone(self.reading())
                path.unlink()
            with self.subTest(directory=path.name):
                path.mkdir()
                self.assertIsNone(self.reading())
                path.rmdir()
            with self.subTest(fifo=path.name):
                os.mkfifo(path)
                self.assertIsNone(self.reading())
                path.unlink()
        # A symlinked counters directory is not followed either.
        self.write(good, PRICES)
        moved = Path(self._tmp.name) / "elsewhere"
        self.inf.rename(moved)
        self.inf.symlink_to(moved)
        self.assertIsNone(self.reading())

    def test_a_session_with_no_counters_has_no_inference_reading(self):
        (self.root / ".nsight" / "meters" / "alpha.json").write_text(json.dumps({
            "meter": "alpha", "essential": True, "unit": "usd", "spent": 1.0, "cap": None,
            "coverage": "complete", "as_of": 1.0}))
        self.write(prices=PRICES)
        self.assertIsNone(self.reading())
        self.assertEqual(sorted(LM.meter_readings(self.root)), ["alpha"])
        self.inf.rmdir()
        self.assertEqual(sorted(LM.meter_readings(self.root)), ["alpha"])
        self.caps({"inference": 1.0})
        self.assertEqual(LM.over_cap(LM.host_limits(self.root), LM.meter_readings(self.root)), [])
        self.assertEqual(LM.cost_banner(self.root), "")
        # Nothing at all under .nsight: still no reading, nothing raises.
        self.assertIsNone(LM.inference_reading(Path(self._tmp.name) / "nowhere"))
        self.assertEqual(LM.meter_readings(Path(self._tmp.name) / "nowhere"), {})


class OverCap(Clone):
    def test_the_reading_feeds_over_cap_and_the_banner_carries_the_estimate_suffix(self):
        self.write(counts({"claude-opus-5": {"input": 2_000_000}}), PRICES)
        self.caps({"inference": 5.0})
        readings = LM.meter_readings(self.root)
        self.assertEqual(readings["inference"], self.reading())
        over = LM.over_cap(LM.host_limits(self.root), readings)
        self.assertEqual(over, [{"meter": "inference", "spent": 10.0, "cap": 5.0,
                                 "coverage": "complete"}])
        self.assertTrue(LM.cost_banner(self.root).startswith(
            "COST BUDGET REACHED: inference has spent $10.00 of its $5.00 budget. "))
        self.write(counts({"claude-opus-5": {"input": 2_000_000}}, incomplete=1))
        self.assertTrue(LM.cost_banner(self.root).startswith(
            "COST BUDGET REACHED: inference has spent $10.00 of its $5.00 budget (estimate). "))
        self.assertEqual(LM.over_text({"meter": "alpha", "spent": 1.0, "cap": 1.0}),
                         "alpha has spent $1.00 of its $1.00 budget")
        self.assertEqual(LM.over_text({"meter": "alpha", "spent": 1.0, "cap": 1.0,
                                      "coverage": "assumed"}),
                         "alpha has spent $1.00 of its $1.00 budget (estimate)")

    def test_over_cap_ignores_coverage_for_the_threshold(self):
        self.caps({"inference": 5.0})
        for inc, unp, tokens, over in ((1, 0, 999_999, False), (1, 0, 2_000_000, True),
                                       (0, 2, 2_000_000, True), (0, 0, 999_999, False),
                                       (0, 0, 1_000_000, True)):
            with self.subTest(incomplete=inc, unparsed=unp, tokens=tokens):
                self.write(counts({"claude-opus-5": {"input": tokens}}, inc, unp), PRICES)
                got = LM.over_cap(LM.host_limits(self.root), LM.meter_readings(self.root))
                self.assertEqual(bool(got), over)
        # Partial at exactly the cap trips.
        self.write(counts({"claude-opus-5": {"input": 1_000_000}}, unparsed=4), PRICES)
        got = LM.over_cap({"cost_usd": {"inference": 5.0}}, LM.meter_readings(self.root))
        self.assertEqual(got, [{"meter": "inference", "spent": 5.0, "cap": 5.0,
                                "coverage": "partial"}])


REPORTED = {"version": 1, "format": "anthropic", "cost": "reported"}


def reported_counts(models, incomplete=0):
    """models: name -> (responses, cost_n, cost_nusd)."""
    return counts({m: {"responses": r, "cost_n": n, "cost_nusd": usd} for m, (r, n, usd) in models.items()},
                  incomplete=incomplete)


class ReportedCost(Clone):
    def test_the_reading_is_the_summed_reported_cost(self):
        self.write(reported_counts({"vendor-a/model-a": (3, 3, 1_500_000_000),
                                    "vendor-b/model-b": (1, 1, 500_000_000)}), REPORTED)
        reading = self.reading()
        self.assertAlmostEqual(reading["spent"], 2.0)
        self.assertEqual(reading["coverage"], "complete")

    def test_an_uncosted_response_is_partial_and_the_banner_says_estimate(self):
        self.write(reported_counts({"vendor-a/model-a": (4, 3, 2_000_000_000)}), REPORTED)
        self.caps({"inference": 1.5})
        reading = self.reading()
        self.assertAlmostEqual(reading["spent"], 2.0)
        self.assertEqual(reading["coverage"], "partial")
        self.assertTrue(LM.cost_banner(self.root).startswith(
            "COST BUDGET REACHED: inference has spent $2.00 of its $1.50 budget (estimate). "))

    def test_over_cap_fires_at_the_reported_sum(self):
        self.write(reported_counts({"vendor-a/model-a": (2, 2, 1_000_000_000)}), REPORTED)
        for cap, over in ((1.01, False), (1.0, True)):
            with self.subTest(cap=cap):
                self.caps({"inference": cap})
                got = LM.over_cap(LM.host_limits(self.root), LM.meter_readings(self.root))
                self.assertEqual(bool(got), over)
                if over:
                    self.assertEqual(got, [{"meter": "inference", "spent": 1.0, "cap": 1.0,
                                            "coverage": "complete"}])


class NoCostReportedTests(Clone):
    def flag(self):
        return LM.inference_no_cost_reported(self.root)

    def test_true_when_reported_preset_counted_responses_but_no_cost(self):
        self.write(reported_counts({"vendor-a/model-a": (2, 0, 0),
                                    "vendor-b/model-b": (1, 0, 0)}), REPORTED)
        self.assertIs(self.flag(), True)

    def test_false_when_some_response_carried_a_cost(self):
        self.write(reported_counts({"vendor-a/model-a": (2, 1, 5), "vendor-b/model-b": (1, 0, 0)}),
                   REPORTED)
        self.assertIs(self.flag(), False)

    def test_false_for_a_table_priced_preset(self):
        self.write(reported_counts({"vendor-a/model-a": (3, 0, 0)}), PRICES)
        self.assertIs(self.flag(), False)

    def test_false_when_no_responses_counted(self):
        self.write(counts({"vendor-a/model-a": {"input": 100}}), REPORTED)
        self.assertIs(self.flag(), False)

    def test_false_when_files_absent(self):
        self.assertIs(self.flag(), False)
        self.write(prices=REPORTED)
        self.assertIs(self.flag(), False)

    def test_false_on_malformed_counts(self):
        self.write({"version": 1, "models": []}, REPORTED)
        self.assertIs(self.flag(), False)
        self.write(counts({"vendor-a/model-a": {"responses": "3", "cost_n": 0}}), REPORTED)
        self.assertIs(self.flag(), False)


class Hooks(Clone):
    EVENTS = [{"id": "00000000", "ts": "2026-01-01T00:00:00Z", "role": "seed",
               "outcome": {"config": {}}, "summary": []}]

    def setUp(self):
        super().setUp()
        (self.root / ".nsight" / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in self.EVENTS))

    def frontier(self):
        r = subprocess.run([str(HOOKS / "nsight-frontier")], cwd=self.root, capture_output=True,
                           text=True, env=dict(os.environ, NSIGHT_BACKEND="claude"), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines()

    def test_the_guard_denies_dispatch_when_inference_is_over(self):
        self.write(counts({"claude-opus-5": {"input": 2_000_000}}), PRICES)
        self.caps({"inference": 5.0})

        def fire(subagent):
            payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_use_id": "t",
                       "agent_type": "orch", "cwd": str(self.root), "tool_name": "Agent",
                       "tool_input": {"subagent_type": subagent, "prompt": "go"}}
            r = subprocess.run([sys.executable, str(HOOKS / "guard-cost-dispatch")],
                               input=json.dumps(payload), text=True, capture_output=True,
                               cwd=self._tmp.name, timeout=60)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return r.stdout

        hso = json.loads(fire("propose"))["hookSpecificOutput"]
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("inference has spent $10.00 of its $5.00 budget", hso["permissionDecisionReason"])
        self.assertEqual(fire("nsight-notify"), "")
        self.caps({"inference": 50.0})
        self.assertEqual(fire("propose"), "")


class ConfigTool(unittest.TestCase):
    NAME = "inference-test"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "sessions" / self.NAME
        (self.root / ".nsight").mkdir(parents=True)
        self.home = base / "home"
        self.record = self.home / "sessions" / self.NAME / "host.json"
        self.record.parent.mkdir(parents=True)
        self.record.write_text(json.dumps({"name": self.NAME}))
        extra = base / "integrations"
        (extra / "alpha").mkdir(parents=True)
        (extra / "alpha" / "integration.toml").write_text(
            'name = "alpha"\ndescription = "A meter"\n[meter]\n')
        self.env = dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_SESSIONS=str(base / "sessions"),
                        NSIGHT_HOST_JSON=str(self.record), NSIGHT_INTEGRATIONS=str(extra),
                        HOME=str(base / "elsewhere"))  # a path under HOME is shown as ~/...

    def tool(self, *args):
        argv = [sys.executable, str(HOOKS / "nsight-session-config"), "--root", str(self.root),
                "--operator", *args]
        return subprocess.run(argv, capture_output=True, text=True, cwd=self.root, env=self.env)

    def configure(self, agent, preset):
        (self.home / "provider").mkdir(exist_ok=True)
        (self.home / "provider" / (agent + ".toml")).write_text(
            'preset = "%s"\ncredential = "api-key"\n' % preset)
        d = self.home / "credentials" / agent
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        (d / "secret").write_text("sk-abc12345\n")
        os.chmod(d / "secret", 0o600)

    def limits(self):
        return json.loads(self.record.read_text()).get("limits")

    def plain_presets(self):
        """Operator presets with neither [prices] nor a reported cost."""
        for agent, extra in (("claude", ""), ("codex", 'path = "/v1"\n')):
            d = self.home / "presets" / agent
            d.mkdir(parents=True, exist_ok=True)
            (d / "plain.toml").write_text(
                'name = "plain"\nupstream = "https://gateway.example.com"\n%scredentials = ["api-key"]\n'
                % extra)

    def test_inference_is_a_declared_meter_for_the_config_tool(self):
        self.assertIsNone(sc.undeclared_meter_warning("cost_usd.inference"))
        self.configure("claude", "anthropic")
        r = self.tool("set", "limits.cost_usd.inference", "20")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.tool("set", "limits.cost_usd.beta", "5")
        for cmd in ("describe", "show"):
            out = self.tool(cmd).stdout
            line = next(x for x in out.splitlines() if x.strip().startswith("inference:"))
            self.assertNotIn("no installed integration declares", line, cmd)

    def test_setting_an_inference_cap_on_an_unpriced_preset_warns_on_stderr_and_still_succeeds(
            self):
        self.plain_presets()
        self.configure("claude", "plain")
        r = self.tool("set", "limits.cost_usd.inference", "20")
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertIn("warning", r.stderr)
        self.assertIn("claude/plain", r.stderr)
        # The fix, worded as nsight-provider's refusal: the file to edit, or the cap to unset.
        self.assertEqual(
            r.stderr,
            "nsight-session-config: warning: preset claude/plain has no [prices] and its provider does not report cost, so the session "
            "cannot launch with limits.cost_usd.inference set: add [prices] (as_of, source and "
            '[prices.models."<model glob>"] rows) to %s, or remove the budget with: nsight session config '
            "%s unset limits.cost_usd.inference\n" % (self.home / "provider" / "claude.toml", self.NAME))
        self.assertEqual(self.limits(), {"cost_usd": {"inference": 20}})
        # A codex session reads the codex selection.
        self.record.write_text(json.dumps({"name": self.NAME, "backend": "codex"}))
        self.configure("codex", "openai")
        r = self.tool("set", "limits.cost_usd.inference", "30")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.configure("codex", "plain")
        r = self.tool("set", "limits.cost_usd.inference", "30")
        self.assertEqual(r.returncode, 0)
        self.assertIn("codex/plain", r.stderr)
        # A preset that reports its cost is metered without [prices]: no warning.
        self.configure("codex", "openrouter")
        r = self.tool("set", "limits.cost_usd.inference", "30")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        # Nothing resolvable (no selection): silent, still stored.
        (self.home / "provider" / "codex.toml").unlink()
        r = self.tool("set", "limits.cost_usd.inference", "40")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.limits(), {"cost_usd": {"inference": 40}})
        # Another meter's cap never resolves the preset.
        self.configure("codex", "plain")
        r = self.tool("set", "limits.cost_usd.alpha", "1")
        self.assertEqual((r.returncode, r.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
