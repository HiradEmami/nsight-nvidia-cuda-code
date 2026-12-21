#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for limits.max_cycles: a hold on the loop, like a cost budget. The fold counts the cycles
started; when the next proposal is owed with the limit's cycles started, cycle_banner prints
CYCLE LIMIT REACHED and guard-cost-dispatch refuses dispatch. Raising the limit lifts the
hold; `nsight-emit-event close-out`, at the operator's word, runs the close-out instead. `propose`
alone is told of the limit, in its last stretch.

The limit comes from the host record (`limits` in .nsight/host.json, read by host_limits); the ledger
never sets it. Every started cycle counts
(discarded and reset ones too); the baseline and the close-out do not.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
import _nsight_fold as F  # noqa: E402
import _nsight_limits as LM  # noqa: E402

HOOKS = REPO_ROOT / "agent" / "hooks"
HOOK = HOOKS / "inject-intent-contract"
_NONE = object()
_COMMITTED = {"outcome": "committed", "commit": "abc123"}
_VERIFIED = {"verdict": "verified", "evidence_level": "mechanical",
             "claim": {"kind": "objective", "material": 10.0}, "artifacts": [".nsight/artifacts/x.ncu-rep"]}
_VERIFIED_BASELINE = {"verdict": "verified", "evidence_level": "mechanical",
                      "claim": {"kind": "baseline", "material": 0}}
PASS = {"verdict": "PASS"}


def fold(spec):
    """The folded state of a sequence of (role, outcome[, top-level fields]) events."""
    events = [{"id": f"e{i}", "ts": f"t{i}", "role": role, "outcome": out, **(top[0] if top else {})}
              for i, (role, out, *top) in enumerate(spec)]
    return F.fold_frontier(events)


def write_events(root, spec):
    """ROOT's .nsight/events.jsonl: the (role, outcome) events of SPEC."""
    lines = [json.dumps({"id": f"{i:08x}", "ts": "2026-12-04T00:00:00Z", "role": r,
                         "outcome": o, "summary": []}) for i, (r, o) in enumerate(spec)]
    (root / ".nsight" / "events.jsonl").write_text("\n".join(lines) + "\n")


def limits_of(limit):
    return {} if limit is _NONE else {"max_cycles": limit}


def types(state):
    return [o["type"] for o in state["open"]]


def seed():
    return ("seed", {"config": {}})


def baseline():
    return [("propose", {"proposal": {"requires_confirmation": False, "intent": "baseline"}}),
            ("apply", _COMMITTED), ("verify", _VERIFIED_BASELINE), ("adversary", PASS)]


def cycle(verdict="PASS", intent="refactor"):
    """One proposal through its adversary (a refactor, which owes no close-out)."""
    proposal = ("propose", {"proposal": {"requires_confirmation": False, "intent": intent}})
    return [proposal, ("apply", _COMMITTED), ("verify", _VERIFIED), ("adversary", {"verdict": verdict})]


def held(state, limit=_NONE, record=None):
    """The CYCLE LIMIT REACHED line the folded `state` shows under the cycle limit `limit` in the
    host record (`record` in its place when given), '' when none."""
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / ".nsight").mkdir()
        rec = {"limits": limits_of(limit)} if record is None else record
        (Path(tmp) / ".nsight" / "host.json").write_text(json.dumps(rec))
        return LM.cycle_banner(state, Path(tmp))


