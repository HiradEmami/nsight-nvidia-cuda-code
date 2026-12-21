#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal meter end to end, from admission to the hold: a real Modal broker (on
the fake Modal) admits jobs against the cap in the session's host record and publishes its
reading to the meters directory; the agent's side reads that file through the real hooks: once
the spend reaches the cap, at the moment the broker starts declining jobs, nsight-frontier opens with
the COST BUDGET REACHED banner (naming nsight-notify, the host record sets notify) above
the real obligations, and guard-cost-dispatch refuses a dispatch other than nsight-notify.

The host record and the meters directory sit where the agent sees them, <clone>/.nsight.
"""
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
HOOKS = REPO / "agent" / "hooks"
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec"), str(HOOKS)]
import _nsight_limits as LM  # noqa: E402
from test_modal_run import JobBase  # noqa: E402

# A session past its seed: the fold owes its baseline proposal.
EVENTS = [{"id": "00000000", "ts": "2026-01-01T00:00:00Z", "role": "seed",
           "outcome": {"config": {}}, "summary": []}]
# How long each job's Sandboxes bill: on an L4 a few dollars, more than the fake's few seconds.
BILLED_S = 3000.0
CAP = 5.0


class CostPauseEndToEnd(JobBase):
    def setUp(self):
        super().setUp()  # pinned to an L4
        self.agent = self.root / "session-clone"
        (self.agent / ".nsight" / "meters").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.agent)], check=True)
        (self.agent / ".nsight" / "events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in EVENTS))
        self.broker = self.make_broker()  # the one that writes where the agent reads
        self.gate = threading.Event()
        self.gate.set()
        from nsight_modal import sdk
        real = sdk.ModalSdk.run
        gate = self.gate

        def run(self_, *a, **kw):
            ran = real(self_, *a, **kw)
            gate.wait(30)  # the job stays in flight until the test lets it go
            ran.billed_s = BILLED_S
            return ran
        patcher = mock.patch.object(sdk.ModalSdk, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.gate.set)

    def make_broker(self, host_json=None):
        agent = getattr(self, "agent", None)
        if agent is None:
            return super().make_broker(host_json)
        broker = super().make_broker(agent / ".nsight" / "host.json")
        broker.substrate.pin_wait_s = 5
        return broker

    def set_cap(self, usd):
        (self.agent / ".nsight" / "host.json").write_text(json.dumps(
            {"name": "s1", "mounts": [], "notify": True,
             "limits": {"cost_usd": {"modal": usd}}}))

    def frontier(self):
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-frontier")], cwd=self.agent,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def guard(self, tool, tool_input):
        payload = {"hook_event_name": "PreToolUse", "cwd": str(self.agent), "tool_name": tool,
                   "tool_input": tool_input}
        r = subprocess.run([sys.executable, str(HOOKS / "guard-cost-dispatch")],
                           input=json.dumps(payload), text=True, capture_output=True,
                           cwd=self.root, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        if not r.stdout:
            return None
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"]

    def assert_dispatch(self, allowed):
        want = None if allowed else "deny"
        self.assertEqual(self.guard("Agent", {"subagent_type": "propose", "prompt": "go"}), want)
        self.assertEqual(self.guard("SendMessage", {"to": "a1", "message": "go"}), want)
        self.assertIsNone(self.guard("Agent", {"subagent_type": "nsight-notify", "prompt": "x"}))

    def over(self):
        return LM.over_cap(LM.host_limits(self.agent), LM.meter_readings(self.agent))

    def submit(self, **kw):
        return self.broker.handle(self.job(**kw))

    def finish(self, answer):
        done = self.broker.handle({"op": "wait", "id": answer["id"], "timeout_s": 60})
        self.assertEqual(done["state"], "finished", done)

    def assert_running(self):
        out = self.frontier()
        self.assertNotIn("COST BUDGET", out)
        self.assertTrue(out.startswith("OPEN OBLIGATIONS"), out)
        self.assertIn("[propose_required]", out)
        self.assert_dispatch(allowed=True)

    def spent(self):
        return LM.meter_readings(self.agent)["modal"]["spent"]

    def test_the_job_that_reaches_the_cap_holds_the_loop_and_the_broker_alike(self):
        """Mutation-checked: with over_cap stubbed to return [], this test fails (no banner and
        no refusal after the crossing)."""
        from nsightbrokers.wire import OverBudget
        self.set_cap(CAP)
        start = self.spent()
        self.assertLess(start, CAP)
        self.assert_running()

        # Under the cap: a job is admitted and charged when it ends; still under, still running.
        first = self.submit()
        self.assertTrue(first["ok"], first)
        self.finish(first)
        after_one = self.spent()
        self.assertGreater(after_one, start)
        self.assertLess(after_one, CAP)
        self.assert_running()
        self.assertEqual(self.over(), [])

        # Still under the cap: the next job is admitted. While it runs its cost is not counted,
        # so there is no banner.
        self.gate.clear()
        second = self.submit()
        self.assertTrue(second["ok"], second)
        self.assertEqual(self.spent(), after_one)
        self.assert_running()
        self.gate.set()
        self.finish(second)

        # It settled past the cap: the banner tops the frontier, a dispatch is refused and the
        # broker declines, at the same moment.
        spent = self.spent()
        self.assertGreaterEqual(spent, CAP)
        self.assertEqual(self.over(), [{"meter": "modal", "spent": spent, "cap": CAP,
                                      "coverage": "complete"}])
        first, rest = self.frontier().split("\n", 1)
        self.assertTrue(first.startswith(
            "COST BUDGET REACHED: modal has spent $%.2f of its $%.2f budget." % (spent, CAP)), first)
        self.assertTrue(rest.startswith("OPEN OBLIGATIONS"), rest)
        self.assertIn("[propose_required]", rest)
        self.assert_dispatch(allowed=False)
        with self.assertRaises(OverBudget):
            self.submit()

        # The banner names nsight-notify, the one dispatch the guard allows.
        self.assertIn("Notify the operator with nsight-notify", first)
        self.assertIsNone(self.guard("Agent", {"subagent_type": "nsight-notify", "prompt": "x"}))
        self.assertEqual(self.guard("Agent", {"subagent_type": "apply", "prompt": "x"}), "deny")
        self.assertEqual(self.guard("SendMessage", {"to": "nsight-notify", "message": "x"}), "deny")

        # Raising the cap in the host record removes the banner at once, with no new reading;
        # the guard and the broker admit again.
        before = (self.agent / ".nsight" / "meters" / "modal.json").read_text()
        self.set_cap(spent + 20.0)
        self.assertEqual((self.agent / ".nsight" / "meters" / "modal.json").read_text(), before)
        self.assert_running()
        self.assertEqual(self.over(), [])
        again = self.submit()
        self.assertTrue(again["ok"], again)
        self.finish(again)


if __name__ == "__main__":
    unittest.main()
