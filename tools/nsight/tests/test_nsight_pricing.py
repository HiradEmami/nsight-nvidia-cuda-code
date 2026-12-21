#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight_pricing.py: the price rule (price_for), the inference meter's pricing
of the proxy's token counts (price_counts) and the operator's limits (parse_limits), shared by the
agent's hooks and the host.
"""
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import nsight_pricing as P  # noqa: E402

ANTHROPIC = {"version": 1, "format": "anthropic", "as_of": "2026-12-02", "source": "test",
             "models": {"claude-opus-5*": {"input": 5.0, "output": 25.0, "cache_read": 0.5,
                                           "cache_write_5m": 6.25, "cache_write_1h": 10.0},
                        "claude-opus-5-5*": {"input": 10.0, "output": 50.0}}}
OPENAI = {"version": 1, "format": "openai", "as_of": "2026-12-02", "source": "test",
          "models": {"gpt-6*": {"input": 2.0, "cached_input": 0.2, "output": 16.0}}}
FALLBACK = {"input": 1.0, "output": 2.0}


def counts(models, incomplete=0, unparsed=0, updated=1234.5):
    return {"version": 1, "models": models, "incomplete": incomplete, "unparsed": unparsed,
            "updated": updated}


class PriceFor(unittest.TestCase):
    def test_longest_glob_then_lexicographic_then_the_fallback(self):
        models = {"a*": {"input": 1}, "ab*": {"input": 2}, "*": {"input": 9}}
        self.assertEqual(P.price_for(models, "abc"), ({"input": 2}, False))
        self.assertEqual(P.price_for(models, "a"), ({"input": 1}, False))
        self.assertEqual(P.price_for(models, "zzz"), ({"input": 9}, True))
        self.assertEqual(P.price_for({"a*": {"input": 1}}, "zzz"), (None, False))
        self.assertEqual(P.price_for({"ab*": {"input": 1}, "a?c": {"input": 2}}, "abc"),
                         ({"input": 2}, False))  # equal length: "a?c" sorts first
        self.assertEqual(P.price_for({"a*": {"input": 1}}, "A"), (None, False))  # case-sensitive

    def test_never_raises(self):
        for models, name in ((ANTHROPIC["models"], None), (ANTHROPIC["models"], 5), (None, "a"),
                             ("junk", "a"), ([], "a"), ({1: {"input": 1}}, "a"),
                             ({"*": FALLBACK}, None)):
            with self.subTest(models=models, name=name):
                self.assertEqual(P.price_for(models, name), (None, False))


class PriceCounts(unittest.TestCase):
    def test_anthropic_buckets_per_model(self):
        r = P.price_counts(counts({
            "claude-opus-5-20260101": {"input": 1_000_000, "output": 200_000,
                                       "cache_read": 4_000_000, "cache_write_5m": 100_000,
                                       "cache_write_1h": 50_000},
            "claude-opus-5-5": {"input": 500_000, "output": 0}}), ANTHROPIC)
        first = 5.0 + 0.2 * 25.0 + 4 * 0.5 + 0.1 * 6.25 + 0.05 * 10.0
        self.assertAlmostEqual(r["spent"], first + 5.0, places=9)
        self.assertEqual(r["coverage"], "complete")
        self.assertEqual(r["as_of"], 1234.5)
        self.assertEqual((r["incomplete"], r["unparsed"]), (0, 0))
        m = r["models"]["claude-opus-5-20260101"]
        self.assertAlmostEqual(m["usd"], first, places=9)
        self.assertEqual(m["coverage"], "complete")
        self.assertEqual(m["tokens"], {"input": 1_000_000, "output": 200_000,
                                       "cache_read": 4_000_000, "cache_write_5m": 100_000,
                                       "cache_write_1h": 50_000})
        self.assertEqual(r["models"]["claude-opus-5-5"]["tokens"], {"input": 500_000})
        self.assertAlmostEqual(r["models"]["claude-opus-5-5"]["usd"], 5.0)
        self.assertEqual(r["tokens"], {"input": 1_500_000, "output": 200_000,
                                       "cache_read": 4_000_000, "cache_write_5m": 100_000,
                                       "cache_write_1h": 50_000})
        for v in r["tokens"].values():
            self.assertIs(type(v), int)

    def test_openai_buckets(self):
        r = P.price_counts(counts({"gpt-6.2-sol": {"input": 2_000_000, "cached_input": 1_000_000,
                                                   "output": 100_000}}), OPENAI)
        self.assertAlmostEqual(r["spent"], 4.0 + 0.2 + 1.6, places=9)
        self.assertEqual(r["coverage"], "complete")
        self.assertEqual(r["tokens"], {"input": 2_000_000, "cached_input": 1_000_000,
                                       "output": 100_000})

    def test_a_model_without_tokens_is_left_out(self):
        r = P.price_counts(counts({"claude-opus-5": {"input": 0}, "x": "junk"}), ANTHROPIC)
        self.assertEqual(r["models"], {})
        self.assertEqual(r["tokens"], {})
        self.assertEqual((r["spent"], r["coverage"]), (0.0, "complete"))

    def test_the_fallback_is_assumed(self):
        r = P.price_counts(counts({"claude-opus-5": {"input": 1_000_000},
                                   "mystery": {"input": 1_000_000, "output": 1_000_000}}),
                           {**ANTHROPIC, "models": {**ANTHROPIC["models"], "*": FALLBACK}})
        self.assertEqual(r["coverage"], "assumed")
        self.assertAlmostEqual(r["spent"], 5.0 + 1.0 + 2.0)
        self.assertEqual(r["models"]["claude-opus-5"]["coverage"], "complete")
        self.assertEqual(r["models"]["mystery"]["coverage"], "assumed")

    def test_a_model_without_a_row_is_partial(self):
        r = P.price_counts(counts({"claude-opus-5": {"input": 1_000_000},
                                   "mystery": {"input": 1_000_000}}), ANTHROPIC)
        self.assertEqual(r["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 5.0)
        self.assertEqual(r["models"]["mystery"], {"usd": 0.0, "coverage": "partial",
                                                  "tokens": {"input": 1_000_000}})
        self.assertEqual(r["models"]["claude-opus-5"]["coverage"], "complete")

    def test_an_unpriced_bucket_is_partial_and_the_rest_is_counted(self):
        r = P.price_counts(counts({"claude-opus-5-5": {"input": 1_000_000,
                                                       "cache_read": 1_000_000}}), ANTHROPIC)
        self.assertEqual(r["coverage"], "partial")
        self.assertEqual(r["models"]["claude-opus-5-5"]["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 10.0)
        self.assertEqual(r["tokens"]["cache_read"], 1_000_000)

    def test_a_fallback_model_with_an_unpriced_bucket_is_partial(self):
        r = P.price_counts(counts({"mystery": {"cache_read": 5}}),
                           {**ANTHROPIC, "models": {"*": FALLBACK}})
        self.assertEqual(r["models"]["mystery"]["coverage"], "partial")
        self.assertEqual(r["coverage"], "partial")

    def test_unmeasured_responses_are_partial(self):
        for kw in ({"incomplete": 1}, {"unparsed": 2}):
            with self.subTest(**kw):
                r = P.price_counts(counts({"claude-opus-5": {"input": 1}}, **kw), ANTHROPIC)
                self.assertEqual(r["coverage"], "partial")
                self.assertEqual(r["models"]["claude-opus-5"]["coverage"], "complete")
                self.assertEqual((r["incomplete"], r["unparsed"]),
                                 (kw.get("incomplete", 0), kw.get("unparsed", 0)))

    def test_odd_counter_values(self):
        r = P.price_counts(counts({"claude-opus-5": {"input": 1_000_000, "output": -5,
                                                     "cache_read": True, "x": "1"}},
                                  incomplete="junk", unparsed=None, updated="later"), ANTHROPIC)
        self.assertEqual(r["models"]["claude-opus-5"]["tokens"], {"input": 1_000_000})
        self.assertEqual((r["coverage"], r["as_of"], r["incomplete"], r["unparsed"]),
                         ("complete", 0.0, 0, 0))

    def test_unknown_format_or_bad_tables_are_none(self):
        c = counts({"claude-opus-5": {"input": 1}})
        for prices in ({**ANTHROPIC, "format": "gemini"}, {**ANTHROPIC, "models": []},
                       {k: v for k, v in ANTHROPIC.items() if k != "format"}, None, [], "x"):
            with self.subTest(prices=prices):
                self.assertIsNone(P.price_counts(c, prices))

    def test_malformed_counts_are_none(self):
        for c in (None, [], "x", {}, {"models": []}, {"models": None}):
            with self.subTest(counts=c):
                self.assertIsNone(P.price_counts(c, ANTHROPIC))

    def test_a_bucket_whose_cost_overflows_is_unpriced(self):
        r = P.price_counts(counts({"a": {"input": 1e300, "output": 1}}),
                           {**ANTHROPIC, "models": {"*": {"input": 1e300, "output": 1e6}}})
        self.assertEqual((r["spent"], r["coverage"]), (1.0, "partial"))
        self.assertEqual(r["models"]["a"]["coverage"], "partial")

    def test_a_total_that_overflows_clamps_to_the_cap(self):
        # Each bucket's cost is at most ~1.8e302, so the sum overflows only past ~1e6 of them.
        models = {"m%d" % i: {"b%d" % j: 1e150 for j in range(1000)} for i in range(1100)}
        r = P.price_counts(counts(models),
                           {**ANTHROPIC, "models": {"*": {"b%d" % j: 1.7e158 for j in range(1000)}}})
        self.assertEqual(r["spent"], P.MAX_COST_CAP)
        for m in r["models"].values():
            self.assertTrue(math.isfinite(m["usd"]))
        self.assertTrue(all(math.isfinite(v) for v in r["tokens"].values()))

    def test_a_bad_price_is_unpriced(self):
        for price in (-1, "5", None, True, float("nan")):
            with self.subTest(price=price):
                r = P.price_counts(counts({"m": {"input": 1}}),
                                   {**ANTHROPIC, "models": {"m": {"input": price}}})
                self.assertEqual(r["coverage"], "partial")
                self.assertEqual(r["spent"], 0.0)


class SumTokens(unittest.TestCase):
    """The counters without prices: what a session on a preset with no [prices] still shows."""

    def test_sums_per_model_and_per_bucket_as_price_counts_does(self):
        c = counts({"a": {"input": 10, "output": 2.9}, "b": {"input": 5, "cache_read": -1},
                    "c": {"input": 0}, "d": "x"})
        self.assertEqual(P.sum_tokens(c), {"models": {"a": {"input": 10, "output": 2},
                                                      "b": {"input": 5}},
                                           "tokens": {"input": 15, "output": 2}})
        priced = P.price_counts(c, {**ANTHROPIC, "models": {}})
        self.assertEqual(P.sum_tokens(c)["tokens"], priced["tokens"])

    def test_malformed_counts_are_none(self):
        for c in (None, [], {}, {"models": []}):
            with self.subTest(counts=c):
                self.assertIsNone(P.sum_tokens(c))


REPORTED = {"version": 1, "format": "anthropic", "cost": "reported", "source": "test"}


def _counts(models, **extra):
    return {"models": models, "updated": 5.0, **extra}


class ReportedCostTests(unittest.TestCase):
    def test_complete(self):
        r = P.price_counts(_counts({"m": {"input": 18, "output": 4, "responses": 2,
                                           "cost_n": 2, "cost_nusd": 5000}}), REPORTED)
        self.assertEqual(r["spent"], 5e-06)
        self.assertEqual(r["coverage"], "complete")
        self.assertEqual(r["models"]["m"]["coverage"], "complete")
        self.assertEqual(r["tokens"], {"input": 18, "output": 4})
        self.assertEqual(r["models"]["m"]["tokens"], {"input": 18, "output": 4})

    def test_partial(self):
        r = P.price_counts(_counts({"m": {"input": 1, "responses": 3, "cost_n": 2,
                                           "cost_nusd": 4000}}), REPORTED)
        self.assertEqual(r["spent"], 4e-06)
        self.assertEqual(r["coverage"], "partial")

    def test_older_counts_without_responses(self):
        r = P.price_counts(_counts({"m": {"input": 10, "output": 2}}), REPORTED)
        self.assertEqual(r["spent"], 0.0)
        self.assertEqual(r["coverage"], "partial")

    def test_unmeasured_makes_partial(self):
        m = {"m": {"input": 1, "responses": 1, "cost_n": 1, "cost_nusd": 1000}}
        self.assertEqual(P.price_counts(_counts(m, incomplete=1), REPORTED)["coverage"], "partial")
        self.assertEqual(P.price_counts(_counts(m, unparsed=1), REPORTED)["coverage"], "partial")

    def test_two_models_one_partial(self):
        r = P.price_counts(_counts({
            "a": {"input": 1, "responses": 1, "cost_n": 1, "cost_nusd": 1000},
            "b": {"input": 1, "responses": 2, "cost_n": 1, "cost_nusd": 2000}}), REPORTED)
        self.assertEqual(r["coverage"], "partial")
        self.assertEqual(r["models"]["a"]["coverage"], "complete")
        self.assertEqual(r["models"]["b"]["coverage"], "partial")
        self.assertAlmostEqual(r["spent"], 3e-06)

    def test_other_priced_from_its_own_sums(self):
        r = P.price_counts(_counts({"_other": {"input": 1, "responses": 1, "cost_n": 1,
                                                "cost_nusd": 7000}}), REPORTED)
        self.assertEqual(r["models"]["_other"]["usd"], 7e-06)
        self.assertEqual(r["models"]["_other"]["coverage"], "complete")

    def test_overflow(self):
        big = {"input": 1, "responses": 1, "cost_n": 1, "cost_nusd": 10 ** 300}
        r = P.price_counts(_counts({"a": dict(big), "b": dict(big)}), REPORTED)
        self.assertTrue(math.isfinite(r["spent"]))
        r = P.price_counts(_counts({"a": {**big, "cost_nusd": 1.7e308},
                                    "b": {**big, "cost_nusd": 1.7e308}}), {**REPORTED})
        self.assertTrue(math.isfinite(r["spent"]))

    def test_cost_without_tokens_is_listed(self):
        r = P.price_counts(_counts({"m": {"responses": 1, "cost_n": 1, "cost_nusd": 9000}}),
                           REPORTED)
        self.assertEqual(r["models"]["m"]["usd"], 9e-06)
        self.assertEqual(r["models"]["m"]["tokens"], {})
        self.assertEqual(r["spent"], 9e-06)

    def test_meta_only_zero_cost_is_left_out(self):
        r = P.price_counts(_counts({"m": {"responses": 1, "cost_n": 0, "cost_nusd": 0}}),
                           REPORTED)
        self.assertEqual(r["models"], {})

    def test_table_path_ignores_meta_keys(self):
        prices = {"version": 1, "format": "anthropic", "models": {"*": {"input": 1.0}}}
        r = P.price_counts(_counts({"m": {"input": 1000000, "responses": 1, "cost_n": 1,
                                           "cost_nusd": 5}}), prices)
        self.assertEqual(r["models"]["m"]["coverage"], "assumed")
        r = P.price_counts(_counts({"m": {"input": 1000000, "responses": 1, "cost_n": 1,
                                           "cost_nusd": 5}}),
                           {"version": 1, "format": "anthropic",
                            "models": {"m": {"input": 1.0}}})
        self.assertEqual(r["models"]["m"]["coverage"], "complete")
        self.assertEqual(r["tokens"], {"input": 1000000})

    def test_sum_tokens_excludes_meta(self):
        r = P.sum_tokens(_counts({"m": {"input": 3, "responses": 2, "cost_n": 2,
                                         "cost_nusd": 9}}))
        self.assertEqual(r["tokens"], {"input": 3})
        self.assertEqual(r["models"]["m"], {"input": 3})

    def test_bad_prices(self):
        c = _counts({"m": {"input": 1}})
        self.assertIsNone(P.price_counts(c, {"format": "anthropic", "cost": "other"}))
        self.assertIsNone(P.price_counts(c, {"format": "anthropic"}))
        self.assertIsNone(P.price_counts(c, {"format": "x", "cost": "reported"}))


class HooksFindIt(unittest.TestCase):
    """_nsight_limits imports nsight_pricing in both layouts: the image's (the parent of hooks/) and
    the repository's (libexec/ beside agent/)."""

    def load(self, hooks):
        # A stray nsight_pricing on the path (as one in site-packages would be) does not shadow it.
        with tempfile.TemporaryDirectory() as stray:
            (Path(stray) / "nsight_pricing.py").write_text("price_for = None\n")
            code = ("import sys; sys.path.insert(0, sys.argv[1]); sys.path.append(sys.argv[2]); "
                    "import _nsight_limits as LM; "
                    "print(LM.nsight_pricing.__file__)")
            out = subprocess.run([sys.executable, "-I", "-c", code, str(hooks), stray], check=True,
                                 capture_output=True, text=True).stdout
        return Path(out.strip()).resolve()

    def test_the_image_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            nsight = Path(tmp).resolve() / "libexec" / "nsight"
            (nsight / "hooks").mkdir(parents=True)
            for module in ("_nsight_fold.py", "_nsight_limits.py", "_nsight_session_config.py"):
                shutil.copy(REPO_ROOT / "agent" / "hooks" / module, nsight / "hooks")
            shutil.copy(REPO_ROOT / "libexec" / "nsight_pricing.py", nsight)
            self.assertEqual(self.load(nsight / "hooks"), nsight / "nsight_pricing.py")

    def test_the_repository_layout(self):
        self.assertEqual(self.load(REPO_ROOT / "agent" / "hooks"),
                         (REPO_ROOT / "libexec" / "nsight_pricing.py").resolve())


