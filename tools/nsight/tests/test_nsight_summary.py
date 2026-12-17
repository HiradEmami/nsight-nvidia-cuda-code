#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight-summary: human-turn counting, and the Spend block and measured token
table read from the meters (the host's layout and the container's).

A "human turn" is an operator-typed entry in the orchestrator's top-level
conversation. The trap: most user-role entries are NOT the operator — subagent
completion notifications, hook-injected context, reminders, tool_result carriers,
and (in subagent transcripts) the orchestrator's briefs all use role "user". The
harness marks a real operator turn POSITIVELY via origin.kind == "human"; the
counter keys on that rather than blocklisting injected forms, so an unseen
injected shape defaults to "not counted". A fully autonomous run counts 0.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
from unittest import mock
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SUMMARY = REPO_ROOT / "libexec" / "nsight-summary"
sys.path.insert(0, str(SUMMARY.parent))
from tests.helpers import load_script  # noqa: E402

M = load_script(SUMMARY, "nsight_summary")


class TestIsHumanTurn(unittest.TestCase):
    """The positive origin marker; promptSource is not read."""

    def test_origin_human_is_a_turn(self):
        self.assertTrue(M._is_human_turn({"origin": {"kind": "human"}, "promptSource": "typed"}))

    def test_origin_task_notification_is_not(self):
        self.assertFalse(M._is_human_turn(
            {"origin": {"kind": "task-notification"}, "promptSource": "system"}))

    def test_origin_present_overrides_promptsource(self):
        # origin wins when present, even if promptSource were somehow 'typed'.
        self.assertFalse(M._is_human_turn(
            {"origin": {"kind": "task-notification"}, "promptSource": "typed"}))

    def test_no_origin_is_not_a_turn(self):
        self.assertFalse(M._is_human_turn({"promptSource": "typed"}))
        self.assertFalse(M._is_human_turn({}))
        self.assertFalse(M._is_human_turn({"origin": "human"}))


class TestHumanTurnCount(unittest.TestCase):
    """_parse counts human turns only in the top-level conversation, keyed on the
    origin marker, excluding subagent transcripts entirely."""

    def _project(self, top_entries, subagent_entries=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "conv.jsonl").write_text(
            "\n".join(json.dumps(e) for e in top_entries) + "\n")
        if subagent_entries is not None:
            sub = root / "conv" / "subagents"
            sub.mkdir(parents=True)
            (sub / "agent-x.jsonl").write_text(
                "\n".join(json.dumps(e) for e in subagent_entries) + "\n")
        return root

    @staticmethod
    def _human(text):
        return {"type": "user", "origin": {"kind": "human"}, "promptSource": "typed",
                "message": {"content": [{"type": "text", "text": text}]}}

    @staticmethod
    def _notification(text="<task-notification>\ndone"):
        return {"type": "user", "origin": {"kind": "task-notification"},
                "promptSource": "system",
                "message": {"content": [{"type": "text", "text": text}]}}

    @staticmethod
    def _tool_result():
        return {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "output"}]}}

    @staticmethod
    def _compact_summary():
        return {"type": "user", "isCompactSummary": True,
                "message": {"content": [{"type": "text",
                 "text": "This session is being continued from a previous conversation..."}]}}

    def _count(self, root):
        return M._parse_claude(root).human_turns

    def test_real_turns_counted(self):
        root = self._project([self._human("start it"), self._human("continue")])
        self.assertEqual(self._count(root), 2)

    def test_notifications_results_and_compaction_excluded(self):
        root = self._project([
            self._human("go"),
            self._notification(),        # subagent finished
            self._tool_result(),         # tool_result carrier
            self._compact_summary(),     # plain-prose continuation, no origin.kind==human
        ])
        self.assertEqual(self._count(root), 1)

    def test_fully_autonomous_run_counts_zero(self):
        root = self._project([self._notification(), self._notification(), self._tool_result()])
        self.assertEqual(self._count(root), 0)

    def test_subagent_transcript_never_counts(self):
        # A subagent's user-role entries are the orchestrator's briefs. Even if a brief
        # somehow carried a human-looking origin, a subagent transcript must not contribute.
        root = self._project(
            top_entries=[self._human("kick off")],
            subagent_entries=[
                {"type": "user", "origin": {"kind": "human"}, "promptSource": "typed",
                 "message": {"content": [{"type": "text", "text": "BRIEF: propose next"}]}},
            ],
        )
        self.assertEqual(self._count(root), 1)