class Limit(unittest.TestCase):
    def test_no_limit_holds_nothing(self):
        state = fold([seed(), *baseline(), *cycle(), *cycle(), *cycle()])
        self.assertEqual(types(state), ["propose_required"])
        self.assertEqual(state["cycles_started"], 3)
        self.assertEqual(held(state), "")
        self.assertEqual(LM.cycle_banner(state, Path("/nonexistent")), "")   # no host record

    def test_a_record_without_a_limit_is_no_limit(self):
        state = fold([seed(), *baseline(), *cycle(), *cycle()])
        for record in ({}, {"limits": None}, {"limits": "junk"}, {"limits": {"max_cycles": None}}):
            with self.subTest(record=record):
                self.assertEqual(held(state, record=record), "")

    def test_a_bad_limit_is_no_limit(self):
        state = fold([seed(), *baseline(), *cycle(), *cycle(), *cycle()])
        for bad in (0, -1, True, "3", 2.5, None):
            with self.subTest(limit=bad):
                self.assertEqual(held(state, bad), "")

    def test_the_next_proposal_waits_at_the_limit(self):
        state = fold([seed(), *baseline(), *cycle(), *cycle()])
        self.assertEqual(types(state), ["propose_required"])
        self.assertEqual(state["cycles_started"], 2)
        banner = held(state, 2)
        self.assertTrue(banner.startswith(
            "CYCLE LIMIT REACHED: 2 cycles started, limits.max_cycles is 2. "
            "Do not dispatch subagents."), banner)
        self.assertIn("raises the limit", banner)
        self.assertIn("nsight-emit-event close-out", banner)
        self.assertNotIn("nsight-notify", banner)

    def test_nothing_holds_below_the_limit(self):
        self.assertEqual(held(fold([seed(), *baseline(), *cycle()]), 2), "")
        self.assertEqual(held(fold([seed(), *baseline()]), 1), "")     # the baseline is not one

    def test_a_cycle_in_flight_finishes(self):
        steps = [seed(), *baseline(), *cycle(),
                 ("propose", {"proposal": {"requires_confirmation": False, "intent": "refactor"}})]
        in_flight = fold(steps)
        self.assertEqual(types(in_flight), ["apply_required"])
        self.assertEqual(held(in_flight, 1), "")
        steps += [("apply", _COMMITTED), ("verify", _VERIFIED), ("adversary", PASS)]
        self.assertIn("2 cycles started, limits.max_cycles is 1", held(fold(steps), 1))

    def test_raising_the_limit_lifts_the_hold(self):
        steps = [seed(), *baseline(), *cycle(), *cycle()]
        self.assertNotEqual(held(fold(steps), 2), "")
        self.assertEqual(held(fold(steps), 3), "")
        steps += cycle()
        self.assertNotEqual(held(fold(steps), 3), "")

    def test_discarded_and_reset_cycles_count(self):
        reset = [("propose", {"proposal": {"requires_confirmation": False, "intent": "refactor"}}),
                 ("apply", {"outcome": "reset"})]
        rejected = [*cycle("REJECT"), ("discard", {})]
        for steps in ([*rejected, *reset], [*reset, *rejected]):
            state = fold([seed(), *baseline(), *steps])
            self.assertEqual(state["cycles_started"], 2)
            self.assertNotEqual(held(state, 2), "")

    def test_the_banner_names_nsight_notify_when_email_is_set_up(self):
        banner = held(fold([seed(), *baseline(), *cycle()]),
                      record={"notify": True, "limits": {"max_cycles": 1}})
        self.assertIn("nsight-notify is the only exception", banner)

    def test_a_reseed_at_the_limit_owes_a_proposal_that_waits(self):
        steps = [seed(), *baseline(), *cycle(intent="advance"),
                 ("propose", {"outcome": "goal-met"}), ("verify", _VERIFIED),
                 ("nsight-review", {"verdict": "accept"}), ("reseed", {})]
        state = fold(steps)
        self.assertEqual(types(state), ["propose_required"])
        self.assertNotEqual(held(state, 1), "")
        self.assertEqual(held(state, 2), "")

    def test_an_operator_confirm_that_opens_propose_waits_too(self):
        steps = [seed(), *baseline(), *cycle("FLAG", intent="harden"),
                 ("confirm", {"opens": "propose_required"})]
        self.assertEqual(types(fold(steps)), ["propose_required"])
        self.assertNotEqual(held(fold(steps), 1), "")

    def test_seed_config_does_not_set_the_limit(self):
        steps = [("seed", {"config": {"limits.max_cycles": 1}}), *baseline(), *cycle(), *cycle()]
        self.assertEqual(held(fold(steps)), "")
        self.assertNotEqual(held(fold(steps), 2), "")                        # the host record rules

    def test_a_config_event_does_not_change_the_limit(self):
        change = ("config", {"changes": {"limits.max_cycles": [None, 1]}})
        steps = [seed(), *baseline(), change, *cycle(), *cycle()]
        self.assertEqual(held(fold(steps)), "")

    def test_a_repeated_adversary_pass_does_not_double_count(self):
        state = fold([seed(), *baseline(), *cycle(), ("adversary", PASS), ("adversary", PASS)])
        self.assertEqual(state["cycles_started"], 1)
        self.assertEqual(max(Counter(types(state)).values()), 1)


