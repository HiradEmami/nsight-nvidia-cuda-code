#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The inference meter end to end, on one machine, with no network and no podman.

The operator's side is real: `nsight-session-config --operator` writes the cap into the host record,
`nsight-provider prepare` renders routes.json and prices.json from the shipped `anthropic` preset.
The proxy is the real credproxy.py, run as its own process on that routes.json; only its way out
(`open_connection`, TLS through tinyproxy's CONNECT) is replaced by plain http to a fake Anthropic
upstream on loopback, the stand-in tests/test_credproxy.py uses. The pod's bind mounts are
copies: the counters directory, prices.json and host.json reach the session clone's .nsight/ as the
agent container sees them. The agent's side is real: the hook library, and nsight-frontier and
guard-cost-dispatch run as processes.
"""
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import Upstream
from tests.test_cost_stop import RUNNING, events_of
from tests.test_credproxy_usage import chunked, ev

REPO = Path(__file__).resolve().parent.parent
HOOKS = REPO / "agent" / "hooks"
LIBEXEC = REPO / "libexec"
CREDPROXY = REPO / "harness" / "images" / "proxy" / "credproxy.py"
sys.path.insert(0, str(HOOKS))
import _nsight_limits as LM  # noqa: E402

NAME = "e2e-session"
MODEL = "claude-fable-5-2"  # in the shipped anthropic preset: input 8, output 40, cache_read 0.20,
#                             cache_write_5m 10, cache_write_1h 16 (USD per million tokens)
USAGE = {"input_tokens": 10000, "cache_read_input_tokens": 100000, "cache_creation_input_tokens": 10000,
         "cache_creation": {"ephemeral_5m_input_tokens": 10000, "ephemeral_1h_input_tokens": 0}}
PER_REQUEST = (10000 * 8 + 10000 * 40 + 100000 * 0.20 + 10000 * 10) / 1e6  # $0.60

# Runs the real credproxy.main; the upstream host names reach the fakes over plain http. The
# route listens on port 0, and the ready file holds the port it bound.
LAUNCHER = """
import http.client, importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("credproxy", sys.argv[1])
credproxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(credproxy)
hosts = json.loads(sys.argv[2])
def open_connection(host, port, connect_timeout=15, read_timeout=600):
    if host not in hosts:
        raise OSError("no route to host")
    conn = http.client.HTTPConnection("127.0.0.1", hosts[host], timeout=connect_timeout)
    conn.connect()
    conn.sock.settimeout(read_timeout)
    return conn
credproxy.open_connection = open_connection
serve = credproxy.serve
def serve_reporting_the_port(routes, ready=None, **kw):
    servers = serve(routes, **kw)
    with open(ready + ".tmp", "w") as f:
        f.write("%d\\n" % servers[0].server_address[1])
    os.replace(ready + ".tmp", ready)
    return servers
credproxy.serve = serve_reporting_the_port
credproxy.main([sys.argv[1], sys.argv[3]])
"""


def anthropic_stream(h):
    chunked(h, [
        ev("message_start", {"type": "message_start", "message": {
            "model": MODEL, "usage": dict(USAGE, output_tokens=1)}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": "hello"}}),
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                             "usage": {"output_tokens": 10000}}),
        ev("message_stop", {"type": "message_stop"}),
    ])


def reported_stream(model, cost, input_tokens, output_tokens):
    """A Messages stream whose closing message_delta carries the provider's own cost for the
    response (the shape the hub and OpenRouter send; model names and figures are placeholders)."""
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
    if cost is not None:
        usage["cost"] = cost

    def respond(h):
        chunked(h, [
            ev("message_start", {"type": "message_start", "message": {
                "model": model, "usage": {"input_tokens": 0, "output_tokens": 0}}}),
            ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                 "usage": usage}),
            ev("message_stop", {"type": "message_stop"}),
        ])
    return respond


def brotli_reply(h):
    """A response the proxy cannot read (an encoding it does not inflate): relayed, unmeasured."""
    chunked(h, [b"\x0b\x02\x80not-really-brotli"], headers=[("content-encoding", "br")])


class InferenceEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.home = tmp / "home"
        self.sdir = self.home / "sessions" / NAME
        self.counters = self.sdir / "meters" / "inference"
        self.counters.mkdir(parents=True, mode=0o700)
        (self.sdir / "host.json").write_text(json.dumps({"backend": "claude"}))
        self.clone = tmp / "clones" / NAME
        (self.clone / ".nsight" / "meters" / "inference").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        (self.clone / ".nsight" / "events.jsonl").write_text(  # a session under way, owing its next proposal
            "".join(json.dumps(e) + "\n" for e in events_of(RUNNING)))
        creds = self.home / "credentials" / "claude"
        creds.mkdir(parents=True, mode=0o700)
        self.secret = creds / "secret"
        self.secret.write_text("sk-real-0123456789abcdef\n")
        os.chmod(self.secret, 0o600)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("NSIGHT_")}
        self.env["NSIGHT_HOME"] = str(self.home)
        self.up = Upstream()
        self.addCleanup(self.up.close)
        self.up.respond = anthropic_stream
        self.proxy = None

    # ── the operator's host ──────────────────────────────────────────────────────────────
    def provider(self, preset):
        (self.home / "provider").mkdir(exist_ok=True)
        (self.home / "provider" / "claude.toml").write_text(
            'preset = "%s"\ncredential = "api-key"\n' % preset)

    def config(self, *args):
        return subprocess.run([sys.executable, str(HOOKS / "nsight-session-config"), "--root",
                               str(self.clone), "--operator", *args],
                              capture_output=True, text=True, env=self.env, timeout=60)

    def prepare(self):
        return subprocess.run([sys.executable, str(LIBEXEC / "nsight-provider"), "prepare", NAME, "claude"],
                              capture_output=True, text=True, env=self.env, timeout=60)

    # ── the proxy container ─────────────────────────────────────────────────────────────
    def start_proxy(self):
        """credproxy on the prepared routes.json, as the pod mounts it: the listen port (any free
        one) and the secret file are this machine's, everything else (usage included) is prepare's."""
        doc = json.loads((self.sdir / "routes.json").read_text())
        (route,) = doc["routes"]
        route.update(listen=0, secret_file=str(self.secret))
        routes = self.sdir.parent.parent / "routes.mounted.json"
        routes.write_text(json.dumps(doc))
        ready = self.home / "credproxy.ready"
        env = dict(self.env, CREDPROXY_COUNTERS_DIR=str(self.counters), CREDPROXY_READY=str(ready))
        self.proxy = subprocess.Popen(
            [sys.executable, "-c", LAUNCHER, str(CREDPROXY),
             json.dumps({route["upstream_host"]: self.up.port}), str(routes)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_proxy)
        end = time.monotonic() + 10
        while not ready.exists():
            if self.proxy.poll() is not None or time.monotonic() > end:
                self.fail("credproxy did not start: %s" % self.proxy.stderr.read())
            time.sleep(0.02)
        self.port = int(ready.read_text())

    def stop_proxy(self):
        if self.proxy is not None and self.proxy.poll() is None:
            self.proxy.send_signal(signal.SIGTERM)  # flushes the counters
            self.proxy.wait(10)
        if self.proxy is not None:
            self.proxy.stderr.close()

    def generate(self):
        """One Messages request from the agent's client: placeholder key, gzip asked for."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/v1/messages?beta=true", b'{"model": "%s", "stream": true}' % MODEL.encode(),
                  {"x-api-key": "PLACEHOLDER-0123456789", "accept-encoding": "gzip",
                   "content-type": "application/json"})
        r = c.getresponse()
        body = r.read()
        c.close()
        self.assertEqual(r.status, 200)
        return body

    def wait_counts(self, cond):
        f = self.counters / "counts.json"
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                doc = json.loads(f.read_text())
                if cond(doc):
                    return doc
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.fail("counts.json never reached the expected state")

    # ── the agent container ─────────────────────────────────────────────────────────────
    def mount(self):
        """The agent's read-only view: host.json and prices.json at .nsight/, the counters
        directory under .nsight/meters/inference/."""
        nsight = self.clone / ".nsight"
        for src, dst in ((self.sdir / "host.json", nsight / "host.json"),
                         (self.sdir / "prices.json", nsight / "prices.json"),
                         (self.counters / "counts.json", nsight / "meters" / "inference" / "counts.json")):
            if src.exists():
                shutil.copyfile(src, dst)
            else:
                dst.unlink(missing_ok=True)

    def frontier(self):
        r = subprocess.run([str(HOOKS / "nsight-frontier")], cwd=self.clone, capture_output=True,
                           text=True, env=dict(os.environ, NSIGHT_BACKEND="claude"), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def guard(self, subagent):
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_use_id": "t",
                   "agent_type": "orch", "cwd": str(self.clone), "tool_name": "Agent",
                   "tool_input": {"subagent_type": subagent, "prompt": "go"}}
        r = subprocess.run([sys.executable, str(HOOKS / "guard-cost-dispatch")], input=json.dumps(payload),
                           capture_output=True, text=True, cwd=self._tmp.name, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    # ── the run ─────────────────────────────────────────────────────────────────────────
    def test_a_capped_session_is_metered_priced_and_stopped_at_its_cap(self):
        self.provider("anthropic")
        r = self.config("set", "limits.cost_usd.inference", "1.00")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.prepare()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIs(json.loads((self.sdir / "routes.json").read_text())["routes"][0]["usage"]
                      ["require_counters"], True)
        self.start_proxy()

        # One request: $0.60 of a $1.00 budget. Counted, priced, not over.
        self.assertIn(b"message_stop", self.generate())
        (req,) = self.up.requests
        self.assertEqual(req["headers"]["accept-encoding"], "identity")
        self.assertEqual(req["headers"]["x-api-key"], "sk-real-0123456789abcdef")
        self.wait_counts(lambda d: d["models"].get(MODEL, {}).get("output") == 10000)
        self.mount()
        reading = LM.meter_readings(self.clone)["inference"]
        self.assertAlmostEqual(reading["spent"], PER_REQUEST)
        self.assertEqual(reading["coverage"], "complete")
        self.assertNotIn("COST BUDGET REACHED", self.frontier())
        self.assertEqual(self.guard("propose"), "")

        # A second request passes the cap.
        self.generate()
        doc = self.wait_counts(lambda d: d["models"].get(MODEL, {}).get("output") == 20000)
        self.assertEqual(doc["models"], {MODEL: {"input": 20000, "output": 20000, "cache_read": 200000,
                                                 "cache_write_5m": 20000, "cache_write_1h": 0}})
        self.assertEqual((doc["incomplete"], doc["unparsed"]), (0, 0))
        self.mount()
        reading = LM.meter_readings(self.clone)["inference"]
        self.assertEqual((reading["meter"], reading["essential"], reading["unit"]), ("inference", True, "usd"))
        self.assertAlmostEqual(reading["spent"], 2 * PER_REQUEST)
        first = self.frontier().splitlines()[0]
        self.assertTrue(first.startswith("COST BUDGET REACHED: inference has spent $1.20 of its $1.00 budget"),
                        first)
        self.assertNotIn("(estimate)", first)
        deny = json.loads(self.guard("propose"))["hookSpecificOutput"]
        self.assertEqual(deny["permissionDecision"], "deny")
        self.assertIn("inference has spent $1.20 of its $1.00 budget", deny["permissionDecisionReason"])
        self.assertEqual(self.guard("nsight-notify"), "")

        # The operator raises the budget: the banner goes and dispatch resumes.
        r = self.config("set", "limits.cost_usd.inference", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.mount()
        self.assertNotIn("COST BUDGET REACHED", self.frontier())
        self.assertEqual(self.guard("propose"), "")

        # A response the proxy cannot measure: partial coverage and the estimate marker.
        self.up.respond = brotli_reply
        self.generate()
        self.wait_counts(lambda d: d["unparsed"] == 1)
        r = self.config("set", "limits.cost_usd.inference", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.mount()
        self.assertEqual(LM.meter_readings(self.clone)["inference"]["coverage"], "partial")
        lines = self.frontier().splitlines()
        self.assertTrue(lines[0].startswith(
            "COST BUDGET REACHED: inference has spent $1.20 of its $1.00 budget (estimate)"), lines[0])

    def test_a_cap_on_a_preset_with_no_prices_and_no_reported_cost_refuses_the_launch_with_the_fix(self):
        presets = self.home / "presets" / "claude"
        presets.mkdir(parents=True)
        (presets / "plain.toml").write_text(
            'name = "plain"\nupstream = "https://gateway.example.com"\ncredentials = ["api-key"]\n')
        self.provider("plain")
        self.assertEqual(self.config("set", "limits.cost_usd.inference", "1.00").returncode, 0)
        r = self.prepare()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("inference budget $1 is set but preset claude/plain has no [prices] and its "
                      "provider does not report cost", r.stderr)
        self.assertIn("nsight session config %s unset limits.cost_usd.inference" % NAME, r.stderr)
        self.assertFalse((self.sdir / "routes.json").exists())
        # Without the cap the same preset launches, unmetered: no prices, no reading.
        self.assertEqual(self.config("unset", "limits.cost_usd.inference").returncode, 0)
        r = self.prepare()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.sdir / "prices.json").exists())
        self.mount()
        self.assertNotIn("inference", LM.meter_readings(self.clone))

    # ── a preset whose provider reports each response's cost ────────────────────────────
    def reported_session(self):
        self.provider("openrouter")
        self.assertEqual(self.config("set", "limits.cost_usd.inference", "0.03").returncode, 0)
        r = self.prepare()
        self.assertEqual(r.returncode, 0, r.stderr)
        route = json.loads((self.sdir / "routes.json").read_text())["routes"][0]
        self.assertIs(route["usage"]["report_cost"], True)
        self.assertEqual(json.loads((self.sdir / "prices.json").read_text())["cost"], "reported")
        self.start_proxy()

    def test_a_reported_cost_route_is_metered_by_the_providers_own_figures(self):
        self.reported_session()
        self.up.respond = reported_stream("vendor-a/model-a", 0.0015734759999999999, 4, 4)
        self.generate()
        self.up.respond = reported_stream("vendor-b/model-b", 0.032031, 10557, 24)
        self.generate()
        doc = self.wait_counts(lambda d: sum(m.get("responses", 0) for m in d["models"].values()) == 2)
        self.assertEqual(doc["models"]["vendor-b/model-b"]["cost_nusd"], 32031000)
        self.assertEqual(sum(m["cost_n"] for m in doc["models"].values()), 2)
        sys.path.insert(0, str(LIBEXEC))
        import nsight_pricing
        priced = nsight_pricing.price_counts(
            doc, json.loads((self.sdir / "prices.json").read_text()))
        self.assertAlmostEqual(priced["spent"], 0.0015734759999999999 + 0.032031)
        self.assertEqual(priced["coverage"], "complete")
        self.mount()
        reading = LM.meter_readings(self.clone)["inference"]
        self.assertAlmostEqual(reading["spent"], 0.0336044759999999)
        self.assertEqual(reading["coverage"], "complete")
        first = self.frontier().splitlines()[0]
        self.assertTrue(first.startswith("COST BUDGET REACHED: inference has spent $0.03 of its $0.03 budget"),
                        first)
        self.assertNotIn("(estimate)", first)
        self.assertEqual(json.loads(self.guard("propose"))["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_response_without_a_cost_makes_the_reading_partial(self):
        self.reported_session()
        self.up.respond = reported_stream("vendor-a/model-a", 0.0015734759999999999, 4, 4)
        self.generate()
        self.up.respond = reported_stream("vendor-a/model-a", None, 4, 4)
        self.generate()
        doc = self.wait_counts(lambda d: d["models"].get("vendor-a/model-a", {}).get("responses") == 2)
        self.assertEqual(doc["models"]["vendor-a/model-a"]["cost_n"], 1)
        self.mount()
        reading = LM.meter_readings(self.clone)["inference"]
        self.assertAlmostEqual(reading["spent"], 0.0015734759999999999)
        self.assertEqual(reading["coverage"], "partial")


if __name__ == "__main__":
    unittest.main()