class TestExternalSpend(unittest.TestCase):
    """Spend outside the agent's own tokens is what integrations report (their session views'
    `external_spend`), read from the clone's .nsight without following a link."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.session = Path(self._tmp.name) / "clone"
        (self.session / ".nsight").mkdir(parents=True)
        self.roots = Path(self._tmp.name) / "integrations"
        d = self.roots / "demo"
        (d / "agent").mkdir(parents=True)
        (d / "integration.toml").write_text('name = "demo"\ndescription = "spend"\n'
                                            '[agent]\nsession_view = "agent/session_view.py"\n')
        (d / "agent" / "session_view.py").write_text(
            "def external_spend(view):\n"
            "    n = view.list_dir('demo')\n"
            "    return {'label': 'Demo', 'usd': 2.5 * len(n), 'detail': '%d runs' % len(n)} if n else None\n")
        self._env = mock.patch.dict(os.environ, {"NSIGHT_INTEGRATIONS": str(self.roots)})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_nothing_recorded_is_empty(self):
        self.assertEqual(M._read_external_spend(self.session), [])

    def test_what_an_integration_reports_is_returned(self):
        (self.session / ".nsight" / "demo" / "a").mkdir(parents=True)
        (self.session / ".nsight" / "demo" / "b").mkdir()
        self.assertEqual(M._read_external_spend(self.session),
                         [{"label": "Demo", "usd": 5.0, "detail": "2 runs",
                           "integration": "demo", "estimate": False}])


NAME = "calm-wide-river"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
TURN = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
        "message": {"model": "claude-opus-5-5", "role": "assistant", "content": []}}
ANTHROPIC = {"version": 1, "format": "anthropic", "as_of": "2026-12-02", "source": "test",
             "models": {"claude-opus-5*": {"input": 4.0, "output": 20.0, "cache_read": 0.2,
                                           "cache_write_5m": 5.0, "cache_write_1h": 8.0},
                        "claude-haiku-4*": {"input": 1.0, "output": 5.0, "cache_read": 0.1,
                                            "cache_write_5m": 1.25, "cache_write_1h": 2.0}}}
OPENAI = {"version": 1, "format": "openai", "as_of": "2026-12-02", "source": "test",
          "models": {"gpt-6*": {"input": 2.0, "cache_read": 0.2, "cache_write": 0.0,
                                "output": 16.0}}}
CLAUDE_COUNTS = {"claude-opus-5-5": {"input": 100_000, "output": 200_000,
                                     "cache_read": 10_000_000, "cache_write_5m": 400_000,
                                     "cache_write_1h": 100_000},   # $9.20
                 "claude-haiku-4-5": {"input": 1_000_000, "output": 100_000}}  # $1.50


def counts(models, incomplete=0):
    return {"version": 1, "models": models, "incomplete": incomplete, "unparsed": 0,
            "updated": 1234.5}


def meter(name, spent, coverage="complete", **kw):
    return dict({"meter": name, "essential": True, "unit": "usd", "spent": spent, "cap": None,
                 "coverage": coverage, "as_of": 1.0}, **kw)


def token_table(inp, cw, cr, out):
    return "\n".join([
        "  Token usage  (measured)",
        f"    {'Input (non-cached)':<24} {inp:>12,}",
        f"    {'Cache write':<24} {cw:>12,}",
        f"    {'Cache read':<24} {cr:>12,}",
        f"    {'Output':<24} {out:>12,}",
        f"    {'':24} {'─' * 13}",
        f"    {'Effective input':<24} {inp + cw + cr:>12,}"])


class SpendBase(unittest.TestCase):
    """A session laid out as on the host: the meters, prices and host record under
    $NSIGHT_HOME/sessions/<name>/, the clone under $NSIGHT_SESSIONS/<name>/."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "nsight"
        self.host = self.home / "sessions" / NAME
        (self.host / "meters" / "inference").mkdir(parents=True)
        self.clone = self.base / "sessions" / NAME
        (self.clone / ".nsight").mkdir(parents=True)
        self.project = self.home / "projects" / SLUG
        self.project.mkdir(parents=True)
        (self.project / "conv.jsonl").write_text(json.dumps(TURN) + "\n")
        # An integration whose session view reports what each run under .nsight/demo/ cost.
        self.roots = self.base / "integrations"
        d = self.roots / "demo"
        (d / "agent").mkdir(parents=True)
        (d / "integration.toml").write_text('name = "demo"\ndescription = "spend"\n'
                                            '[agent]\nsession_view = "agent/session_view.py"\n')
        (d / "agent" / "session_view.py").write_text(
            "import json\n"
            "def external_spend(view):\n"
            "    runs = view.list_dir('demo')\n"
            "    usd = sum(json.loads(view.read('demo/' + r))['usd'] for r in runs)\n"
            "    return {'label': 'Demo', 'usd': usd, 'estimate': len(runs) > 1,\n"
            "            'detail': '%d runs' % len(runs)} if runs else None\n")

    def write(self, rel, doc, root=None):
        path = (root or self.host) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return path

    def caps(self, **caps):
        self.write("host.json", {"name": NAME, "limits": {"cost_usd": caps}})

    def run_(self, name, usd):
        self.write(".nsight/demo/" + name, {"usd": usd}, root=self.clone)

    def summary(self):
        env = {k: v for k, v in os.environ.items() if k != "IS_SANDBOX"}
        r = subprocess.run([str(SUMMARY), NAME], capture_output=True, text=True, timeout=60,
                           env=dict(env, NSIGHT_HOME=str(self.home),
                                    NSIGHT_INTEGRATIONS=str(self.roots),
                                    NSIGHT_SESSIONS=str(self.base / "sessions")))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout

    @staticmethod
    def block(out, head):
        """The lines of the block that starts with `head`, up to the next blank line."""
        lines = out.split("\n")
        i = lines.index(head)
        return "\n".join(lines[i:lines.index("", i)])


