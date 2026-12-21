#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for `reroute`: the orchestrator's move out of the frontier. From any state it sets aside
everything open and opens the obligation it names; a committed candidate not yet accepted is
dropped unless the target acts on it. It records no verdict and moves no checkpoint.
nsight-emit-event refuses only a reroute whose target has nothing to act on.

Run:  uv run python -m unittest tests.test_reroute -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS = REPO_ROOT / "agent" / "hooks"
sys.path.insert(0, str(HOOKS))
import _nsight_fold as F  # noqa: E402

_VERIFIED = {"verdict": "verified", "evidence_level": "mechanical",
             "claim": {"kind": "objective", "material": 10.0}, "artifacts": [".nsight/artifacts/x"]}
_BASELINE = {"verdict": "verified", "evidence_level": "mechanical",
             "claim": {"kind": "baseline", "material": 0}}


def proposal(intent="advance"):
    return ("propose", {"proposal": {"requires_confirmation": False, "intent": intent}})


def committed(commit):
    return ("apply", {"outcome": "committed", "commit": commit})


BASELINE = [("seed", {"config": {}}), proposal("baseline"), committed("c0"),
            ("verify", _BASELINE), ("adversary", {"verdict": "PASS"})]


def events(spec):
    """Events of (role, outcome[, top-level fields]) specs."""
    return [{"id": f"{i:08x}", "ts": "2026-12-04T00:00:00Z", "role": r, "outcome": o,
             "summary": [], **(top[0] if top else {})} for i, (r, o, *top) in enumerate(spec)]


def fold(spec):
    return F.fold_frontier(events(spec))


def types(state):
    return [(o["type"], o["state"]) for o in state["open"]]


def reroute(opens, **extra):
    return ("reroute", {"opens": opens, "why": "the operator asked", **extra})


class Fold(unittest.TestCase):
    def test_it_sets_aside_what_is_open_and_opens_the_target(self):
        state = fold([*BASELINE, proposal(), reroute("propose_required")])
        self.assertEqual(types(state), [("propose_required", "pending")])
        self.assertTrue(state["open"][0]["message"].startswith("rerouted"))

    def test_a_candidate_not_yet_accepted_is_dropped_and_nothing_is_accepted(self):
        before = fold([*BASELINE, proposal(), committed("c1")])
        self.assertEqual(before["candidate"]["commit"], "c1")
        state = fold([*BASELINE, proposal(), committed("c1"),
                      reroute("propose_required", reverted="c1")])
        self.assertIsNone(state["candidate"])
        self.assertEqual(state["last_checkpoint"], before["last_checkpoint"])
        self.assertEqual(state["kept"], before["kept"])
        self.assertFalse(state["advanced"])

    def test_a_target_that_acts_on_the_candidate_keeps_it(self):
        for opens in ("verify_required", "adversary_required", "discard_required"):
            with self.subTest(opens=opens):
                state = fold([*BASELINE, proposal(), committed("c1"), reroute(opens)])
                self.assertEqual(types(state), [(opens, "pending")])
                self.assertEqual(state["candidate"]["commit"], "c1")

    def test_a_rerouted_verify_goes_on_through_the_loop(self):
        spec = [*BASELINE, proposal(), committed("c1"), ("verify", _VERIFIED),
                reroute("verify_required"), ("verify", _VERIFIED),
                ("adversary", {"verdict": "PASS"})]
        state = fold(spec)
        self.assertEqual(state["last_checkpoint"]["commit"], "c1")
        self.assertEqual(types(state), [("propose_required", "pending")])

    def test_it_never_moves_the_checkpoint(self):
        for opens in F.REROUTE_TARGETS:
            with self.subTest(opens=opens):
                spec = [*BASELINE, proposal(), committed("c1"), ("verify", _VERIFIED)]
                before, after = fold(spec), fold(spec + [reroute(opens)])
                self.assertEqual(after["last_checkpoint"], before["last_checkpoint"])
                self.assertEqual(after["findings"], before["findings"])

    def test_a_target_with_nothing_to_act_on_is_inert(self):
        idle = [*BASELINE]
        for opens in ("verify_required", "adversary_required", "discard_required", "nope"):
            with self.subTest(opens=opens):
                self.assertEqual(types(fold(idle + [reroute(opens)])), types(fold(idle)))
        fresh = [("seed", {"config": {}})]
        self.assertEqual(types(fold(fresh + [reroute("apply_required")])), types(fold(fresh)))

    def test_apply_re_runs_the_proposal_in_flight(self):
        state = fold([*BASELINE, proposal(), ("apply", {"outcome": "reset"}),
                      reroute("apply_required")])
        self.assertEqual(types(state), [("apply_required", "pending")])
        self.assertEqual(state["cycle_intent"], "advance")

    def test_the_close_out_measurement_can_be_rerouted_to_again(self):
        spec = [*BASELINE, proposal(), committed("c1"), ("verify", _VERIFIED),
                ("adversary", {"verdict": "PASS"}), ("propose", {"outcome": "goal-met"}),
                ("verify", _VERIFIED)]
        self.assertEqual(types(fold(spec)), [("review_required", "pending")])
        state = fold(spec + [reroute("verify_required")])
        self.assertEqual(types(state), [("verify_required", "pending")])
        self.assertEqual(state["cycle_intent"], "e2e")

    def test_the_review_can_be_asked_for_at_any_point(self):
        spec = [*BASELINE, proposal(), reroute("review_required")]
        self.assertEqual(types(fold(spec)), [("review_required", "pending")])
        self.assertEqual(types(fold(spec + [("nsight-review", {"verdict": "accept"})])), [])

    def test_a_worker_set_aside_lands_on_nothing(self):
        spec = [*BASELINE, proposal(), ("dispatch", {"of": "apply"}, {"agent_id": "a1"}),
                reroute("propose_required")]
        stop = {"id": "ffffffff", "ts": "2026-12-04T00:00:00Z", "role": "apply",
                "agent_id": "a1", "outcome": {"outcome": "committed", "commit": "c1"},
                "summary": []}
        state = F.fold_frontier(events(spec) + [stop])
        self.assertEqual(types(state), [("propose_required", "pending")])
        self.assertIn("ffffffff", state["ignored"])
        self.assertIsNone(state["candidate"])


