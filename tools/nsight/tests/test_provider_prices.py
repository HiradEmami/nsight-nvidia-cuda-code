#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prices in presets, the usage object routes give credproxy, and the inference budget check in
`nsight-provider prepare`.
"""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_pricing  # noqa: E402
import nsight_provider  # noqa: E402
from nsight_provider import ProviderError, prices_file, resolve, routes, usage_route  # noqa: E402
from tests.helpers import load_script  # noqa: E402
from tests.test_credproxy import credproxy  # noqa: E402

LIBEXEC = REPO / "libexec"
CLI = LIBEXEC / "nsight-provider"
NAME = "demo-session"

PRICED_CLAUDE = """name = "priced"
upstream = "https://gateway.example.com"
credentials = ["api-key"]

[prices]
as_of = "2026-12-02"
source = "https://example.com/pricing"

[prices.models."model-a*"]
input = 3
output = 15.0
cache_read = 0.3
cache_write_5m = 3.75
cache_write_1h = 6

[prices.models."model-b"]
input = 1
output = 5
"""

PRICED_CODEX = """name = "priced"
upstream = "https://gateway.example.com"
path = "/backend-api/codex"
credentials = ["api-key"]

[prices]
as_of = "2026-12-02"
source = "https://example.com/pricing"

[prices.models."gpt-x*"]
input = 1.25
cache_read = 0.125
output = 10
"""

REPORTED = {"claude": """name = "reported"
upstream = "https://gateway.example.com"
credentials = ["api-key"]
cost = "reported"
""", "codex": """name = "reported"
upstream = "https://gateway.example.com"
path = "/v1"
credentials = ["api-key"]
cost = "reported"
"""}

UNPRICED = {"claude": """name = "plain"
upstream = "https://gateway.example.com"
credentials = ["api-key"]
""", "codex": """name = "plain"
upstream = "https://gateway.example.com"
path = "/v1"
credentials = ["api-key"]
"""}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.preset("claude", "priced", PRICED_CLAUDE)
        self.preset("codex", "priced", PRICED_CODEX)
        for agent, text in UNPRICED.items():
            self.preset(agent, "plain", text)
        for agent, text in REPORTED.items():
            self.preset(agent, "reported", text)

    def preset(self, agent, name, text):
        d = self.home / "presets" / agent
        d.mkdir(parents=True, exist_ok=True)
        f = d / (name + ".toml")
        f.write_text(text)
        return f

    def configure(self, agent, preset, extra=""):
        (self.home / "provider").mkdir(exist_ok=True)
        (self.home / "provider" / (agent + ".toml")).write_text(
            'preset = "%s"\ncredential = "api-key"\n%s' % (preset, extra))
        d = self.home / "credentials" / agent
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        f = d / "secret"
        f.write_text("sk-test-0123456789\n")
        os.chmod(f, 0o600)

    def resolved(self, agent, preset, extra=""):
        self.configure(agent, preset, extra)
        return resolve(agent, self.home, LIBEXEC)

    def load(self, agent, name):
        return nsight_provider.load_presets(agent, self.home, LIBEXEC)[name]

    def refused(self, agent, text, *needles):
        f = self.preset(agent, "bad", text)
        with self.assertRaises(ProviderError) as cm:
            nsight_provider.load_presets(agent, self.home, LIBEXEC)
        msg = str(cm.exception)
        self.assertIn(str(f), msg)
        for n in needles:
            self.assertIn(n, msg)
        f.unlink()
        return msg


def _bad(table, agent="claude"):
    head = ('name = "bad"\nupstream = "https://gateway.example.com"\n'
            + ('path = "/v1"\n' if agent == "codex" else "") + 'credentials = ["api-key"]\n\n')
    return head + table


class Prices(Base):
    def test_a_preset_with_prices_loads(self):
        p = self.load("claude", "priced")
        self.assertEqual(p.prices, {
            "as_of": "2026-12-02", "source": "https://example.com/pricing",
            "models": {"model-a*": {"input": 3.0, "output": 15.0, "cache_read": 0.3,
                                    "cache_write_5m": 3.75, "cache_write_1h": 6.0},
                       "model-b": {"input": 1.0, "output": 5.0}}})
        for v in p.prices["models"]["model-a*"].values():
            self.assertIs(type(v), float)
        self.assertEqual(self.load("claude", "plain").prices, {})
        self.assertIn("prices", nsight_provider._PRESET_KEYS)
        self.assertIn("prices", nsight_provider._SELECTION_KEYS)

    def test_unknown_bucket_for_the_agents_format_is_refused(self):
        # cache_write_5m is Anthropic's; a Codex (OpenAI) preset may not name it, nor Claude OpenAI's cache_write.
        self.refused("codex", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\ncache_write_5m = 1\n',
                                   "codex"), "cache_write_5m")
        self.refused("claude", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\ncache_write = 1\n'),
                     "cache_write")
        self.refused("claude", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\nreasoning = 1\n'),
                     "reasoning")

    def test_bad_values_are_refused(self):
        for value in ("-1", "nan", "inf", "-inf", "true", '"3"', "10000.5", "20000"):
            with self.subTest(value=value):
                self.refused("claude", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\ninput = %s\n'
                                            % value), "input")
        # The limits are inclusive: 0 and 10000 load.
        self.preset("claude", "edge", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\n'
                                           'input = 0\noutput = 10000\n').replace('"bad"', '"edge"'))
        self.assertEqual(self.load("claude", "edge").prices["models"]["m"], {"input": 0.0, "output": 10000.0})
        # as_of and source: printable strings of at most 200 characters, and both present.
        for table in ('[prices]\nas_of = 2026-12-02\nsource = "y"\n[prices.models."m"]\ninput = 1\n',
                      '[prices]\nas_of = "x"\nsource = "%s"\n[prices.models."m"]\ninput = 1\n' % ("s" * 201),
                      '[prices]\nas_of = "a\\nb"\nsource = "y"\n[prices.models."m"]\ninput = 1\n',
                      '[prices]\nsource = "y"\n[prices.models."m"]\ninput = 1\n',
                      '[prices]\nas_of = "x"\nsource = "y"\n',
                      '[prices]\nas_of = "x"\nsource = "y"\nsurprise = 1\n[prices.models."m"]\ninput = 1\n',
                      '[prices]\nas_of = "x"\nsource = "y"\n[prices.models."m"]\n',
                      'prices = "cheap"\n'):
            with self.subTest(table=table):
                self.refused("claude", _bad(table), "prices")

    def test_bad_glob_and_too_many_entries_are_refused(self):
        for glob in ("", "a b", "m[0-9]", "m?", "x" * 81, "é"):
            with self.subTest(glob=glob):
                self.refused("claude", _bad('[prices]\nas_of = "x"\nsource = "y"\n[prices.models.%s]\ninput = 1\n'
                                            % json.dumps(glob)), "prices")
        entries = "".join('[prices.models."m%d"]\ninput = 1\n' % i for i in range(201))
        self.refused("claude", _bad('[prices]\nas_of = "x"\nsource = "y"\n' + entries), "200")
        entries = "".join('[prices.models."m%d"]\ninput = 1\n' % i for i in range(200))
        self.preset("claude", "many", _bad('[prices]\nas_of = "x"\nsource = "y"\n' + entries)
                    .replace('"bad"', '"many"'))
        self.assertEqual(len(self.load("claude", "many").prices["models"]), 200)

    def test_selection_override_replaces_adds_and_can_add_a_fallback(self):
        extra = ('[prices]\nas_of = "2026-12-03"\n'
                 '[prices.models."model-b"]\ninput = 2\n'
                 '[prices.models."model-c"]\noutput = 9\n'
                 '[prices.models."*"]\ninput = 4\noutput = 20\n')
        p = self.resolved("claude", "priced", extra).preset
        self.assertEqual(p.prices["as_of"], "2026-12-03")
        self.assertEqual(p.prices["source"], "https://example.com/pricing")  # kept: not given
        self.assertEqual(p.prices["models"]["model-b"], {"input": 2.0, "output": 5.0})  # merged by token kind
        self.assertEqual(p.prices["models"]["model-c"], {"output": 9.0})  # a new glob: as given
        self.assertEqual(p.prices["models"]["*"], {"input": 4.0, "output": 20.0})
        self.assertEqual(p.prices["models"]["model-a*"]["output"], 15.0)  # untouched
        # The selection goes through the same rules, and its errors name the selection file.
        self.configure("claude", "priced", '[prices.models."m"]\ninput = -1\n')
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn(str(self.home / "provider" / "claude.toml"), str(cm.exception))
        # A selection that prices an unpriced preset gives as_of, source and models itself.
        self.configure("claude", "plain", '[prices.models."m"]\ninput = 1\n')
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn(str(self.home / "provider" / "claude.toml"), str(cm.exception))
        p = self.resolved("claude", "plain", '[prices]\nas_of = "d"\nsource = "s"\n[prices.models."*"]\ninput = 1\n'
                          ).preset
        self.assertEqual(p.prices, {"as_of": "d", "source": "s", "models": {"*": {"input": 1.0}}})

    def test_an_override_of_one_token_kind_keeps_the_shipped_rows_other_prices(self):
        p = self.resolved("claude", "priced", '[prices.models."model-a*"]\noutput = 20\n').preset
        self.assertEqual(p.prices["models"]["model-a*"],
                         {"input": 3.0, "output": 20.0, "cache_read": 0.3, "cache_write_5m": 3.75,
                          "cache_write_1h": 6.0})
        self.assertEqual(p.prices["models"]["model-b"], {"input": 1.0, "output": 5.0})
        p = self.resolved("codex", "priced", '[prices.models."gpt-x*"]\ncache_read = 0\n').preset
        loaded = self.load("codex", "priced").prices["models"]["gpt-x*"]
        self.assertEqual(p.prices["models"]["gpt-x*"], {**loaded, "cache_read": 0.0})

    def test_routes_carry_the_usage_object_per_agent(self):
        r = self.resolved("claude", "priced")
        self.assertEqual(usage_route(r), {"format": "anthropic", "path": "/v1/messages"})
        self.assertEqual(routes(r)["routes"][0]["usage"],
                         {"format": "anthropic", "path": "/v1/messages", "require_counters": False})
        r = self.resolved("codex", "priced")
        self.assertEqual(routes(r)["routes"][0]["usage"],
                         {"format": "openai", "path": "/backend-api/codex/responses", "require_counters": False})
        r = self.resolved("codex", "plain")
        self.assertEqual(usage_route(r), {"format": "openai", "path": "/v1/responses"})
        # An unpriced preset still counts: the usage object does not depend on prices.
        self.assertIn("usage", routes(self.resolved("claude", "plain"))["routes"][0])

    def test_routes_pass_credproxys_route_check(self):
        for agent in ("claude", "codex"):
            for preset in ("priced", "plain"):
                route = routes(self.resolved(agent, preset))["routes"][0]
                credproxy.check_route(route)

    def test_prices_file_shape_and_none_when_unpriced(self):
        self.assertIsNone(prices_file(self.resolved("claude", "plain")))
        doc = json.loads(prices_file(self.resolved("claude", "priced")))
        self.assertEqual(doc, {"version": 1, "format": "anthropic", "as_of": "2026-12-02",
                               "source": "https://example.com/pricing",
                               "models": {"model-a*": {"input": 3.0, "output": 15.0, "cache_read": 0.3,
                                                       "cache_write_5m": 3.75, "cache_write_1h": 6.0},
                                          "model-b": {"input": 1.0, "output": 5.0}}})
        doc = json.loads(prices_file(self.resolved("codex", "priced")))
        self.assertEqual((doc["format"], list(doc["models"])), ("openai", ["gpt-x*"]))

    def test_buckets_match_the_proxys_golden(self):
        usage_tap = load_script(REPO / "harness/images/proxy/usage_tap.py", "usage_tap")
        self.assertEqual(nsight_provider.BUCKETS, usage_tap.BUCKETS)
        self.assertEqual(set(nsight_provider.USAGE_FORMAT), set(nsight_provider.AGENTS))
        self.assertLessEqual(set(nsight_provider.USAGE_FORMAT.values()), set(usage_tap.BUCKETS))


class Prepare(Base):
    def setUp(self):
        super().setUp()
        self.d = self.home / "sessions" / NAME
        self.d.mkdir(parents=True)

    def cap(self, value):
        (self.d / "host.json").write_text(json.dumps({"limits": {"cost_usd": {"inference": value}}}))

    def run_cli(self, *args, **extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        env["NSIGHT_HOME"] = str(self.home)
        # A home that holds none of the test's files: a path under HOME is shown as ~/...
        env["HOME"] = str(self.home / "elsewhere")
        env.update(extra_env)
        return subprocess.run([sys.executable, str(CLI), *args], capture_output=True, text=True,
                              env=env, timeout=60)

    def route(self, name="routes.json"):
        return json.loads((self.d / name).read_text())["routes"][0]

    def test_prepare_refuses_when_an_inference_cap_is_set_on_an_unpriced_preset_and_names_the_fix(self):
        self.configure("claude", "plain")
        self.cap(5)
        r = self.run_cli("prepare", NAME, "claude")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip(),
                         'nsight-provider: inference budget $5 is set but preset claude/plain has no [prices] and its '
                         'provider does not report cost: add '
                         '[prices] (as_of, source and [prices.models."<model glob>"] rows) to %s, or remove '
                         "the budget with: nsight session config %s unset limits.cost_usd.inference"
                         % (self.home / "provider" / "claude.toml", NAME))
        self.assertFalse((self.d / "routes.json").exists())
        # Under the home directory the path reads as the README writes it.
        r = self.run_cli("prepare", NAME, "claude", HOME=str(self.home.parent))
        self.assertIn("to ~/%s/provider/claude.toml, or remove" % self.home.name, r.stderr)

    def test_check_prices_accepts_a_reported_preset(self):
        self.configure("claude", "reported")
        self.assertEqual(self.run_cli("check-prices", "claude", "5").returncode, 0)

    def test_prepare_with_a_cap_on_a_reported_preset(self):
        self.configure("claude", "reported")
        self.cap(2.5)
        r = self.run_cli("prepare", NAME, "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        u = self.route()["usage"]
        self.assertIs(u["require_counters"], True)
        self.assertIs(u["report_cost"], True)
        self.assertEqual(json.loads((self.d / "prices.json").read_text())["cost"], "reported")

    def test_check_prices_refuses_a_cap_on_an_unpriced_preset_before_a_session_exists(self):
        self.configure("claude", "plain")
        r = self.run_cli("check-prices", "claude", "5")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip(),
                         'nsight-provider: inference budget $5 is set but preset claude/plain has no [prices] and its '
                         'provider does not report cost: add '
                         '[prices] (as_of, source and [prices.models."<model glob>"] rows) to %s, or drop '
                         "--cost-budget inference= (or limits.cost_usd.inference from the spec)"
                         % (self.home / "provider" / "claude.toml"))
        self.configure("claude", "priced")
        self.assertEqual(self.run_cli("check-prices", "claude", "5").returncode, 0)
        self.configure("codex", "priced")
        self.assertEqual(self.run_cli("check-prices", "codex", "0").returncode, 0)
        for bad in (("claude",), ("claude", "five"), ("gemini", "5")):
            self.assertEqual(self.run_cli("check-prices", *bad).returncode, 2, bad)

    def test_prepare_without_a_cap_writes_routes_without_require_counters_and_runs(self):
        for agent, preset in (("claude", "plain"), ("claude", "priced"), ("codex", "priced")):
            with self.subTest(agent=agent, preset=preset):
                self.configure(agent, preset)
                r = self.run_cli("prepare", NAME, agent)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIs(self.route()["usage"]["require_counters"], False)
        # An invalid cap is no cap.
        self.cap("five")
        self.configure("claude", "plain")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)

    def test_prepare_with_a_cap_and_prices_sets_require_counters_and_writes_prices_json(self):
        self.configure("claude", "priced")
        self.cap(2.5)
        r = self.run_cli("prepare", NAME, "claude")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.route()["usage"],
                         {"format": "anthropic", "path": "/v1/messages", "require_counters": True})
        f = self.d / "prices.json"
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o644)
        self.assertEqual(json.loads(f.read_text())["models"]["model-b"], {"input": 1.0, "output": 5.0})
        self.assertEqual([p.name for p in self.d.iterdir() if p.name.startswith(".")], [])  # no temp files left

    def test_prepare_removes_a_stale_prices_json_for_an_unpriced_preset(self):
        self.configure("claude", "priced")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        self.assertTrue((self.d / "prices.json").is_file())  # priced, no cap: written all the same
        self.configure("claude", "plain")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        self.assertFalse((self.d / "prices.json").exists())

    def test_the_review_preparation_neither_refuses_nor_requires_counters(self):
        # bin/nsight's review pod prepares the session's own files with --review: its proxy has no
        # counters mount, so a cap neither refuses it nor makes the proxy require counters.
        self.cap(5)
        self.configure("claude", "plain")
        r = self.run_cli("prepare", NAME, "claude", "--review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("usage", self.route("routes.review.json"))  # the review proxy counts nothing
        self.configure("claude", "priced")
        r = self.run_cli("prepare", NAME, "claude", "--review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("usage", self.route("routes.review.json"))
        self.assertTrue((self.d / "prices.json").is_file())
        self.assertEqual(self.run_cli("prepare", NAME, "claude", "--surprise").returncode, 2)

    def test_a_review_preparation_leaves_the_session_proxys_routes_alone(self):
        self.cap(5)
        self.configure("claude", "priced")
        self.assertEqual(self.run_cli("prepare", NAME, "claude").returncode, 0)
        before = (self.d / "routes.json").read_text()
        self.assertIs(self.route()["usage"]["require_counters"], True)
        r = self.run_cli("prepare", NAME, "claude", "--review")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.d / "routes.json").read_text(), before)
        self.assertNotIn("usage", self.route("routes.review.json"))

    def test_the_review_proxy_serves_its_routes_without_counting_or_complaining(self):
        self.configure("claude", "priced")
        self.assertEqual(self.run_cli("prepare", NAME, "claude", "--review").returncode, 0)
        routes = json.loads((self.d / "routes.review.json").read_text())["routes"]
        for r in routes:
            credproxy.check_route(r)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):  # no counters directory: the review pod mounts none
            self.assertIsNone(credproxy.open_metering(routes, str(self.home / "no-counters")))
        self.assertEqual(err.getvalue(), "")

ANTHROPIC_ROWS = {  # id -> (input, cache_write_5m, cache_write_1h, cache_read, output)
    "claude-fable-5-2": (8, 10, 16, 0.20, 40), "claude-mythos-5-2": (8, 10, 16, 0.20, 40),
    "claude-fable-5-1": (10, 12.50, 20, 0.25, 50), "claude-mythos-5-1": (10, 12.50, 20, 0.25, 50),
    "claude-fable-5": (10, 12.50, 20, 1, 50), "claude-mythos-5": (10, 12.50, 20, 1, 50),
    "claude-opus-5-5": (4, 5, 8, 0.20, 20), "claude-opus-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-8": (5, 6.25, 10, 0.50, 25), "claude-opus-4-7": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-6": (5, 6.25, 10, 0.50, 25), "claude-opus-4-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": (15, 18.75, 30, 1.50, 75), "claude-opus-4": (15, 18.75, 30, 1.50, 75),
    "claude-sonnet-5-5": (2, 2.50, 4, 0.10, 10), "claude-sonnet-5": (2, 2.50, 4, 0.20, 10),
    "claude-sonnet-4-6": (3, 3.75, 6, 0.30, 15), "claude-sonnet-4-5": (3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4": (3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50), "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
ANTHROPIC_BUCKETS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
OPENAI_ROWS = {  # id -> (input, cache_read, cache_write = input, output)
    "gpt-6.2-astra": (8.00, 0.40, 8.00, 40.00), "gpt-6.2-sol": (2.00, 0.10, 2.00, 10.00),
    "gpt-6-astra": (10.00, 1.00, 10.00, 50.00), "gpt-6.1-sol": (2.00, 0.10, 2.00, 10.00),
    "gpt-6.1-terra": (1.00, 0.05, 1.00, 5.00), "gpt-6-luna": (0.10, 0.01, 0.10, 0.50),
    "gpt-6-sol": (2.00, 0.20, 2.00, 10.00), "gpt-5.6-sol": (5.00, 0.50, 5.00, 30.00),
    "gpt-5.6-terra": (2.00, 0.20, 2.00, 12.00), "gpt-5.6-luna": (0.20, 0.02, 0.20, 1.20),
    "gpt-5.5": (5.00, 0.50, 5.00, 30.00), "gpt-5.4": (2.50, 0.25, 2.50, 15.00),
    "gpt-5.4-mini": (0.75, 0.075, 0.75, 4.50), "gpt-5.4-nano": (0.20, 0.02, 0.20, 1.25),
    "gpt-5.3-codex": (1.75, 0.175, 1.75, 14.00), "gpt-5.2": (1.75, 0.175, 1.75, 14.00),
    "gpt-5.1": (1.25, 0.125, 1.25, 10.00), "gpt-5": (1.25, 0.125, 1.25, 10.00),
    "gpt-5-mini": (0.25, 0.025, 0.25, 2.00), "gpt-5-nano": (0.05, 0.005, 0.05, 0.40),
    "gpt-4.1": (2.00, 0.50, 2.00, 8.00), "gpt-4.1-mini": (0.40, 0.10, 0.40, 1.60),
    "gpt-4o": (2.50, 1.25, 2.50, 10.00), "gpt-4o-mini": (0.15, 0.075, 0.15, 0.60), "o3": (2.00, 0.50, 2.00, 8.00),
}
OPENAI_BUCKETS = ("input", "cache_read", "cache_write", "output")
FULL_PRICES = """
[prices]
as_of = "2026-12-03"
source = "https://example.com/own"