class TestSpend(SpendBase):
    def test_every_source_in_one_block(self):
        self.write("prices.json", ANTHROPIC)
        self.write("meters/inference/counts.json", counts(CLAUDE_COUNTS))
        self.write("meters/modal.json", meter("modal", 3.2))
        self.caps(inference=20, modal=10)
        self.run_("a", 0.6)
        self.run_("b", 0.5)
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "\n".join([
            "  Spend",
            "    inference            ~$10.70 of $20.00 budget",
            "      claude-opus-5-5              ~$9.20",
            "      claude-haiku-4-5             ~$1.50",
            "    modal                ~$3.20 of $10.00 budget",
            "    Demo                 ~$1.10  (2 runs)",
            "    ─────────────",
            "    Session total        ~$15.00 (estimate)"]))
        self.assertEqual(self.block(out, "  Token usage  (measured)"),
                         token_table(1_100_000, 500_000, 10_000_000, 300_000))
        self.assertNotIn("Estimated cost", out)
        self.assertIn("Human turns", out)

    def test_codex_one_model_and_no_cap(self):
        self.write("prices.json", OPENAI)
        self.write("meters/inference/counts.json", counts(
            {"gpt-6.2-sol": {"input": 1_000_000, "cache_read": 2_000_000, "output": 100_000}}))
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "\n".join([
            "  Spend",
            "    inference            ~$4.00 (gpt-6.2-sol)"]))
        self.assertEqual(self.block(out, "  Token usage  (measured)"),
                         token_table(1_000_000, 0, 2_000_000, 100_000))

    def test_estimates_are_marked(self):
        prices = dict(ANTHROPIC, models=dict(ANTHROPIC["models"], **{"*": {"input": 1.0}}))
        self.write("prices.json", prices)
        # an unmeasured response makes the meter partial; the fallback row prices one model
        self.write("meters/inference/counts.json", counts(
            {"claude-opus-5-5": {"output": 100_000}, "other-model": {"input": 1_000_000}},
            incomplete=1))
        self.write("meters/modal.json", meter("modal", 1, coverage="partial"))
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "\n".join([
            "  Spend",
            "    inference            ~$3.00 (estimate)",
            "      claude-opus-5-5              ~$2.00",
            "      other-model                  ~$1.00 (estimate)",
            "    modal                ~$1.00 (estimate)",
            "    ─────────────",
            "    Session total        ~$4.00 (estimate)"]))

    def test_no_counts_shows_the_other_meters_and_no_token_table(self):
        self.write("meters/modal.json", meter("modal", 3.2))
        self.caps(modal=10)
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"),
                         "  Spend\n    modal                ~$3.20 of $10.00 budget")
        self.assertNotIn("Token usage", out)
        self.assertNotIn("review traffic", out)

    def test_nothing_metered(self):
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "  Spend\n    no metered spend recorded")
        self.assertNotIn("Token usage", out)

    def test_measured_data_without_transcripts_still_prints(self):
        (self.project / "conv.jsonl").unlink()
        self.write("prices.json", OPENAI)
        self.write("meters/inference/counts.json", counts({"gpt-6.2-sol": {"input": 1_000_000}}))
        out = self.summary()
        self.assertNotIn("no data found", out)
        self.assertIn("    inference            ~$2.00", out)

    def test_an_integration_with_its_own_meter_is_not_counted_twice(self):
        self.write("meters/demo.json", meter("demo", 4.0))
        self.run_("a", 0.6)
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "  Spend\n    demo                 ~$4.00")
        self.assertNotIn("Demo", out)

    def test_invalid_readings_and_caps_are_left_out(self):
        self.write("meters/inference.json", meter("inference", 99))  # the core's is counts.json
        self.write("meters/other.json", meter("modal", 1))           # not its own name
        self.write("meters/eur.json", meter("eur", 1, unit="eur"))
        self.write("meters/neg.json", meter("neg", -1))
        self.write("meters/inf.json", '{"meter": "inf", "unit": "usd", "spent": Infinity}')
        # read as the hooks read a reading: each of these is skipped
        self.write("meters/odd.json", meter("odd", 2, coverage="odd"))
        self.write("meters/noess.json", meter("noess", 2, essential=1))
        self.write("meters/nocap.json", {k: v for k, v in meter("nocap", 2).items() if k != "cap"})
        self.write("meters/badcap.json", meter("badcap", 2, cap=-1))
        self.write("meters/noasof.json", meter("noasof", 2, as_of="now"))
        self.write("meters/modal.json", meter("modal", 1))
        self.write("host.json", {"limits": {"cost_usd": {"modal": True}}})
        out = self.summary()
        self.assertEqual(self.block(out, "  Spend"), "  Spend\n    modal                ~$1.00")

    def test_meter_names_are_checked_before_the_file_limit(self):
        for i in range(20):
            self.write("meters/0bad%02d.json" % i, meter("0bad%02d" % i, 1))
        for i in range(17):
            self.write("meters/m-%02d.json" % i, meter("m-%02d" % i, 1))
        lines = self.block(self.summary(), "  Spend").split("\n")
        self.assertEqual([l.split()[0] for l in lines if l.startswith("    m-")],
                         ["m-%02d" % i for i in range(16)])

    def test_huge_amounts_are_clamped(self):
        self.write("meters/modal.json", meter("modal", 10 ** 300))
        prices = dict(OPENAI, models={"gpt-6*": {"input": 1e300}, "o9*": {"input": 1e300}})
        self.write("prices.json", prices)
        self.write("meters/inference/counts.json", counts(
            {"gpt-6.2-sol": {"input": 1_000_000}, "o9": {"input": 1_000_000}}))
        out = self.block(self.summary(), "  Spend")
        self.assertIn("    inference            ~$10000000.00", out)
        self.assertIn("      gpt-6.2-sol", out)
        self.assertIn("    modal                ~$10000000.00", out)
        self.assertNotIn("0" * 12, out)

    def test_counts_without_prices_show_tokens_and_no_dollars(self):
        (self.project / "conv.jsonl").unlink()  # a Codex session: no Claude transcripts
        self.write("meters/inference/counts.json", counts(
            {"openai/gpt-6.2-sol": {"input": 1_000_000, "output": 100_000}}))
        self.write("meters/modal.json", meter("modal", 3.2))
        self.caps(inference=20)
        out = self.summary()
        self.assertNotIn("no data found", out)
        self.assertNotIn("Human turns", out)
        self.assertEqual(self.block(out, "  Spend"), "\n".join([
            "  Spend",
            "    inference            unpriced (the preset has no [prices] and its provider does not report cost)",
            "    modal                ~$3.20",
            "    ─────────────",
            "    Session total        ~$3.20 (estimate)"]))
        self.assertEqual(self.block(out, "  Token usage  (measured)"),
                         token_table(1_000_000, 0, 0, 100_000))

    def test_a_reported_cost_preset_shows_the_providers_figures(self):
        (self.project / "conv.jsonl").unlink()
        self.write("prices.json", {"version": 1, "format": "openai", "cost": "reported"})
        self.write("meters/inference/counts.json", counts({
            "vendor-a/model-a": {"responses": 3, "cost_n": 3, "cost_nusd": 1_500_000_000},
            "vendor-b/model-b": {"responses": 1, "cost_n": 1, "cost_nusd": 500_000_000}}))
        self.caps(inference=20)
        out = self.block(self.summary(), "  Spend")
        self.assertEqual(out, "\n".join([
            "  Spend",
            "    inference            ~$2.00 of $20.00 budget",
            "      vendor-a/model-a             ~$1.50",
            "      vendor-b/model-b             ~$0.50"]))
        self.assertNotIn("unpriced", out)
        # One response without a cost: the figure is a lower bound, marked an estimate.
        self.write("meters/inference/counts.json", counts({
            "vendor-a/model-a": {"responses": 4, "cost_n": 3, "cost_nusd": 1_500_000_000}}))
        self.assertEqual(self.block(self.summary(), "  Spend").split("\n")[1],
                         "    inference            ~$1.50 of $20.00 budget (vendor-a/model-a) (estimate)")

    def test_only_integration_spend_still_prints(self):
        (self.project / "conv.jsonl").unlink()
        self.run_("a", 0.6)
        out = self.summary()
        self.assertNotIn("no data found", out)
        self.assertEqual(self.block(out, "  Spend"), "  Spend\n    Demo                 ~$0.60  (1 runs)")

    def test_one_model_is_named_and_long_names_keep_the_column(self):
        self.write("prices.json", dict(ANTHROPIC, models={"*": {"input": 1.0}}))
        self.write("meters/inference/counts.json", counts({"claude-opus-5-5": {"input": 2_000_000}}))
        self.caps(inference=20)
        self.assertEqual(self.block(self.summary(), "  Spend"), "\n".join([
            "  Spend",
            "    inference            ~$2.00 of $20.00 budget (claude-opus-5-5) (estimate)"]))
        long = "vendor/" + "x" * 40
        self.write("meters/inference/counts.json", counts(
            {long: {"input": 1_000_000}, "short": {"input": 2_000_000}}))
        self.assertEqual(self.block(self.summary(), "  Spend").split("\n")[2:4], [
            "      short                        ~$2.00 (estimate)",
            "      " + long[:27] + "…" + " ~$1.00 (estimate)"])

    def test_inference_needs_version_one_and_a_known_format(self):
        self.write("meters/inference/counts.json", counts({"gpt-6.2-sol": {"input": 1_000_000}}))
        for prices in (dict(OPENAI, version=2), dict(OPENAI, format="gemini"),
                       dict(OPENAI, version=True)):
            with self.subTest(prices=prices):
                self.write("prices.json", prices)
                self.assertIn("    inference            unpriced", self.summary())
        self.write("prices.json", OPENAI)
        self.write("meters/inference/counts.json",
                   dict(counts({"gpt-6.2-sol": {"input": 1}}), version=2))
        self.assertNotIn("inference", self.summary())