class CloseOut(unittest.TestCase):
    """`close-out`: the operator's word in place of propose's terminal."""

    def test_it_runs_the_close_out_propose_s_terminal_runs(self):
        steps = [seed(), *baseline(), *cycle(intent="advance"), ("close-out", {})]
        [owed] = fold(steps)["open"]
        self.assertEqual(owed["type"], "verify_required")        # the end-to-end measurement
        self.assertTrue(owed["message"].startswith("the operator asked to close the loop out"))
        self.assertEqual(fold(steps)["cycle_intent"], "e2e")
        steps.append(("verify", _VERIFIED))
        self.assertEqual(types(fold(steps)), ["review_required"])
        steps.append(("nsight-review", {"verdict": "accept"}))
        self.assertEqual(types(fold(steps)), [])
        goal_met = [seed(), *baseline(), *cycle(intent="advance"),
                    ("propose", {"outcome": "goal-met"})]
        self.assertEqual(types(fold(goal_met)), ["verify_required"])

    def test_after_only_refactors_nothing_is_owed(self):
        state = fold([seed(), *baseline(), *cycle(), ("close-out", {})])
        self.assertEqual(types(state), [])
        self.assertIsNone(state["cycle_intent"])

    def test_with_no_proposal_owed_it_is_inert(self):
        in_flight = [seed(), *baseline(),
                     ("propose", {"proposal": {"requires_confirmation": False,
                                               "intent": "advance"}})]
        self.assertEqual(types(fold(in_flight + [("close-out", {})])), ["apply_required"])
        running = [seed(), *baseline(), ("dispatch", {"of": "propose"}, {"agent_id": "a1"}),
                   ("close-out", {})]
        state = fold(running)
        self.assertEqual([(o["type"], o["state"]) for o in state["open"]],
                         [("propose_required", "running")])