[prices.models."m*"]
input = 1
output = 2
"""


class ReportedCost(Base):
    def test_parse(self):
        for agent in ("claude", "codex"):
            p = self.load(agent, "reported")
            self.assertEqual((p.cost, p.prices), ("reported", {}))
            self.assertEqual(self.load(agent, "priced").cost, "")
            self.assertEqual(self.load(agent, "plain").cost, "")

    def test_only_reported_is_accepted_and_not_with_prices(self):
        self.refused("claude", _bad('cost = "free"\n'), "cost")
        msg = self.refused("claude", _bad('cost = "reported"\n' + FULL_PRICES))
        self.assertIn("cost", msg)
        self.assertIn("prices", msg)

    def test_a_selection_with_cost_and_prices_is_refused(self):
        self.configure("claude", "plain", 'cost = "reported"\n' + FULL_PRICES)
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("cost", str(cm.exception))
        self.assertIn("prices", str(cm.exception))
        self.configure("claude", "plain", 'cost = "free"\n')
        with self.assertRaises(ProviderError):
            resolve("claude", self.home, LIBEXEC)

    def test_resolve_later_layer_replaces(self):
        r = self.resolved("claude", "reported", FULL_PRICES)
        self.assertEqual(r.preset.cost, "")
        self.assertEqual(r.preset.prices["as_of"], "2026-12-03")
        r = self.resolved("claude", "priced", 'cost = "reported"\n')
        self.assertEqual((r.preset.cost, r.preset.prices), ("reported", {}))
        self.configure("claude", "reported", '[prices.models."m*"]\ninput = 1\n')
        with self.assertRaises(ProviderError) as cm:
            resolve("claude", self.home, LIBEXEC)
        self.assertIn("needs as_of, source", str(cm.exception))

    def test_prices_file_is_the_marker(self):
        for agent, fmt in (("claude", "anthropic"), ("codex", "openai")):
            doc = json.loads(prices_file(self.resolved(agent, "reported")))
            self.assertEqual(doc, {"version": 1, "format": fmt, "cost": "reported",
                                   "source": "the provider reports each response's cost"})

    def test_route_flag(self):
        for agent in ("claude", "codex"):
            r = self.resolved(agent, "reported")
            self.assertIs(usage_route(r)["report_cost"], True)
            self.assertIs(routes(r)["routes"][0]["usage"]["report_cost"], True)
            credproxy.check_route(routes(r)["routes"][0])
            for preset in ("priced", "plain"):
                self.assertNotIn("report_cost", usage_route(self.resolved(agent, preset)))

    def test_shipped_presets_report_cost(self):
        for agent in ("claude", "codex"):
            with tempfile.TemporaryDirectory() as home:
                got = nsight_provider.load_presets(agent, Path(home), LIBEXEC, roots=[])
            self.assertEqual(got["openrouter"].cost, "reported", agent)


FALLBACKS = {"claude": (10, 12.50, 20, 1, 50), "codex": (10.00, 1.00, 10.00, 50.00)}


class ShippedPrices(unittest.TestCase):
    def shipped(self, agent, name):
        with tempfile.TemporaryDirectory() as home:
            return nsight_provider.load_presets(agent, Path(home), LIBEXEC)[name]

    def models(self, agent, name):
        return self.shipped(agent, name).prices["models"]

    def test_every_shipped_preset_that_should_be_priced_loads_priced(self):
        for agent, name in (("claude", "anthropic"), ("codex", "openai"), ("codex", "chatgpt")):
            p = self.shipped(agent, name).prices
            self.assertEqual(p["as_of"], "2026-12-02", name)
            self.assertIn("https://", p["source"], name)
            self.assertIn("*", p["models"], name)
        self.assertIn("Haiku 5.5", self.shipped("claude", "anthropic").prices["source"])
        self.assertIn("subscription", self.shipped("codex", "chatgpt").prices["source"])

    def test_openrouter_presets_stay_unpriced(self):
        self.assertEqual(self.shipped("claude", "openrouter").prices, {})
        self.assertEqual(self.shipped("codex", "openrouter").prices, {})

    def test_anthropic_longest_glob_wins(self):
        m = self.models("claude", "anthropic")
        self.assertEqual(nsight_pricing.price_for(m, "claude-opus-5-5-20260101")[0]["input"], 4.0)
        self.assertEqual(nsight_pricing.price_for(m, "claude-opus-5-20260101")[0]["input"], 5.0)
        self.assertEqual(nsight_pricing.price_for(m, "claude-haiku-5-5")[0]["output"], 0.5)

    def test_a_model_no_glob_matches_uses_the_fallback(self):
        for agent, name, buckets in (("claude", "anthropic", ANTHROPIC_BUCKETS), ("codex", "openai", OPENAI_BUCKETS)):
            prices, fallback = nsight_pricing.price_for(self.models(agent, name), "no-such-model-1")
            self.assertTrue(fallback)
            self.assertEqual(tuple(prices[b] for b in buckets), FALLBACKS[agent])

    def test_chatgpt_and_openai_tables_are_identical(self):
        self.assertEqual(self.models("codex", "chatgpt"), self.models("codex", "openai"))

    def test_spot_prices(self):
        a = self.models("claude", "anthropic")
        self.assertEqual(nsight_pricing.price_for(a, "claude-opus-5-5")[0]["input"], 4.0)
        self.assertEqual(nsight_pricing.price_for(a, "claude-opus-5-5")[0]["cache_read"], 0.20)
        self.assertEqual(nsight_pricing.price_for(a, "claude-sonnet-5-5")[0]["cache_read"], 0.10)
        self.assertEqual(nsight_pricing.price_for(a, "claude-fable-5-2")[0]["output"], 40.0)
        o = self.models("codex", "openai")
        self.assertEqual(nsight_pricing.price_for(o, "gpt-5.3-codex")[0]["output"], 14.0)
        self.assertEqual(nsight_pricing.price_for(o, "gpt-6.1-terra")[0]["cache_read"], 0.05)
        self.assertEqual(nsight_pricing.price_for(o, "gpt-6.1-terra")[0]["cache_write"], 1.0)
        self.assertEqual(nsight_pricing.price_for(o, "gpt-5.3-codex")[0]["cache_write"], 1.75)
        self.assertEqual(nsight_pricing.price_for(o, "no-such-model")[0]["cache_write"], 10.0)

    def test_every_row_of_the_price_data_resolves_to_its_own_prices(self):
        for agent, name, rows, buckets in (("claude", "anthropic", ANTHROPIC_ROWS, ANTHROPIC_BUCKETS),
                                           ("codex", "openai", OPENAI_ROWS, OPENAI_BUCKETS),
                                           ("codex", "chatgpt", OPENAI_ROWS, OPENAI_BUCKETS)):
            m = self.models(agent, name)
            for model, row in rows.items():
                for probe in (model, model + "-20260101"):
                    prices, fallback = nsight_pricing.price_for(m, probe)
                    self.assertFalse(fallback, (name, probe))
                    self.assertEqual(tuple(prices[b] for b in buckets), tuple(float(v) for v in row), (name, probe))

    def test_unlisted_siblings_of_openai_ids_use_the_fallback(self):
        o = self.models("codex", "openai")
        for model in ("gpt-5.2-pro", "o3-pro", "gpt-5-pro", "gpt-5.7"):
            self.assertTrue(nsight_pricing.price_for(o, model)[1], model)


if __name__ == "__main__":
    unittest.main()