class TestSpendInTheContainer(SpendBase):
    """Inside the agent's container the same files are mounted at <clone>/.nsight/."""

    def test_container_layout(self):
        nsight = self.clone / ".nsight"
        self.write("prices.json", OPENAI, root=nsight)
        self.write("meters/inference/counts.json",
                   counts({"gpt-6.2-sol": {"input": 1_000_000}}), root=nsight)
        self.write("meters/modal.json", meter("modal", 3.2), root=nsight)
        self.write("host.json", {"name": NAME, "limits": {"cost_usd": {"modal": 10}}}, root=nsight)
        # the host's copies are not where the container looks
        self.write("meters/modal.json", meter("modal", 99))
        with mock.patch.dict(os.environ, {"IS_SANDBOX": "1"}):
            m = load_script(SUMMARY, "nsight_summary")
        m.SESSIONS = self.base / "sessions"
        m.PROJECT_BASE = self.home / "projects"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["nsight-summary", NAME]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            m.main()
        self.assertEqual(self.block(out.getvalue(), "  Spend"), "\n".join([
            "  Spend",
            "    inference            ~$2.00 (gpt-6.2-sol)",
            "    modal                ~$3.20 of $10.00 budget",
            "    ─────────────",
            "    Session total        ~$5.20"]))


def _rollout(*entries):
    return "\n".join(json.dumps(e) for e in entries) + "\n"