class Hold(unittest.TestCase):
    """The hold through the hooks: nsight-frontier's banner, the dispatch guard, nsight-emit-event."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".nsight").mkdir()

    def session(self, spec, limit):
        write_events(self.root, spec)
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"limits": limits_of(limit)}))

    def hook(self, name, *args, stdin="", expect=0):
        r = subprocess.run([sys.executable, str(HOOKS / name), *args], capture_output=True,
                           text=True, cwd=self.root, input=stdin, timeout=60)
        self.assertEqual(r.returncode, expect, r.stderr)
        return r

    def guard(self, subagent="propose"):
        return self.hook("guard-cost-dispatch", stdin=json.dumps({
            "hook_event_name": "PreToolUse", "cwd": str(self.root), "tool_name": "Agent",
            "tool_input": {"subagent_type": subagent, "prompt": "go"}})).stdout

    def test_the_frontier_opens_with_the_banner(self):
        self.session([seed(), *baseline(), *cycle()], 1)
        first = self.hook("nsight-frontier").stdout.split("\n", 1)[0]
        self.assertTrue(first.startswith("CYCLE LIMIT REACHED: 1 cycle started"), first)
        self.session([seed(), *baseline(), *cycle()], 2)
        self.assertNotIn("CYCLE LIMIT", self.hook("nsight-frontier").stdout)

    def test_dispatch_is_refused_but_nsight_notify(self):
        self.session([seed(), *baseline(), *cycle()], 1)
        reason = json.loads(self.guard())["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertTrue(reason.startswith("Refused. CYCLE LIMIT REACHED:"), reason)
        self.assertEqual(self.guard("nsight-notify"), "")
        self.session([seed(), *baseline(), *cycle()], 2)
        self.assertEqual(self.guard(), "")

    def test_stop_orchestrator_lets_the_session_wait_at_the_limit(self):
        stop = json.dumps({"hook_event_name": "Stop"})
        self.session([seed(), *baseline(), *cycle()], 1)
        self.assertEqual(self.hook("stop-orchestrator", stdin=stop).stdout, "")
        self.session([seed(), *baseline(), *cycle()], 2)
        self.assertIn("[propose_required]",
                      json.loads(self.hook("stop-orchestrator", stdin=stop).stdout)["reason"])

    def test_close_out_is_recorded_while_a_proposal_is_owed_and_refused_otherwise(self):
        self.session([seed(), *baseline(), *cycle(intent="advance")], 1)
        self.hook("nsight-emit-event", "close-out")
        events = F.read_events(self.root)
        self.assertEqual(events[-1]["role"], "close-out")
        state = F.fold_frontier(events)
        self.assertEqual(types(state), ["verify_required"])
        self.assertEqual(self.guard("verify"), "")                          # the hold is lifted
        r = self.hook("nsight-emit-event", "close-out", expect=1)
        self.assertIn("close-out refused: no proposal is owed", r.stderr)
        self.assertEqual(len(F.read_events(self.root)), len(events))


class BudgetNudge(unittest.TestCase):
    """What a role is told at SubagentStart: only propose, only in the last stretch of the limit."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".nsight").mkdir()

    def start(self, role, limit, started):
        """The additionalContext the role gets after `started` cycles under `limit` ('' if none)."""
        spec = [seed(), *baseline()]
        for _ in range(started):
            spec += cycle()
        write_events(self.root, spec)
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"name": "s1x",
                                                                 "limits": limits_of(limit)}))
        r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True, cwd=self.root,
                           input=json.dumps({"hook_event_name": "SubagentStart", "agent_type": role}),
                           env=dict(os.environ))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def test_nothing_before_the_tail(self):
        self.assertNotIn("cycle budget", self.start("propose", 10, 5))

    def test_the_tail_is_two_of_ten(self):
        self.assertNotIn("cycle budget", self.start("propose", 10, 7))   # 3 remain
        block = self.start("propose", 10, 8)                              # 2 remain
        self.assertIn("cycle budget", block)
        self.assertIn("2 cycles remain", block)

    def test_the_tail_is_ten_percent_of_a_hundred(self):
        self.assertNotIn("cycle budget", self.start("propose", 100, 89))
        self.assertIn("10 cycles remain", self.start("propose", 100, 90))

    def test_a_limit_of_one_reads_as_the_last(self):
        block = self.start("propose", 1, 0)
        self.assertIn("cycle budget", block)
        self.assertIn("last cycle", block)

    def test_no_limit_no_block(self):
        for started in (0, 3, 50):
            self.assertNotIn("cycle budget", self.start("propose", _NONE, started))

    def test_only_propose_hears_of_it(self):
        for role in ("apply", "verify", "adversary"):
            context = self.start(role, 10, 9)
            self.assertNotIn("cycle budget", context)
            self.assertNotIn("max_cycles", context)

    def test_the_block_is_a_fact_and_a_framing(self):
        block = self.start("propose", 10, 9)
        self.assertIn("1 cycle remains", block)
        for word in ("land", "verify", "no-move"):
            self.assertIn(word, block)
        self.assertNotIn("$", block)


if __name__ == "__main__":
    unittest.main()