class Command(unittest.TestCase):
    """nsight-emit-event reroute in a session clone."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".nsight").mkdir()
        self.log = self.root / ".nsight" / "events.jsonl"

    def session(self, spec):
        self.log.write_text("".join(json.dumps(e) + "\n" for e in events(spec)))

    def emit(self, *args, expect=0):
        r = subprocess.run([sys.executable, str(HOOKS / "nsight-emit-event"), "reroute", *args],
                           capture_output=True, text=True, cwd=self.root, timeout=60)
        self.assertEqual(r.returncode, expect, r.stderr)
        return r

    def test_it_records_the_target_the_reason_and_the_revert(self):
        self.session([*BASELINE, proposal(), committed("c1")])
        self.emit("--opens", "propose_required", "--why", "try tiling instead", "--commit", "r1")
        last = F.read_events(self.root)[-1]
        self.assertEqual(last["role"], "reroute")
        self.assertEqual(last["outcome"], {"opens": "propose_required",
                                           "why": "try tiling instead", "reverted": "r1"})
        self.assertIn("try tiling instead", last["summary"][0])
        self.assertEqual(types(F.fold_frontier(F.read_events(self.root))),
                         [("propose_required", "pending")])

    def test_it_needs_a_target_and_a_reason(self):
        self.session(BASELINE)
        for args in ((), ("--opens", "propose_required"), ("--why", "x"),
                     ("--opens", "propose_required", "--why", " ")):
            with self.subTest(args=args):
                self.assertIn("reroute needs", self.emit(*args, expect=2).stderr)

    def test_a_target_with_nothing_to_act_on_is_refused(self):
        self.session(BASELINE)
        n = len(F.read_events(self.root))
        r = self.emit("--opens", "verify_required", "--why", "x", expect=1)
        self.assertIn("reroute refused: no committed candidate is in flight", r.stderr)
        r = self.emit("--opens", "nope", "--why", "x", expect=1)
        self.assertIn("is not a reroute target", r.stderr)
        self.assertEqual(len(F.read_events(self.root)), n)


if __name__ == "__main__":
    unittest.main()