def _at(ts, kind, **payload):
    return {"timestamp": ts, "type": kind, "payload": payload}


def _said(ts, text):
    return _at(ts, "event_msg", type="item_completed", thread_id="t",
               item={"type": "UserMessage", "id": "u", "content": [{"type": "text", "text": text}]})


def _called(ts, name, **extra):
    return _at(ts, "response_item", type="function_call", name=name, call_id="c", **extra)


class TestCodexTranscripts(SpendBase):
    """A Codex session has no Claude transcripts: its turns, tool calls, spawned agents, times and
    reasoning effort come from the rollouts in the clone's .nsight/codex/sessions."""

    def setUp(self):
        super().setUp()
        (self.project / "conv.jsonl").unlink()
        self.write("host.json", {"name": NAME, "backend": "codex"})
        self.write("meters/inference/counts.json", counts({"gpt-6.2-sol": {"input": 1000}}))

    def rollout(self, day, name, *entries):
        return self.write(".nsight/codex/sessions/2026/12/%s/rollout-%s.jsonl" % (day, name),
                          _rollout(*entries), root=self.clone)

    def orchestrator(self, effort="medium"):
        return self.rollout("15", "a",
            _at("2026-12-15T09:00:00.000Z", "session_meta", id="a", source="cli"),
            _said("2026-12-15T09:00:01.000Z", "Begin."),
            _at("2026-12-15T09:00:02.000Z", "turn_context", model="gpt-6.2-sol",
                collaboration_mode={"mode": "default", "settings": {"reasoning_effort": effort}}),
            _called("2026-12-15T09:00:03.000Z", "exec"),
            _called("2026-12-15T09:00:04.000Z", "exec"),
            _called("2026-12-15T09:00:05.000Z", "wait", arguments="{}"),
            _called("2026-12-15T09:00:06.000Z", "collaborationspawn_agent",
                    arguments=json.dumps({"agent_type": "propose", "message": "go"})),
            _said("2026-12-15T09:30:00.000Z", "faster, please"),
            _at("2026-12-15T09:45:30.000Z", "event_msg", type="task_complete"))

    def test_turns_calls_times_and_effort(self):
        self.orchestrator()
        out = self.summary()
        self.assertIn("  Reasoning effort       medium\n", out)
        self.assertIn("  Started                2026-12-15 09:00 UTC\n", out)
        self.assertIn("  Last seen              2026-12-15 09:45 UTC  (45m 30s)\n", out)
        self.assertIn("  Human turns            1\n", out)  # "Begin." is the launcher's
        self.assertEqual(self.block(out, "  Subagents"),
                         "  Subagents\n    propose              1  invocation")
        self.assertEqual(self.block(out, "  Tool calls  (top 2 by count)"),
                         "  Tool calls  (top 2 by count)\n"
                         "    %-28s %5d\n" % ("exec", 2) +
                         "    %-28s %5d" % ("wait", 1))

    def test_a_subagent_rollout_adds_calls_but_no_human_turns(self):
        self.orchestrator()
        self.rollout("15", "b",
            _at("2026-12-15T09:10:00.000Z", "session_meta", id="b",
                source={"subagent": {"thread_spawn": {"parent_thread_id": "a"}}}),
            _said("2026-12-15T09:10:01.000Z", "BRIEF: propose the next change"),
            _called("2026-12-15T09:10:02.000Z", "exec"),
            _at("2026-12-15T09:10:03.000Z", "turn_context", effort="high"))
        out = self.summary()
        self.assertIn("  Human turns            1\n", out)
        self.assertIn("    %-28s %5d\n" % ("exec", 3), out)
        self.assertIn("  Reasoning effort       high, medium\n", out)

    def test_efforts_are_listed_most_used_first(self):
        self.orchestrator("low")
        self.rollout("16", "c",
            _at("2026-12-16T09:00:00.000Z", "session_meta", id="c", source="cli"),
            _at("2026-12-16T09:00:01.000Z", "turn_context", effort="medium"),
            _at("2026-12-16T09:00:02.000Z", "turn_context", effort="medium"))
        self.assertIn("  Reasoning effort       medium, low\n", self.summary())

    def test_a_claude_session_does_not_read_rollouts(self):
        self.orchestrator()
        self.write("host.json", {"name": NAME})  # no backend: claude
        out = self.summary()
        self.assertNotIn("Human turns", out)
        self.assertNotIn("Reasoning effort", out)

    def test_no_effort_when_the_rollout_records_none(self):
        self.orchestrator(effort=None)
        self.assertNotIn("Reasoning effort", self.summary())

    def test_an_effort_that_is_not_a_plain_word_is_left_out(self):
        self.orchestrator("medium\x1b[31m")
        self.assertNotIn("Reasoning effort", self.summary())

    def test_entries_not_shaped_as_expected_are_skipped(self):
        path = self.orchestrator()
        with open(path, "a") as f:
            f.write("not json\n[1]\n" + json.dumps({"type": "event_msg", "payload": 3}) + "\n"
                    + json.dumps(_called("2026-12-15T09:50:00.000Z", "collaborationspawn_agent",
                                         arguments="{")) + "\n")
        out = self.summary()
        self.assertIn("  Human turns            1\n", out)
        self.assertEqual(self.block(out, "  Subagents"),
                         "  Subagents\n    propose              1  invocation")

    def test_a_linked_rollout_is_not_followed(self):
        self.orchestrator()
        secret = self.base / "secret.jsonl"
        secret.write_text(_rollout(_said("2026-12-15T10:00:00.000Z", "typed elsewhere")))
        day = self.clone / ".nsight/codex/sessions/2026/12/15"
        (day / "rollout-link.jsonl").symlink_to(secret)
        self.assertIn("  Human turns            1\n", self.summary())


if __name__ == "__main__":
    unittest.main(verbosity=2)