_HUGE = 10 ** 400
# (a host record's `limits`, the valid part parse_limits keeps, how many errors it reports)
LIMITS_TABLE = [
    (None, {}, 0),
    ({}, {}, 0),
    ({"max_cycles": 3}, {"max_cycles": 3}, 0),
    ({"max_cycles": 1, "cost_usd": {"alpha": 12.5, "beta": 7}},
     {"max_cycles": 1, "cost_usd": {"alpha": 12.5, "beta": 7.0}}, 0),
    ({"cost_usd": {"alpha": 0}}, {"cost_usd": {"alpha": 0.0}}, 0),
    ({"cost_usd": {"alpha": 10000000}}, {"cost_usd": {"alpha": 1e7}}, 0),
    ({"cost_usd": {"alpha": 10000000.5}}, {}, 1),
    ({"max_cycles": 0}, {}, 1),
    ({"max_cycles": -2}, {}, 1),
    ({"max_cycles": True}, {}, 1),
    ({"max_cycles": 2.0}, {}, 1),
    ({"max_cycles": "3"}, {}, 1),
    ({"max_cycles": None}, {}, 1),
    ({"max_cycles": _HUGE}, {"max_cycles": _HUGE}, 0),
    ({"max_cycles": -_HUGE}, {}, 1),
    ({"cost_usd": {"alpha": _HUGE}}, {}, 1),
    ({"cost_usd": {"alpha": math.nan, "beta": 2}}, {"cost_usd": {"beta": 2.0}}, 1),
    ({"cost_usd": {"alpha": math.inf}}, {}, 1),
    ({"cost_usd": {"alpha": -math.inf}}, {}, 1),
    ({"cost_usd": {"alpha": -1}}, {}, 1),
    ({"cost_usd": {"alpha": True}}, {}, 1),
    ({"cost_usd": {"alpha": "5"}}, {}, 1),
    ({"cost_usd": {"Alpha": 1, "a": 2, "-x": 3, "alpha\n": 4, "beta": 5}},
     {"cost_usd": {"beta": 5.0}}, 4),
    ({"cost_usd": {"a" * 33: 1}}, {}, 1),
    ({"cost_usd": [1, 2]}, {}, 1),
    ({"cost_usd": 5, "max_cycles": 4}, {"max_cycles": 4}, 1),
    ({"cost_usd": {}}, {}, 0),
    ({"max_total": 9, "max_cycles": 2}, {"max_cycles": 2}, 1),
    ([1, 2], {}, 1),
    ("30", {}, 1),
]


class ParseLimits(unittest.TestCase):
    def test_the_table(self):
        for lim, valid, n_errors in LIMITS_TABLE:
            with self.subTest(limits=repr(lim)[:80]):
                got, errors = P.parse_limits(lim)
                self.assertEqual(repr(got), repr(valid))
                self.assertEqual(len(errors), n_errors, errors)

    def test_an_error_names_the_entry_bounded_and_escaped(self):
        _, errors = P.parse_limits({"cost_usd": {"alpha": "x\n" * 300}})
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("limits.cost_usd.alpha: "))
        self.assertNotIn("\n", errors[0])
        self.assertLess(len(errors[0]), 300)


if __name__ == "__main__":
    unittest.main()
