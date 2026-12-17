#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for agent/hooks/_nsight_fold.py.

The append-only event log is the source of truth; the obligation frontier is a
DERIVED view, folded from the events through the shared transition rules
(fold_frontier). These tests exercise that fold directly (correct frontier per
scenario, list semantics, close-then-open ordering, the resolve event, and the
unresolved-stays-open contract), plus the other fold internals nsight-frontier and the
hook rely on: render_trace, the findings ledger, and read_events robustness.

Frontiers are asserted by the (type, message) sequence.
"""
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
import _nsight_fold as F  # noqa: E402
import _nsight_hooklib as L  # noqa: E402
from tests.helpers import event  # noqa: E402


def _id(i):
    """The id of the I-th event of a test's log."""
    return f"{i:08x}"


def _ev(i, role, outcome, **extra):
    """The I-th event of a test's log, in the shape the writers make; `agent_id` (a Stop's or a
    dispatch's) goes in EXTRA. Its Stops name no dispatch unless the test adds one."""
    return event(role, outcome, id=_id(i), **extra)


def _log(specs):
    """The events of a sequence of (role, outcome[, fields])."""
    return [_ev(i, spec[0], spec[1], **(spec[2] if len(spec) > 2 else {}))
            for i, spec in enumerate(specs)]


def folded(events_spec):
    """The (type, message) frontier the log of EVENTS_SPEC, (role, outcome) pairs, folds to."""
    return [(o["type"], o["message"]) for o in F.fold_frontier(_log(events_spec))["open"]]


def _lead(events_spec):
    """The events of a lead-in (role, outcome) sequence, with ids apart from a test's own."""
    return [_ev(0x1000 + i, role, out) for i, (role, out) in enumerate(events_spec)]


# Reusable role outcomes.
_PROPOSAL = {"proposal": {"requires_confirmation": False, "intent": "advance"}}
_PROPOSAL_CONFIRM = {"proposal": {"requires_confirmation": True, "intent": "advance"}}
# A proposal that names the knowledge domain its change belongs to. Optional: the roles
# acting on it inherit the name via fold cycle_domain; omitted, the cycle has no domain.
_PROPOSAL_DOMAIN = {"proposal": {"requires_confirmation": False, "intent": "advance", "domain": "fortran-gpu"}}
_VERIFIED = {"verdict": "verified", "evidence_level": "mechanical",
          "claim": {"kind": "objective", "material": 10.0}, "artifacts": [".nsight/artifacts/x.ncu-rep"]}
_NEUTRAL = {"verdict": "neutral", "evidence_level": "mechanical", "claim": {"kind": "correctness", "material": 0}}
# A correct-but-slower candidate: neutral verdict, NEGATIVE objective materiality. Rides the
# neutral path to the adversary; the adversary adjudicates whether the regression is a dead
# approach (REJECT) or a recoverable step (FLAG). Never `failed` — the gate passed.
_REGRESSED = {"verdict": "neutral", "evidence_level": "independent",
              "claim": {"kind": "objective", "material": -1.5}, "artifacts": [".nsight/artifacts/r.nsys-rep"]}
_FAILED = {"verdict": "failed", "evidence_level": "mechanical", "claim": {"kind": "correctness"}}
_FAILED_BASE = {"verdict": "failed", "evidence_level": "mechanical", "claim": {"kind": "baseline"}}
# Turn zero's proposal: the baseline intent, which routes a failed gate to the operator.
_PROPOSAL_BASE = {"proposal": {"requires_confirmation": False, "intent": "baseline"}}
_COMMITTED = {"outcome": "committed", "commit": "abc123"}
_VERIFIED_BASELINE = {"verdict": "verified", "evidence_level": "mechanical",
                      "claim": {"kind": "baseline", "material": 0}}
# Turn zero, done with: the next proposal opens cycle 1 under the intent it names.
_TURN_ZERO = [("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", {"outcome": "reset"})]
# An advance cycle with apply_required, verify_required or adversary_required open.
_AT_APPLY = _TURN_ZERO + [("propose", _PROPOSAL)]
_AT_VERIFY = _AT_APPLY + [("apply", _COMMITTED)]
_AT_ADVERSARY = _AT_VERIFY + [("verify", _VERIFIED)]
# A candidate the adversary bounced twice: the fold has escalated it to the operator.
_ESCALATED = _AT_APPLY + [("apply", _COMMITTED), ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"}),
              ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"})]


class TestFoldFrontier(unittest.TestCase):
    """fold_frontier replays role events through the transition rules to derive the
    open-obligation frontier. Assert the frontier each scenario produces."""

    def assertOpens(self, events_spec, expected_types):
        self.assertEqual([t for t, _ in folded(events_spec)], expected_types)

    # -- single-edge scenarios (matrix 1-16) ------------------------------------

    def test_seed_opens_propose(self):
        self.assertOpens([("seed", {})], ["propose_required"])

    def test_propose_move_opens_apply(self):
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL)], ["apply_required"])

    def test_propose_move_requires_confirmation_opens_confirm(self):
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_CONFIRM)], ["confirm_required"])

    def test_propose_goal_met_closes_propose(self):
        # A PARSEABLE terminal (goal-met) CLOSES propose_required. With no accepted work there
        # is nothing to review → empty frontier = STOP. (Close-out: TestCloseOutReview.)
        self.assertOpens([("seed", {}), ("propose", {"outcome": "goal-met"})], [])

    def test_propose_no_move_closes_propose(self):
        # no-move (converged) is the other parseable terminal → also closes → STOP.
        self.assertOpens([("seed", {}), ("propose", {"outcome": "no-move"})], [])

    def test_propose_unparseable_stays_open(self):
        # An UNPARSEABLE propose (no proposal, no terminal) leaves propose_required OPEN
        # — the STUCK signal, structurally distinct from a clean goal-met/no-move stop.
        self.assertOpens([("seed", {}), ("propose", {})], ["propose_required"])

    def test_propose_blocked_goes_to_the_operator(self):
        # blocked: no change can land until the operator removes what blocks it. It closes
        # propose_required and opens confirm_required; on yes the operator resumes the loop.
        blocked = [("seed", {}), ("propose", _PROPOSAL), ("apply", {"outcome": "reset"}),
                   ("propose", {"outcome": "blocked"})]
        self.assertOpens(blocked, ["confirm_required"])
        self.assertIn("propose is blocked", folded(blocked)[0][1])
        self.assertOpens(blocked + [("confirm", {"opens": "propose_required"})],
                         ["propose_required"])

    def test_confirm_opens_apply_for_a_confirmed_proposal(self):
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_CONFIRM),
                          ("confirm", {"opens": "apply_required"})], ["apply_required"])

    def test_a_confirm_with_no_opens_is_inert(self):
        events = [("seed", {}), ("propose", _PROPOSAL_CONFIRM), ("confirm", {})]
        self.assertOpens(events, ["confirm_required"])

    def test_confirm_opens_named_obligation(self):
        # A confirmed red baseline opens propose_required, not apply — confirm carries `opens`.
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED), ("verify", _FAILED_BASE),
                          ("confirm", {"opens": "propose_required"})],
                         ["propose_required"])

    def test_confirm_unknown_opens_stays_open(self):
        # An unrecognized `opens` target leaves confirm_required OPEN (fail-loud).
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED), ("verify", _FAILED_BASE),
                          ("confirm", {"opens": "bogus_required"})],
                         ["confirm_required"])

    def test_confirm_opens_discard(self):
        # A re-verify escalation the operator resolves toward discard: confirm carries
        # opens=discard_required (the new drain path for a candidate that cannot be measured).
        self.assertOpens(_ESCALATED + [("confirm", {"opens": "discard_required"})],
                         ["discard_required"])

    def test_confirm_opens_verify(self):
        # The operator directs one more measurement of the escalated candidate.
        self.assertOpens(_ESCALATED + [("confirm", {"opens": "verify_required"})],
                         ["verify_required"])

    def test_confirmed_reverify_escalates_again(self):
        # reverify_count is not reset by the confirm: a further REVERIFY goes back to the
        # operator, never to another automatic re-verify.
        self.assertOpens(_ESCALATED + [("confirm", {"opens": "verify_required"}),
                                       ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"})],
                         ["confirm_required"])

    def test_repeated_confirm_does_not_duplicate(self):
        # A second confirm for a target already open does not open it twice.
        self.assertOpens(_ESCALATED + [("confirm", {"opens": "verify_required"}),
                                       ("confirm", {"opens": "verify_required"})],
                         ["verify_required"])

    def test_apply_committed_opens_verify(self):
        self.assertOpens(_AT_APPLY + [("apply", _COMMITTED)], ["verify_required"])

    def test_apply_reset_opens_propose(self):
        # A reset continues the loop from the same checkpoint; an empty frontier here
        # would read as a clean stop.
        self.assertOpens(_AT_APPLY + [("apply", {"outcome": "reset"})], ["propose_required"])

    def test_verify_verified_opens_adversary(self):
        self.assertOpens(_AT_VERIFY + [("verify", _VERIFIED)], ["adversary_required"])

    def test_verify_neutral_opens_adversary(self):
        # neutral is acceptable — flows through the adversary like verified.
        self.assertOpens(_AT_VERIFY + [("verify", _NEUTRAL)], ["adversary_required"])

    def test_verify_regressed_opens_adversary(self):
        # A correct-but-slower candidate (neutral, negative materiality) is NOT failed —
        # it flows to the adversary to adjudicate, exactly like any neutral.
        self.assertOpens(_AT_VERIFY + [("verify", _REGRESSED)], ["adversary_required"])

    def test_verify_failed_baseline_opens_confirm(self):
        # A failed BASELINE escalates to the operator, never auto-fixes.
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED), ("verify", _FAILED_BASE)],
                         ["confirm_required"])

    def test_verify_failed_routes_on_intent_not_claim_kind(self):
        # The cycle's intent decides the route: a baseline claim on an advance cycle is an
        # ordinary failed candidate, and a failed baseline cycle escalates whatever verify
        # called its claim.
        self.assertOpens(_AT_VERIFY + [("verify", _FAILED_BASE)], ["discard_required"])
        self.assertOpens([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED), ("verify", _FAILED)], ["confirm_required"])

    def test_first_proposal_is_the_baseline_whatever_it_names(self):
        # A red origin goes to the operator even when turn zero's proposal mislabels itself.
        for proposal in (_PROPOSAL, {"proposal": {"intent": "refactor"}}, _PROPOSAL_BASE):
            with self.subTest(proposal=proposal):
                self.assertOpens([("seed", {}), ("propose", proposal), ("apply", _COMMITTED),
                                  ("verify", _FAILED)], ["confirm_required"])

    def test_verify_failed_nonbaseline_opens_discard(self):
        self.assertOpens(_AT_VERIFY + [("verify", _FAILED)], ["discard_required"])

    def test_adversary_pass_opens_propose(self):
        self.assertOpens(_AT_ADVERSARY + [("adversary", {"verdict": "PASS"})], ["propose_required"])

    def test_adversary_flag_opens_propose(self):
        # FLAG accepts too (checkpoint stands; concern surfaced, not blocking).
        self.assertOpens(_AT_ADVERSARY + [("adversary", {"verdict": "FLAG"})], ["propose_required"])

    def test_adversary_reject_opens_discard(self):
        self.assertOpens(_AT_ADVERSARY + [("adversary", {"verdict": "REJECT"})], ["discard_required"])

    def test_discard_opens_propose(self):
        self.assertOpens([("discard", {})], ["propose_required"])

    def test_repeated_discard_opens_propose_once(self):
        # A second discard after the first (as after confirm --opens discard_required).
        self.assertOpens(_AT_ADVERSARY + [("adversary", {"verdict": "REJECT"}), ("discard", {}),
                          ("discard", {})], ["propose_required"])

    # -- the adversary message carries evidence_level + materiality (depth-scaling) --

    def test_adversary_message_carries_evidence_level_and_materiality(self):
        msg = folded(_AT_VERIFY + [("verify", _VERIFIED)])[0][1]
        self.assertIn("evidence_level: mechanical", msg)
        self.assertIn("materiality: 10.0", msg)

    # -- multi-step chains (matrix 23-28) ---------------------------------------

    def test_full_green_loop(self):
        # seed→propose→apply→verify(verified)→adversary(PASS): drained, ready to loop.
        self.assertOpens([
            ("seed", {}), ("propose", _PROPOSAL), ("apply", _COMMITTED),
            ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),
        ], ["propose_required"])

    def test_baseline_green_turn_zero(self):
        # Baseline is the same edges, distinguished only by its intent.
        self.assertOpens([
            ("seed", {}),
            ("propose", _PROPOSAL_BASE),
            ("apply", {"outcome": "committed", "commit": "origin0"}),
            ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                        "claim": {"kind": "baseline", "material": 0}, "artifacts": []}),
            ("adversary", {"verdict": "PASS"}),
        ], ["propose_required"])

    def test_baseline_red_escalates_to_confirm(self):
        self.assertOpens([
            ("seed", {}), ("propose", _PROPOSAL_BASE),
            ("apply", {"outcome": "committed", "commit": "origin0"}),
            ("verify", _FAILED_BASE),
        ], ["confirm_required"])

    def test_discard_path_reproposes(self):
        self.assertOpens(_AT_APPLY + [
            ("apply", _COMMITTED), ("verify", _FAILED), ("discard", {}),
        ], ["propose_required"])

    def test_reject_then_discard_then_repropose(self):
        self.assertOpens(_AT_APPLY + [
            ("apply", _COMMITTED), ("verify", _VERIFIED),
            ("adversary", {"verdict": "REJECT"}), ("discard", {}),
        ], ["propose_required"])

    def test_regression_flag_keeps_and_reproposes(self):
        # A FLAGged regression is kept on HEAD (no discard) and the loop re-opens propose —
        # the recovery arc continues from HEAD.
        self.assertOpens(_AT_APPLY + [
            ("apply", _COMMITTED), ("verify", _REGRESSED),
            ("adversary", {"verdict": "FLAG"}),
        ], ["propose_required"])

    def test_regression_reject_opens_discard(self):
        # A regression the adversary judges intrinsic (or a dead arc) is discarded like any
        # REJECT — the dead-arc revert path.
        self.assertOpens(_AT_APPLY + [
            ("apply", _COMMITTED), ("verify", _REGRESSED),
            ("adversary", {"verdict": "REJECT"}),
        ], ["discard_required"])

    def test_close_then_open_same_event(self):
        # verify(verified) closes verify_required then opens adversary_required in one
        # transition — the id()-based stamping must survive this.
        self.assertOpens(_AT_VERIFY + [("verify", _VERIFIED)], ["adversary_required"])


_REVERIFY = {"verdict": "REVERIFY"}


class TestAdversaryReverify(unittest.TestCase):
    """REVERIFY condemns the verification, not the candidate: the same commit is re-measured
    (verify_required re-opens, commit untouched), bounded at MAX_REVERIFY bounces per candidate
    — then the fold escalates to the operator (confirm_required)."""

    def assertOpens(self, events_spec, expected_types):
        self.assertEqual([t for t, _ in folded(events_spec)], expected_types)

    def _cycle_to_adversary(self):
        # seed → propose → apply(commit) → verify(verified): adversary_required is open.
        return [("seed", {}), ("propose", _PROPOSAL), ("apply", _COMMITTED), ("verify", _VERIFIED)]

    def test_one_reverify_reopens_verify(self):
        # A single REVERIFY sends the same committed candidate back to verify.
        self.assertOpens(self._cycle_to_adversary() + [("adversary", _REVERIFY)],
                         ["verify_required"])

    def test_second_reverify_escalates_to_confirm(self):
        # Bounce, re-verify, bounce again on the SAME candidate (no new commit): the second
        # REVERIFY exceeds MAX_REVERIFY=1 and escalates to the operator.
        events = self._cycle_to_adversary() + [
            ("adversary", _REVERIFY),          # bounce 1 → verify_required
            ("verify", _VERIFIED),             # re-measure → adversary_required
            ("adversary", _REVERIFY),          # bounce 2 → over budget
        ]
        self.assertOpens(events, ["confirm_required"])

    def test_new_commit_resets_reverify_budget(self):
        # A REVERIFY on one candidate does not spend the budget of the NEXT candidate: a fresh
        # apply-commit resets the count, so its first REVERIFY re-verifies (does not escalate).
        events = self._cycle_to_adversary() + [
            ("adversary", _REVERIFY),          # candidate A, bounce 1
            ("verify", _VERIFIED),
            ("adversary", {"verdict": "PASS"}),  # A accepted → propose_required
            ("propose", _PROPOSAL),            # apply_required
            ("apply", {"outcome": "committed", "commit": "def456"}),  # candidate B — resets budget
            ("verify", _VERIFIED),
            ("adversary", _REVERIFY),          # B, bounce 1 → re-verify, NOT escalate
        ]
        self.assertOpens(events, ["verify_required"])

    def test_reverify_clears_stale_checkpoint_evidence(self):
        # The Tier-2 correctness guard: after a REVERIFY voids the verification, a re-verify
        # that returns NEUTRAL (not verified) followed by PASS must NOT promote the commit —
        # the stale verified/artifacts from the first pass are cleared, so nothing banks.
        events_spec = self._cycle_to_adversary() + [
            ("adversary", _REVERIFY),          # void the first (verified) verification
            ("verify", _NEUTRAL),              # re-measure comes back neutral — not a green
            ("adversary", {"verdict": "PASS"}),  # accepted onto HEAD, but neutral ⇒ no advance
        ]
        events = _log(events_spec)
        self.assertIsNone(F.fold_frontier(events)["last_checkpoint"])


class TestRoleIdentity(unittest.TestCase):
    """An event whose role keys no transition is skipped (inert)."""

    def _types(self, events):
        return [o["type"] for o in F.fold_frontier(events)["open"]]

    def test_unknown_role_is_inert(self):
        # A name that keys no transition (e.g. nsight-notify, or a stale/foreign event) → skipped.
        for name in ("nsight-notify", "nsight-assist", "something-else"):
            events = [event(name, {"outcome": "committed"})]
            self.assertEqual(self._types(events), [], f"{name} should be inert")


class TestResolveEvent(unittest.TestCase):
    """A resolve event (orchestrator-emitted, the stuck-drain escape hatch) closes
    the named obligation in the fold. CLOSES-only."""

    def test_resolve_closes_named_obligation(self):
        events = [
            event("seed", {}),        # opens propose_required
            event("resolve", {"resolves": "propose_required"}),
        ]
        self.assertEqual(F.fold_frontier(events)["open"], [])

    def test_resolve_before_open_is_noop(self):
        events = [event("resolve", {"resolves": "confirm_required"})]
        self.assertEqual(F.fold_frontier(events)["open"], [])


class TestUnresolvedStaysOpen(unittest.TestCase):
    """A drain with an unresolved outcome must NOT close its obligation — the
    workflow cannot silently advance past a step whose result the engine could not
    resolve; the still-open obligation is the structural remediation cue. Holds for
    every role, including a committed apply whose verify never wrote a verification record."""

    def _types(self, events):
        return [o["type"] for o in F.fold_frontier(events)["open"]]

    def test_apply_unresolved_leaves_open(self):
        events = [
            event("seed", {}),
            event("propose", _PROPOSAL),   # opens apply_required
            event("apply", {"outcome": "unresolved"}),
        ]
        self.assertEqual(self._types(events), ["apply_required"])

    def test_apply_reset_still_closes(self):
        events = [
            event("seed", {}),
            event("propose", _PROPOSAL),
            event("apply", {"outcome": "reset"}),
        ]
        self.assertEqual(self._types(events), ["propose_required"])

    def test_commit_with_no_green_fact_leaves_verify_open(self):
        # THE pairing invariant: a committed apply whose verify produced no verdict
        # leaves verify_required OPEN — the commit is not accepted, and this is the same
        # fail-loud "stuck here" signal, reusing the unresolved-drain remediation.
        events = _lead(_AT_VERIFY) + [
            event("verify", {}),         # no verdict
        ]
        self.assertEqual(self._types(events), ["verify_required"])

    def test_adversary_unknown_leaves_open(self):
        events = _lead(_AT_ADVERSARY) + [
            event("adversary", {"verdict": "UNKNOWN"}),
        ]
        self.assertEqual(self._types(events), ["adversary_required"])

    def test_redispatch_after_unresolved_recovers(self):
        events = _lead(_AT_VERIFY) + [
            event("verify", {}),         # stuck: no verdict
            event("verify", _VERIFIED),     # re-run → closes+opens adversary
        ]
        self.assertEqual(self._types(events), ["adversary_required"])


class TestObligationLifecycle(unittest.TestCase):
    """An obligation carries a liveness state: pending (owed, no worker) → running
    (a dispatch event flipped it; agent_id names who) → closed (a foldable Stop
    outcome) OR reset to pending (an unparseable Stop — the worker is done but
    produced nothing foldable, so re-dispatch). This is what lets the orchestrator
    tell 'in flight, wait' from 'returned nothing, re-dispatch' instead of guessing."""

    def _ob(self, events, ob_type):
        for o in F.fold_frontier(events)["open"]:
            if o["type"] == ob_type:
                return o
        return None

    def test_new_obligation_is_pending(self):
        ob = self._ob([event("seed", {})], "propose_required")
        self.assertEqual(ob["state"], "pending")
        self.assertIsNone(ob["agent_id"])

    def test_dispatch_flips_to_running_and_stamps_agent(self):
        events = [
            event("seed", {}),               # opens propose_required
            event("dispatch", {"of": "propose"}, agent_id="aa33f5"),
        ]
        ob = self._ob(events, "propose_required")
        self.assertEqual(ob["state"], "running")
        self.assertEqual(ob["agent_id"], "aa33f5")

    def test_unparseable_stop_resets_running_to_pending(self):
        # THE fix for the trust-collapse: a dispatched (running) obligation whose Stop
        # outcome is unparseable resets to pending — a finished worker's obligation must
        # never read as still in-flight.
        events = [
            event("seed", {}),
            event("dispatch", {"of": "propose"}, agent_id="x"),
            event("propose", {}),            # unparseable → stays open
        ]
        ob = self._ob(events, "propose_required")
        self.assertEqual(ob["state"], "pending")
        self.assertIsNone(ob["agent_id"])

    def test_parseable_stop_closes_the_running_obligation(self):
        # A foldable outcome closes the obligation entirely (advances the loop); the
        # successor obligation is born pending, unowned.
        events = [
            event("seed", {}),
            event("dispatch", {"of": "propose"}, agent_id="x"),
            event("propose", _PROPOSAL),     # closes propose, opens apply
        ]
        self.assertIsNone(self._ob(events, "propose_required"))
        nxt = self._ob(events, "apply_required")
        self.assertEqual(nxt["state"], "pending")
        self.assertIsNone(nxt["agent_id"])

    def test_redispatch_reflips_to_running(self):
        # After a reset-to-pending, a fresh dispatch flips it back to running with the
        # new owner — the recovery path a stuck obligation actually takes.
        events = [
            event("seed", {}),
            event("dispatch", {"of": "propose"}, agent_id="dead"),
            event("propose", {}),            # unparseable → pending
            event("dispatch", {"of": "propose"}, agent_id="fresh"),
        ]
        ob = self._ob(events, "propose_required")
        self.assertEqual(ob["state"], "running")
        self.assertEqual(ob["agent_id"], "fresh")

    def test_dispatch_for_absent_obligation_is_inert(self):
        # A dispatch naming a role with no matching open obligation flips nothing and
        # never crashes the fold (a race, or a stale dispatch).
        events = [
            event("seed", {}),               # only propose_required open
            event("dispatch", {"of": "verify"}, agent_id="x"),
        ]
        self.assertEqual([o["type"] for o in F.fold_frontier(events)["open"]], ["propose_required"])
        self.assertEqual(self._ob(events, "propose_required")["state"], "pending")

    def test_format_obligations_shows_state(self):
        events = [
            event("seed", {}),
            event("dispatch", {"of": "propose"}, agent_id="aa33f5"),
        ]
        out = F.format_obligations(F.fold_frontier(events))
        self.assertIn("RUNNING", out)
        self.assertIn("aa33f5", out)
        self.assertIn("[propose_required] → propose", out)  # drain-target shape preserved


class TestLastGreen(unittest.TestCase):
    """fold_frontier derives last_checkpoint — the accepted checkpoint the loop stands
    on. A commit banks only when verify is green AND adversary passes (PASS/FLAG)."""

    def _lg(self, specs):
        events = _log(specs)
        return F.fold_frontier(events)["last_checkpoint"]

    def test_none_before_any_bank(self):
        self.assertIsNone(self._lg([("seed", {}), ("propose", _PROPOSAL)]))

    def test_none_while_only_verify_open(self):
        # Committed but no verification record yet → not accepted.
        self.assertIsNone(self._lg(_AT_VERIFY))

    def test_set_after_pass_with_evidence(self):
        lg = self._lg(_AT_ADVERSARY + [
                       ("adversary", {"verdict": "PASS"})])
        self.assertEqual(lg["commit"], "abc123")

    def test_flag_also_banks(self):
        lg = self._lg(_AT_ADVERSARY + [
                       ("adversary", {"verdict": "FLAG"})])
        self.assertEqual(lg["commit"], "abc123")

    def test_reject_does_not_bank(self):
        lg = self._lg(_AT_ADVERSARY + [
                       ("adversary", {"verdict": "REJECT"})])
        self.assertIsNone(lg)

    def test_newest_of_two_cycles(self):
        cycle = lambda sha: [
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": sha}),
            ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                        "claim": {"kind": "objective", "material": 5}, "artifacts": [f"{sha}.rep"]}),
            ("adversary", {"verdict": "PASS"}),
        ]
        lg = self._lg(_TURN_ZERO + cycle("first") + cycle("second"))
        self.assertEqual(lg["commit"], "second")

    def test_neutral_bank_does_not_advance_last_checkpoint(self):
        # DECISION B (settled-text reading): an accepted NEUTRAL does not advance
        # last_checkpoint — only a green verdict marks the candidate green. The neutral
        # move still banks (propose re-opens), but "stand on green" stays at the last
        # actual verified progress. (If we later choose accept-inclusive, flip this assertion.)
        specs = _AT_APPLY + [
            ("apply", {"outcome": "committed", "commit": "greensha"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),      # banks greensha
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "neutralsha"}),
            ("verify", _NEUTRAL), ("adversary", {"verdict": "PASS"}),    # banks neutral move
        ]
        lg = self._lg(specs)
        self.assertEqual(lg["commit"], "greensha")

    def test_flagged_regression_does_not_advance_last_checkpoint(self):
        # A banked regression (neutral, negative material, adversary FLAG) is kept on HEAD but
        # the checkpoint must hold at the last verified win — the recovery-arc invariant.
        specs = _AT_APPLY + [
            ("apply", {"outcome": "committed", "commit": "greensha"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),        # banks greensha
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "regresssha"}),
            ("verify", _REGRESSED), ("adversary", {"verdict": "FLAG"}),       # kept, not banked
        ]
        lg = self._lg(specs)
        self.assertEqual(lg["commit"], "greensha")

    def test_rejected_regression_does_not_advance_last_checkpoint(self):
        # A rejected regression (dead approach / dead arc) is reverted; checkpoint holds.
        specs = _AT_APPLY + [
            ("apply", {"outcome": "committed", "commit": "greensha"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),        # banks greensha
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "regresssha"}),
            ("verify", _REGRESSED), ("adversary", {"verdict": "REJECT"}),
            ("discard", {"reverted": "regresssha"}),
        ]
        lg = self._lg(specs)
        self.assertEqual(lg["commit"], "greensha")


class TestCycleDomain(unittest.TestCase):
    """fold_frontier derives cycle_domain — the knowledge domain the in-flight cycle
    runs under. A proposal MAY name one; the roles acting on that proposal inherit it
    until the next proposal replaces it. None means the cycle has no domain."""

    def _cd(self, specs):
        events = _log(specs)
        return F.fold_frontier(events)["cycle_domain"]

    def test_none_before_any_propose(self):
        self.assertIsNone(self._cd([("seed", {})]))

    def test_none_when_proposal_names_no_domain(self):
        # A proposal that names no domain yields None, and the cycle runs without facts.
        self.assertIsNone(self._cd([("seed", {}), ("propose", _PROPOSAL)]))

    def test_set_by_proposal(self):
        self.assertEqual(self._cd(_TURN_ZERO + [("propose", _PROPOSAL_DOMAIN)]), "fortran-gpu")

    def test_inherited_across_the_cycle(self):
        # The point of the mechanism: apply/verify/adversary run under the domain their
        # proposal named, so the facts injected match the change being acted on.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"})]
        self.assertEqual(self._cd(specs), "fortran-gpu")

    def test_survives_reverify_bounce(self):
        # REVERIFY re-dispatches verify on the same candidate — same cycle, same domain.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"})]
        self.assertEqual(self._cd(specs), "fortran-gpu")

    def test_survives_discard(self):
        # A discarded candidate does not clear the domain; the next propose sets it.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _FAILED), ("discard", {"reverted": "abc123"})]
        self.assertEqual(self._cd(specs), "fortran-gpu")

    def test_next_proposal_replaces_it(self):
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),
                 ("propose", {"proposal": {"requires_confirmation": False, "intent": "advance", "domain": "cuda"}})]
        self.assertEqual(self._cd(specs), "cuda")

    def test_next_proposal_omitting_domain_clears_it(self):
        # Not sticky: a later proposal with no domain runs without domain facts rather
        # than silently inheriting the previous cycle's domain.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),
                 ("propose", _PROPOSAL)]
        self.assertIsNone(self._cd(specs))

    def test_terminal_carries_no_domain(self):
        # goal-met/no-move end the loop — no cycle, so nothing to run under.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                 ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"}),
                 ("propose", {"outcome": "goal-met"})]
        self.assertIsNone(self._cd(specs))

    def test_normalized_like_session_env_domain(self):
        specs = _TURN_ZERO + [("propose", {"proposal": {"intent": "advance", "domain": "  Fortran-GPU  "}})]
        self.assertEqual(self._cd(specs), "fortran-gpu")

    def test_explicit_none_reads_as_no_domain(self):
        # 'none' is an explicit "no domain".
        self.assertIsNone(self._cd(_TURN_ZERO + [("propose", {"proposal": {"intent": "advance", "domain": "none"}})]))

    def test_non_string_domain_ignored(self):
        # Fail-open on a malformed record: no domain rather than a crash mid-fold.
        self.assertIsNone(self._cd(_TURN_ZERO + [("propose", {"proposal": {"intent": "advance", "domain": ["cuda"]}})]))

    def test_unparseable_propose_does_not_clear_it(self):
        # An unparseable propose leaves propose_required OPEN for re-dispatch; the prior
        # cycle's domain is untouched, so the re-dispatch is not silently de-scoped.
        specs = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("propose", {})]
        self.assertEqual(self._cd(specs), "fortran-gpu")

    def test_frontier_and_checkpoint_unaffected(self):
        # cycle_domain rides fold state, not the frontier: adding a domain to a proposal
        # must not perturb the obligations or the checkpoint pointer.
        with_domain = _TURN_ZERO + [("propose", _PROPOSAL_DOMAIN), ("apply", _COMMITTED),
                       ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"})]
        without = _TURN_ZERO + [("propose", _PROPOSAL), ("apply", _COMMITTED),
                   ("verify", _VERIFIED), ("adversary", {"verdict": "PASS"})]
        self.assertEqual(folded(with_domain), folded(without))

        def checkpoint(specs):
            events = _log(specs)
            return F.fold_frontier(events)["last_checkpoint"]
        self.assertEqual(checkpoint(with_domain), checkpoint(without))


# ── close-out review + reseed ─────────────────────────────────────────────────

_BASELINE_VERIFIED = {"verdict": "verified", "evidence_level": "mechanical",
                      "claim": {"kind": "baseline", "material": 0}, "artifacts": [".nsight/artifacts/b.ncu-rep"]}
_REVIEW = {"verdict": "caution"}
_REVIEW_MSG = ("propose declared the loop done — run the close-out review of the session "
               "before stopping")
_RESEED_MSG = ("the close-out review found changes worth making — propose the next change, "
               "reading the review report (REVIEW:) alongside the checkpoint evidence")
_REFACTOR = {"proposal": {"requires_confirmation": False, "intent": "refactor"}}
_NO_MOVE = ("propose", {"outcome": "no-move"})
# The close-out measurement of origin against HEAD, as verify records it.
_E2E = ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                   "claim": {"kind": "objective", "material": 51.0}})
_E2E_MSG = ("propose declared the loop done — measure the origin (ORIGIN:) against HEAD end to "
            "end, side by side, before the session closes out")
# A terminal after an accepted advance: the measurement, then whatever follows it.
_CLOSE = [_NO_MOVE, _E2E]
# Turn zero: the baseline cycle, accepted.
_BASELINE_CYCLE = [("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED),
                   ("verify", _BASELINE_VERIFIED), ("adversary", {"verdict": "PASS"})]


def _cycle(proposal, verify=_VERIFIED, verdict="PASS", commit="c"):
    return [("propose", proposal), ("apply", {"outcome": "committed", "commit": commit}),
            ("verify", verify), ("adversary", {"verdict": verdict})]


# One accepted productive cycle on top of the baseline.
_WORK_CYCLE = _BASELINE_CYCLE + _cycle(_PROPOSAL, commit="c2")
# ...ended, reviewed, and reseeded.
_RESEEDED = _WORK_CYCLE + [*_CLOSE, ("nsight-review", _REVIEW), ("reseed", {})]


class _Folds:
    """The fold of a (role, outcome[, fields]) sequence, its open obligations, their types."""

    def _fold(self, specs):
        return F.fold_frontier(_log(specs))

    def _opens(self, specs):
        return [(o["type"], o["message"]) for o in self._fold(specs)["open"]]

    def _types(self, specs):
        return [t for t, _ in self._opens(specs)]


class TestCloseOutReview(_Folds, unittest.TestCase):
    """A terminal owes a close-out review only when productive work — an accepted cycle that is
    neither the baseline nor a declared refactor — landed since the last review. Each completed
    review licenses one reseed. Both bounds are arithmetic over the log."""

    # -- when a review is owed --------------------------------------------------

    def test_terminal_after_productive_work_measures_then_reviews(self):
        for terminal in ("goal-met", "no-move"):
            with self.subTest(terminal=terminal):
                specs = _WORK_CYCLE + [("propose", {"outcome": terminal})]
                self.assertEqual(self._opens(specs), [("verify_required", _E2E_MSG)])
                self.assertEqual(self._opens(specs + [_E2E]), [("review_required", _REVIEW_MSG)])

    def test_baseline_only_session_stops(self):
        self.assertEqual(self._opens(_BASELINE_CYCLE + [_NO_MOVE]), [])

    def test_flagged_regression_is_productive(self):
        # A FLAGged neutral (kept on HEAD, checkpoint not advanced) is still productive work.
        specs = _BASELINE_CYCLE + _cycle(_PROPOSAL, verify=_REGRESSED, verdict="FLAG") + _CLOSE
        self.assertEqual(self._types(specs), ["review_required"])

    def test_rejected_only_session_stops(self):
        specs = _BASELINE_CYCLE + _cycle(_PROPOSAL, verdict="REJECT") + [
            ("discard", {"reverted": "c"}), _NO_MOVE]
        self.assertEqual(self._opens(specs), [])

    def test_failed_verify_discarded_session_stops(self):
        specs = _BASELINE_CYCLE + [("propose", _PROPOSAL), ("apply", _COMMITTED),
                                   ("verify", _FAILED), ("discard", {}), _NO_MOVE]
        self.assertEqual(self._opens(specs), [])

    def test_refactor_only_session_stops(self):
        # Refactor never earns a review — including before the first one.
        specs = _BASELINE_CYCLE + _cycle(_REFACTOR, verify=_NEUTRAL) + [_NO_MOVE]
        self.assertEqual(self._opens(specs), [])

    def test_productive_follows_intent_not_claim_kind(self):
        # An advance whose verify called its claim a baseline is still productive work.
        specs = _BASELINE_CYCLE + _cycle(_PROPOSAL, verify=_BASELINE_VERIFIED) + _CLOSE
        self.assertEqual(self._types(specs), ["review_required"])

    def test_proposal_without_intent_is_an_advance(self):
        # A log written before intents existed: its proposals fold as advances.
        self.assertEqual(self._fold(_BASELINE_CYCLE + [("propose", _PROPOSAL)])["cycle_intent"],
                         "advance")
        specs = _BASELINE_CYCLE + _cycle(_PROPOSAL) + _CLOSE
        self.assertEqual(self._types(specs), ["review_required"])

    def test_refactor_reverify_keeps_its_intent(self):
        # A REVERIFY re-dispatch belongs to the same cycle; the refactor intent must survive it.
        specs = _BASELINE_CYCLE + [
            ("propose", _REFACTOR), ("apply", _COMMITTED), ("verify", _NEUTRAL),
            ("adversary", {"verdict": "REVERIFY"}), ("verify", _NEUTRAL),
            ("adversary", {"verdict": "PASS"}), _NO_MOVE]
        self.assertEqual(self._opens(specs), [])

    # -- the review itself -------------------------------------------------------

    def test_review_known_verdict_closes_and_opens_nothing(self):
        for verdict in ("accept", "caution", "reject"):
            with self.subTest(verdict=verdict):
                specs = _WORK_CYCLE + [*_CLOSE, ("nsight-review", {"verdict": verdict})]
                self.assertEqual(self._opens(specs), [])

    def test_review_unknown_verdict_stays_open(self):
        for out in ({"verdict": "UNKNOWN"}, {}, {"verdict": "PASS"}):
            with self.subTest(outcome=out):
                self.assertEqual(self._types(_WORK_CYCLE + [*_CLOSE, ("nsight-review", out)]),
                                 ["review_required"])

    def test_terminal_after_review_with_no_new_work_stops(self):
        self.assertEqual(self._opens(_WORK_CYCLE + [*_CLOSE, ("nsight-review", _REVIEW),
                                                    ("propose", {"outcome": "goal-met"})]), [])

    def test_review_with_no_open_obligation_does_not_count(self):
        # A stray review event (nothing owed) neither resets the work counter nor licenses a
        # reseed; the real terminal still owes its review.
        specs = _WORK_CYCLE + [("nsight-review", _REVIEW), ("reseed", {})] + _CLOSE
        self.assertEqual(self._types(specs), ["review_required"])

    # -- reseed ------------------------------------------------------------------

    def test_reseed_after_review_opens_propose(self):
        self.assertEqual(self._opens(_RESEEDED), [("propose_required", _RESEED_MSG)])

    def test_reseed_before_review_is_inert(self):
        self.assertEqual(self._opens(_WORK_CYCLE + [*_CLOSE, ("reseed", {})]),
                         [("review_required", _REVIEW_MSG)])
        self.assertEqual(self._types([("seed", {}), ("reseed", {})]), ["propose_required"])

    def test_second_reseed_for_one_review_is_inert(self):
        self.assertEqual(self._opens(_RESEEDED + [_NO_MOVE, ("reseed", {})]), [])

    # -- the loop the bound exists for ------------------------------------------

    def test_refactor_after_reseed_then_terminal_stops(self):
        # review → refactor → refactor done: no second review.
        specs = _RESEEDED + _cycle(_REFACTOR, verify=_NEUTRAL, commit="c3") \
            + _cycle(_REFACTOR, verify=_VERIFIED, commit="c4") + [_NO_MOVE]
        # HEAD moved since the last measurement, so it is measured again — and then no review.
        self.assertEqual(self._types(specs), ["verify_required"])
        specs += [_E2E]
        folded = self._fold(specs)
        self.assertEqual(folded["open"], [])
        # A refactor that measured `verified` still advances the checkpoint; it just earns no review.
        self.assertEqual(folded["last_checkpoint"]["commit"], "c4")

    def test_productive_work_after_reseed_earns_another_review(self):
        # review → refactor → productive cycle → review → reseed → refactor → stop.
        specs = _RESEEDED + _cycle(_REFACTOR, verify=_NEUTRAL, commit="c3") \
            + _cycle(_PROPOSAL, commit="c4") + _CLOSE
        self.assertEqual(self._opens(specs), [("review_required", _REVIEW_MSG)])
        specs += [("nsight-review", _REVIEW), ("reseed", {})]
        self.assertEqual(self._types(specs), ["propose_required"])
        specs += _cycle(_REFACTOR, verify=_NEUTRAL, commit="c5") + _CLOSE
        self.assertEqual(self._opens(specs), [])

    def test_productive_work_after_review_without_reseed_earns_another_review(self):
        # Defensive: a review with no reseed that is followed by work (e.g. operator steering)
        # still gets its own review.
        specs = _WORK_CYCLE + [*_CLOSE, ("nsight-review", _REVIEW)] + [("seed", {})] \
            + _cycle(_PROPOSAL, commit="c3") + _CLOSE
        self.assertEqual(self._types(specs), ["review_required"])

    # -- liveness, pointers, and invariants ---------------------------------------

    def test_dispatch_flips_review_running_and_unparseable_resets(self):
        base = _WORK_CYCLE + [*_CLOSE, ("dispatch", {"of": "nsight-review"}, {"agent_id": "r1"})]
        ob = self._fold(base)["open"][0]
        self.assertEqual((ob["type"], ob["state"], ob["agent_id"]), ("review_required", "running", "r1"))
        ob = self._fold(base + [("nsight-review", {"verdict": "UNKNOWN"})])["open"][0]
        self.assertEqual((ob["type"], ob["state"], ob["agent_id"]), ("review_required", "pending", None))

    def test_review_report_points_at_latest_review(self):
        first = _WORK_CYCLE + [*_CLOSE, ("nsight-review", _REVIEW, {"summary_pointer": "s/0011-nsight-review.md"})]
        self.assertEqual(self._fold(first)["review_report"], "s/0011-nsight-review.md")
        second = first + [("reseed", {})] + _cycle(_PROPOSAL, commit="c3") + [
            *_CLOSE, ("nsight-review", _REVIEW, {"summary_pointer": "s/0018-nsight-review.md"})]
        self.assertEqual(self._fold(second)["review_report"], "s/0018-nsight-review.md")
        # Before any review, and on an unresolved review, there is no pointer.
        self.assertIsNone(self._fold(_WORK_CYCLE)["review_report"])
        self.assertIsNone(self._fold(_WORK_CYCLE + [
            _NO_MOVE, ("nsight-review", {"verdict": "UNKNOWN"}, {"summary_pointer": "s/x.md"})
        ])["review_report"])

    def test_cycle_intent_carried_until_next_propose(self):
        self.assertEqual(self._fold(_BASELINE_CYCLE + [("propose", _REFACTOR), ("apply", _COMMITTED)])
                         ["cycle_intent"], "refactor")
        self.assertEqual(self._fold(_BASELINE_CYCLE + _cycle(_REFACTOR)
                                    + [("propose", _PROPOSAL)])["cycle_intent"], "advance")
        # An unparseable propose belongs to the cycle already in flight.
        self.assertEqual(self._fold(_BASELINE_CYCLE + [("propose", _REFACTOR), ("propose", {})])
                         ["cycle_intent"], "refactor")
        self.assertIsNone(self._fold(_BASELINE_CYCLE + _cycle(_REFACTOR) + [_NO_MOVE])["cycle_intent"])

    def test_kept_lists_what_head_carries_above_the_floor(self):
        # A banked regression and a lateral refactor stay above the floor until a verified win.
        regressed = _BASELINE_CYCLE + _cycle(_PROPOSAL, verify=_REGRESSED, verdict="FLAG", commit="r1")
        f = self._fold(regressed + _cycle(_REFACTOR, verify=_NEUTRAL, commit="k1"))
        self.assertEqual(f["last_checkpoint"]["commit"], "abc123")
        self.assertEqual(f["kept"], [
            {"commit": "r1", "intent": "advance", "material": -1.5},
            {"commit": "k1", "intent": "refactor", "material": 0}])
        self.assertIn("r1  intent=advance  material=-1.5", F.format_kept(f))
        f = self._fold(regressed + _cycle(_PROPOSAL, commit="w1"))
        self.assertEqual(f["last_checkpoint"]["commit"], "w1")
        self.assertEqual(f["kept"], [])
        self.assertEqual(F.format_kept(f), "")

    def test_kept_survives_a_discard(self):
        regressed = _BASELINE_CYCLE + _cycle(_PROPOSAL, verify=_REGRESSED, verdict="FLAG", commit="r1")
        f = self._fold(regressed + _cycle(_PROPOSAL, verdict="REJECT", commit="x") + [("discard", {})])
        self.assertEqual([k["commit"] for k in f["kept"]], ["r1"])

    _HARDEN = {"proposal": {"requires_confirmation": False, "intent": "harden"}}
    _COVERAGE = {"verdict": "verified", "evidence_level": "mechanical",
                 "claim": {"kind": "coverage", "material": 0}, "artifacts": []}

    def _harden(self, *tail):
        return self._fold(_BASELINE_CYCLE + [
            ("propose", self._HARDEN), ("apply", {"outcome": "committed", "commit": "h1"}),
            ("verify", self._COVERAGE)] + list(tail))

    def test_harden_pass_is_kept_never_the_floor(self):
        f = self._harden(("adversary", {"verdict": "PASS"}))
        self.assertEqual([o["type"] for o in f["open"]], ["propose_required"])
        self.assertEqual(f["last_checkpoint"]["commit"], "abc123")
        self.assertEqual(f["kept"], [{"commit": "h1", "intent": "harden", "material": 0}])
        self.assertFalse(f["productive_since_review"])

    def test_harden_flag_is_held_for_the_operator(self):
        f = self._harden(("adversary", {"verdict": "FLAG"}))
        self.assertEqual([o["type"] for o in f["open"]], ["confirm_required"])
        self.assertIn("clean PASS", f["open"][0]["message"])
        self.assertEqual(f["kept"], [])

    def test_operator_keeps_or_discards_a_held_harden(self):
        f = self._harden(("adversary", {"verdict": "FLAG"}), ("confirm", {"opens": "propose_required"}))
        self.assertEqual([o["type"] for o in f["open"]], ["propose_required"])
        self.assertEqual([k["commit"] for k in f["kept"]], ["h1"])
        f = self._harden(("adversary", {"verdict": "FLAG"}), ("confirm", {"opens": "discard_required"}),
                         ("discard", {}))
        self.assertEqual([o["type"] for o in f["open"]], ["propose_required"])
        self.assertEqual(f["kept"], [])

    def test_held_harden_never_reaches_the_floor_through_a_later_cycle(self):
        # The operator redirects a held harden elsewhere; a later confirmed advance's keep
        # must not accept the stale harden candidate.
        f = self._harden(("adversary", {"verdict": "FLAG"}), ("confirm", {"opens": "apply_required"}),
                         ("apply", {"outcome": "reset"}),
                         ("propose", {"proposal": {"requires_confirmation": True, "intent": "advance"}}),
                         ("confirm", {"opens": "propose_required"}))
        self.assertEqual(f["last_checkpoint"]["commit"], "abc123")
        self.assertEqual(f["kept"], [])
        self.assertFalse(f["productive_since_review"])

    def test_an_escalated_keep_is_listed_above_the_floor(self):
        f = self._fold(_BASELINE_CYCLE + [
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "e1"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "REVERIFY"}),
            ("confirm", {"opens": "propose_required"})])
        self.assertEqual(f["last_checkpoint"]["commit"], "abc123")
        self.assertEqual([k["commit"] for k in f["kept"]], ["e1"])

    def test_a_red_baseline_reverified_after_the_operator_fix_is_the_origin(self):
        # The gate failed for an environment reason; the operator fixed it on the host and
        # had the same baseline verified again.
        f = self._fold([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED),
                        ("verify", _FAILED_BASE), ("confirm", {"opens": "verify_required"}),
                        ("verify", _VERIFIED_BASELINE), ("adversary", {"verdict": "PASS"})])
        self.assertEqual(f["last_checkpoint"]["commit"], "abc123")
        self.assertEqual(f["origin"]["commit"], "abc123")

    def test_a_red_baseline_fix_first_keeps_nothing(self):
        f = self._fold([("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED),
                        ("verify", _FAILED_BASE), ("confirm", {"opens": "propose_required"})])
        self.assertEqual(f["kept"], [])

    def test_advance_flag_still_accepts(self):
        f = self._fold(_BASELINE_CYCLE + _cycle(_PROPOSAL, verdict="FLAG", commit="a1"))
        self.assertEqual(f["last_checkpoint"]["commit"], "a1")

    def test_checkpoint_and_domain_unchanged_by_closeout_events(self):
        pre = _WORK_CYCLE + [_NO_MOVE]
        a, b = self._fold(pre), self._fold(pre + [("nsight-review", _REVIEW), ("reseed", {})])
        self.assertEqual(a["last_checkpoint"], b["last_checkpoint"])
        self.assertEqual(a["cycle_domain"], b["cycle_domain"])
        self.assertIsNone(b["cycle_domain"])

    def test_review_verdict_in_trace_header(self):
        events = _lead(_WORK_CYCLE + _CLOSE) + [
            event("nsight-review", _REVIEW, summary=["    verdict: caution"])]
        out = F.render_trace(events)
        self.assertIn("— nsight-review  Verdict: caution", out)
        self.assertIn("\n    verdict: caution", out)


class TestMalformedEvents(unittest.TestCase):
    """The agent can write the event log: a line of the wrong shape never stops the fold that
    every hook runs. It is left out (not an object) or folds as inert, from the state before it."""

    def write(self, lines):
        d = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        (d / "e.jsonl").write_text("".join(line + "\n" for line in lines))
        return F.read_events(d, "e.jsonl")

    def test_the_schema_names_what_an_event_is(self):
        ok = L.new_event({"verdict": "PASS"}, ["    PASS"], role="adversary", agent_id="a1")
        self.assertIsNone(F.event_problem(ok))
        self.assertEqual(sorted(ok), ["agent_id", "id", "outcome", "role", "summary", "ts"])
        for bad, why in (({k: v for k, v in ok.items() if k != "role"}, "role: Field required"),
                         (dict(ok, role=""), "role: String should have at least 1"),
                         (dict(ok, outcome=None), "outcome: Input should be a valid dictionary"),
                         (dict(ok, summary="x"), "summary: Input should be a valid list"),
                         (dict(ok, summary=[1]), "summary.0: Input should be a valid string"),
                         (dict(ok, agent_id=""), "agent_id: String should have at least 1"),
                         ({k: v for k, v in ok.items() if k != "id"}, "id: Field required"),
                         (dict(ok, ts="t"), "ts: String should match pattern"),
                         (dict(ok, extra=1), "extra: Extra inputs are not permitted"),
                         (5, "not a JSON object")):
            with self.subTest(why=why):
                self.assertIn(why, F.event_problem(bad))
        with self.assertRaises(ValueError):
            L.new_event({}, [], role="")

    def test_a_writer_cannot_append_what_is_not_an_event(self):
        d = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        with self.assertRaises(ValueError):
            L.append_event(d, {"role": "seed", "outcome": None})
        self.assertFalse((d / ".nsight" / "events.jsonl").exists())
        L.append_event(d, L.new_event({}, [], role="seed"))
        self.assertEqual(len(F.read_events(d)), 1)

    def test_a_symlinked_log_reads_as_no_events(self):
        d = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        (d / ".nsight").mkdir()
        (d / "elsewhere").write_text(json.dumps(L.new_event({}, [], role="seed")) + "\n")
        (d / ".nsight" / "events.jsonl").symlink_to(d / "elsewhere")
        self.assertEqual(F.read_events(d), [])
        (d / ".nsight" / "events.jsonl").unlink()
        (d / "elsewhere").rename(d / ".nsight" / "events.jsonl")
        self.assertEqual(len(F.read_events(d)), 1)

    def test_a_writer_never_appends_through_a_symlink(self):
        d = Path(self.enterContext(__import__("tempfile").TemporaryDirectory()))
        (d / ".nsight").mkdir()
        (d / "elsewhere").write_text("")
        (d / ".nsight" / "events.jsonl").symlink_to(d / "elsewhere")
        with self.assertRaises(Exception):
            L.append_event(d, L.new_event({}, [], role="seed"))
        self.assertEqual((d / "elsewhere").read_text(), "")

    def test_a_non_string_agent_id_is_no_agent(self):
        seed = L.new_event({}, [], role="seed")
        for agent in (["a1"], {"a": 1}, 5):
            with self.subTest(agent=agent):
                dispatch = dict(L.new_event({"of": "propose"}, [], role="dispatch"),
                                agent_id=agent)
                # The line rule drops it as no event; folded directly, it names no agent.
                self.assertEqual(len(self.write([json.dumps(seed), json.dumps(dispatch)])), 1)
                self.assertEqual([(o["type"], o["state"], o["agent_id"])
                                  for o in F.fold_frontier([seed, dispatch])["open"]],
                                 [("propose_required", "running", None)])

    def test_a_line_that_is_no_event_object_is_left_out(self):
        good = json.dumps(L.new_event({}, [], role="seed"))
        events = self.write(["5", "[1]", '"text"', json.dumps({"role": "verify", "outcome": None}),
                             "{truncated", good])
        self.assertEqual(events, [json.loads(good)])

    def test_an_event_with_fields_of_the_wrong_shape_never_stops_the_fold(self):
        spec = [("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED)]
        for bad in ({"verdict": "verified", "claim": None}, {"verdict": "verified", "claim": [1]},
                    {"verdict": ["verified"]}, {"verdict": "verified", "artifacts": 5}):
            with self.subTest(bad=bad):
                events = [_ev(i, role, out) for i, (role, out) in
                          enumerate(spec + [("verify", bad), ("verify", _VERIFIED_BASELINE)])]
                data = F.fold_frontier(events)  # no exception
                self.assertIn("adversary_required", [o["type"] for o in data["open"]])
        # A claim that is no object is the shape that stopped it: it folds as inert.
        events = [_ev(i, role, out) for i, (role, out) in
                  enumerate(spec + [("verify", {"verdict": "verified", "claim": None})])]
        data = F.fold_frontier(events)
        self.assertIn(_id(3), data["ignored"])
        self.assertEqual([o["type"] for o in data["open"]], ["verify_required"])


    def test_an_inert_event_leaves_the_state_exactly_as_before_it(self):
        # A transition that raises part-way, after it changed the ledger, the candidate or the
        # obligations, is rolled back whole: the fold equals the fold without the event, except
        # that the event is listed in `ignored`.
        finding = {"type": "coverage", "text": "no case has open boundaries", "witness": "w"}
        spec = [("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", _COMMITTED),
                ("verify", _VERIFIED_BASELINE), ("adversary", {"verdict": "PASS", "findings": [finding]}),
                ("propose", {"proposal": {"requires_confirmation": False, "intent": "advance", "closes": ["F-1"]}}),
                ("apply", {"outcome": "committed", "commit": "c2"}), ("dispatch", {"of": "verify"}),
                ("verify", _VERIFIED)]
        for bad in ({"verdict": "PASS", "findings": [finding, {"cite": ["F-1"]}]},
                    {"verdict": "PASS", "findings": [{"cite": "F-1"}, {"cite": [1]}]}):
            with self.subTest(bad=bad):
                events = [_ev(i, role, out) for i, (role, out) in enumerate(spec)]
                without = F.fold_frontier(events)
                with_bad = F.fold_frontier(events + [_ev(len(spec), "adversary", bad)])
                self.assertEqual(list(with_bad.pop("ignored")), [_id(len(spec))])
                with_bad["event_cycles"].pop(_id(len(spec)))
                without.pop("ignored")
                self.assertEqual(with_bad, without)
                self.assertEqual(without["findings"]["F-1"]["cited"], [])


class TestStaleStops(unittest.TestCase):
    """A role Stop drains only a live obligation. A resumed worker's second Stop, a Stop with
    nothing left to drain, and a Stop from an agent that does not own the RUNNING obligation
    are inert — listed in 'ignored', with no effect on the frontier or the checkpoint."""

    def _fold(self, events):
        return F.fold_frontier(events)

    def _open(self, events):
        return [(o["type"], o["state"]) for o in self._fold(events)["open"]]

    def _verifying(self, agent="v1"):
        return _lead(_AT_APPLY) + [_ev(0, "apply", _COMMITTED),
                                   _ev(1, "dispatch", {"of": "verify"}, agent_id=agent)]

    def test_resumed_worker_second_stop_is_ignored(self):
        evs = self._verifying() + [
            _ev(2, "verify", _VERIFIED, agent_id="v1"),
            _ev(3, "dispatch", {"of": "verify"}, agent_id="v1"),   # resumed: SubagentStart again
            _ev(4, "verify", _VERIFIED, agent_id="v1"),
        ]
        self.assertEqual(self._open(evs), [("adversary_required", "pending")])
        self.assertEqual(list(self._fold(evs)["ignored"]), [_id(4)])

    def test_resumed_apply_does_not_reopen_verify(self):
        # The e2f0a2e7e shape: apply commits, verify runs, then the apply worker is resumed
        # and re-reports the same commit.
        evs = [_ev(0, "seed", {}), _ev(1, "propose", _PROPOSAL),
               _ev(2, "dispatch", {"of": "apply"}, agent_id="a1"),
               _ev(3, "apply", _COMMITTED, agent_id="a1"),
               _ev(4, "dispatch", {"of": "verify"}, agent_id="v1"),
               _ev(5, "dispatch", {"of": "apply"}, agent_id="a1"),
               _ev(6, "apply", _COMMITTED, agent_id="a1")]
        self.assertEqual(self._open(evs), [("verify_required", "running")])

    def test_stop_with_nothing_left_to_drain_is_ignored(self):
        # Stops from agents no dispatch names: the type-only guard holds.
        evs = _lead(_AT_APPLY) + [_ev(0, "apply", _COMMITTED), _ev(1, "verify", _VERIFIED),
                                  _ev(2, "verify", _VERIFIED)]
        self.assertEqual(self._open(evs), [("adversary_required", "pending")])
        self.assertEqual(list(self._fold(evs)["ignored"]), [_id(2)])

    def test_stop_from_a_non_owner_is_ignored(self):
        # zz was dispatched (and lost the race to v1's later dispatch); its Stop does not
        # drain the obligation v1 now owns.
        evs = _lead(_AT_APPLY) + [
               _ev(0, "apply", _COMMITTED), _ev(1, "dispatch", {"of": "verify"}, agent_id="zz"),
               _ev(2, "dispatch", {"of": "verify"}, agent_id="v1"),
               _ev(3, "verify", _VERIFIED, agent_id="zz")]
        self.assertEqual(self._open(evs), [("verify_required", "running")])
        # Its result is dropped, and the trace says so.
        self.assertIn("running under another agent (v1)", self._fold(evs)["ignored"][_id(3)])
        self.assertIn("(ignored: its verify_required is running under another agent (v1)",
                      F.render_trace(evs))

    def test_a_stop_of_a_type_never_opened_in_a_seeded_log_is_inert(self):
        evs = [_ev(0, "seed", {}), _ev(1, "verify", _VERIFIED, agent_id="v1")]
        folded = self._fold(evs)
        self.assertEqual(self._open(evs), [("propose_required", "pending")])
        self.assertEqual(folded["ignored"], {_id(1): "a stray stop: no verify_required is open"})
        self.assertIsNone(folded["last_checkpoint"])

    def test_the_trace_names_why_each_event_was_ignored(self):
        evs = self._verifying() + [
            _ev(2, "verify", {"verdict": "verified", "claim": None}, agent_id="v1"),
            _ev(3, "verify", _VERIFIED, agent_id="v1"),
            _ev(4, "verify", _VERIFIED, agent_id="v1")]
        trace = F.render_trace(evs)
        self.assertIn("verify  (ignored: its fields have the wrong shape)", trace)
        self.assertIn("verify  (ignored: a repeated stop: its agent already drained an "
                      "obligation)", trace)

    def test_stop_from_an_agent_never_dispatched_drains(self):
        # An agent_id the log never saw dispatched (e.g. a payload id that does not match the
        # SubagentStart id) falls back to the type-only guard rather than wedging the loop.
        evs = self._verifying("v1") + [_ev(2, "verify", _VERIFIED, agent_id="other-format")]
        self.assertEqual(self._open(evs), [("adversary_required", "pending")])
        # ...and its own repeat is still recognised.
        evs += [_ev(3, "verify", _VERIFIED, agent_id="other-format")]
        self.assertEqual(list(self._fold(evs)["ignored"]), [_id(3)])

    def test_unparseable_then_resumed_stop_drains(self):
        # An unparseable Stop does not count as having drained: the same worker, resumed
        # and finishing properly, still delivers.
        evs = self._verifying() + [
            _ev(2, "verify", {"verdict": "unresolved"}, agent_id="v1"),
            _ev(3, "dispatch", {"of": "verify"}, agent_id="v1"),
            _ev(4, "verify", _VERIFIED, agent_id="v1"),
        ]
        self.assertEqual(self._open(evs), [("adversary_required", "pending")])
        self.assertEqual(list(self._fold(evs)["ignored"]), [])

    def test_ignored_stop_cannot_promote_a_checkpoint(self):
        # A stray adversary PASS after the candidate was already accepted changes nothing.
        cyc = _lead(_AT_APPLY) + [_ev(0, "apply", _COMMITTED), _ev(1, "verify", _VERIFIED),
                                  _ev(2, "adversary", {"verdict": "PASS"})]
        late = cyc + [_ev(3, "propose", _PROPOSAL),
                      _ev(4, "apply", {"outcome": "committed", "commit": "def456"}),
                      _ev(5, "adversary", {"verdict": "PASS"})]
        self.assertEqual(self._fold(late)["last_checkpoint"]["commit"], "abc123")
        self.assertEqual(list(self._fold(late)["ignored"]), [_id(5)])


class TestRequeue(unittest.TestCase):
    """A worker that ends without a Stop (API error, process exit) leaves its obligation
    RUNNING; a requeue for that agent resets it to pending."""

    def _open(self, events):
        return [(o["type"], o["state"], o["agent_id"]) for o in F.fold_frontier(events)["open"]]

    _RUNNING = _lead(_AT_APPLY) + [_ev(0, "apply", _COMMITTED),
                                   _ev(1, "dispatch", {"of": "verify"}, agent_id="v1")]

    def test_requeue_resets_the_owner(self):
        self.assertEqual(self._open(self._RUNNING + [_ev(2, "requeue", {}, agent_id="v1")]),
                         [("verify_required", "pending", None)])

    def test_requeue_for_another_agent_is_inert(self):
        self.assertEqual(self._open(self._RUNNING + [_ev(2, "requeue", {}, agent_id="zz")]),
                         [("verify_required", "running", "v1")])

    def test_requeued_worker_resumed_still_delivers(self):
        # Resumed with SendMessage after a requeue, the same agent returns its record.
        evs = self._RUNNING + [_ev(2, "requeue", {}, agent_id="v1"),
                               _ev(3, "dispatch", {"of": "verify"}, agent_id="v1"),
                               _ev(4, "verify", _VERIFIED, agent_id="v1")]
        self.assertEqual([t for t, _, _ in self._open(evs)], ["adversary_required"])

    def test_requeued_then_redispatched_fresh(self):
        evs = self._RUNNING + [_ev(2, "requeue", {}, agent_id="v1"),
                               _ev(3, "dispatch", {"of": "verify"}, agent_id="v2"),
                               _ev(4, "verify", _VERIFIED, agent_id="v2")]
        self.assertEqual([t for t, _, _ in self._open(evs)], ["adversary_required"])


class TestKilled(unittest.TestCase):
    """The operator stopped a worker: its obligation closes and confirm_required opens, so the
    orchestrator asks the operator what follows. A confirm then carries out the answer."""

    _RUNNING = _lead(_AT_APPLY) + [_ev(0, "apply", _COMMITTED),
                                   _ev(1, "dispatch", {"of": "verify"}, agent_id="v1")]

    def _fold(self, evs):
        return F.fold_frontier(evs)

    def _types(self, evs):
        return [o["type"] for o in self._fold(evs)["open"]]

    def test_killed_hands_the_step_to_the_operator(self):
        f = self._fold(self._RUNNING + [_ev(2, "killed", {}, agent_id="v1")])
        self.assertEqual([o["type"] for o in f["open"]], ["confirm_required"])
        msg = f["open"][0]["message"]
        self.assertIn("operator stopped verify (agent v1)", msg)
        self.assertIn("--opens verify_required", msg)

    def test_killed_for_another_agent_is_inert(self):
        self.assertEqual(self._types(self._RUNNING + [_ev(2, "killed", {}, agent_id="zz")]),
                         ["verify_required"])

    def test_redo_after_kill(self):
        evs = self._RUNNING + [_ev(2, "killed", {}, agent_id="v1"),
                               _ev(3, "confirm", {"opens": "verify_required"}),
                               _ev(4, "dispatch", {"of": "verify"}, agent_id="v2"),
                               _ev(5, "verify", _VERIFIED, agent_id="v2")]
        self.assertEqual(self._types(evs), ["adversary_required"])

    def test_redirect_after_kill(self):
        # The operator stops an apply and sends the loop back to propose.
        evs = [_ev(0, "seed", {}), _ev(1, "propose", _PROPOSAL),
               _ev(2, "dispatch", {"of": "apply"}, agent_id="a1"),
               _ev(3, "killed", {}, agent_id="a1"),
               _ev(4, "confirm", {"opens": "propose_required"}),
               _ev(5, "dispatch", {"of": "propose"}, agent_id="p2"),
               _ev(6, "propose", _PROPOSAL, agent_id="p2")]
        self.assertEqual(self._types(evs), ["apply_required"])

    def test_a_baseline_kept_unverified_is_the_origin_not_the_floor(self):
        evs = [_ev(0, "seed", {}), _ev(1, "propose", _PROPOSAL_BASE), _ev(2, "apply", _COMMITTED),
               _ev(3, "dispatch", {"of": "verify"}, agent_id="v1"),
               _ev(4, "killed", {}, agent_id="v1"),
               _ev(5, "confirm", {"opens": "propose_required"}),
               _ev(6, "propose", _PROPOSAL), _ev(7, "apply", {"outcome": "committed", "commit": "c1"}),
               _ev(8, "verify", _VERIFIED), _ev(9, "adversary", {"verdict": "PASS"})]
        f = self._fold(evs[:6])
        self.assertEqual(f["origin"], {"commit": "abc123"})
        self.assertIsNone(f["last_checkpoint"])
        f = self._fold(evs)
        self.assertEqual(f["origin"]["commit"], "abc123")
        self.assertEqual(f["last_checkpoint"]["commit"], "c1")

    def test_stopped_worker_reporting_late_is_ignored(self):
        # Resumed after the kill and redirected elsewhere, the old worker's Stop drains nothing.
        evs = self._RUNNING + [_ev(2, "killed", {}, agent_id="v1"),
                               _ev(3, "confirm", {"opens": "propose_required"}),
                               _ev(4, "verify", _VERIFIED, agent_id="v1")]
        f = self._fold(evs)
        self.assertEqual([o["type"] for o in f["open"]], ["propose_required"])
        self.assertEqual(list(f["ignored"]), [_id(4)])

    def test_every_subagent_obligation_can_be_redone(self):
        self.assertEqual(set(F.ROLE_OBLIGATION.values()) - set(F.CONFIRM_TARGETS), set())


class TestCloseOutMeasurement(_Folds, unittest.TestCase):
    """At a terminal, a session that accepted an advance has verify measure the origin against
    HEAD end to end, once per HEAD, before its close-out review."""

    _HARDEN = {"proposal": {"requires_confirmation": False, "intent": "harden"}}

    def test_no_advance_no_measurement(self):
        for specs in (_BASELINE_CYCLE + [_NO_MOVE],
                      _BASELINE_CYCLE + _cycle(_REFACTOR, verify=_NEUTRAL) + [_NO_MOVE],
                      _BASELINE_CYCLE + _cycle(self._HARDEN, verify=_NEUTRAL) + [_NO_MOVE],
                      _BASELINE_CYCLE + _cycle(_PROPOSAL, verdict="REJECT")
                      + [("discard", {}), _NO_MOVE]):
            with self.subTest(n=len(specs)):
                self.assertEqual(self._opens(specs), [])

    def test_measurement_runs_under_the_closeout_intent(self):
        f = self._fold(_WORK_CYCLE + [_NO_MOVE])
        self.assertEqual((f["cycle_intent"], f["cycle_domain"]), ("e2e", None))
        self.assertEqual(f["origin"]["commit"], "abc123")

    def test_measurement_moves_no_checkpoint_and_accepts_nothing(self):
        before = self._fold(_WORK_CYCLE)
        after = self._fold(_WORK_CYCLE + _CLOSE)
        self.assertEqual(after["last_checkpoint"], before["last_checkpoint"])
        self.assertEqual(after["kept"], before["kept"])

    def test_failed_head_goes_to_the_operator(self):
        f = self._fold(_WORK_CYCLE + [_NO_MOVE, ("verify", _FAILED)])
        self.assertEqual([o["type"] for o in f["open"]], ["confirm_required"])
        self.assertEqual(f["last_checkpoint"]["commit"], "c2")

    def test_operator_answers_to_a_failed_head(self):
        failed = _WORK_CYCLE + [_NO_MOVE, ("verify", _FAILED)]
        # Measure again: still the close-out measurement, then the review.
        again = failed + [("confirm", {"opens": "verify_required"})]
        self.assertEqual(self._fold(again)["cycle_intent"], "e2e")
        self.assertEqual(self._types(again + [_E2E]), ["review_required"])
        # Review anyway, or propose a fix.
        self.assertEqual(self._types(failed + [("confirm", {"opens": "review_required"})]),
                         ["review_required"])
        fix = failed + [("confirm", {"opens": "propose_required"})]
        self.assertEqual(self._types(fix), ["propose_required"])
        self.assertEqual(self._fold(fix)["kept"], [])

    def test_a_confirm_with_no_opens_after_a_failed_head_opens_no_apply(self):
        failed = _WORK_CYCLE + [_NO_MOVE, ("verify", _FAILED)]
        self.assertEqual(self._types(failed + [("confirm", {})]), ["confirm_required"])

    def test_unparseable_measurement_stays_open(self):
        self.assertEqual(self._types(_WORK_CYCLE + [_NO_MOVE, ("verify", {"verdict": "unresolved"})]),
                         ["verify_required"])

    def test_report_pointer_kept(self):
        f = self._fold(_WORK_CYCLE + [_NO_MOVE, ("verify", _E2E[1], {"summary_pointer": "s/0012-verify.md"})])
        self.assertEqual(f["e2e_report"], "s/0012-verify.md")

    def test_unchanged_head_is_not_measured_twice(self):
        # Reviewed and reseeded, then the reseed's proposal was rejected: HEAD is what was
        # measured, so the terminal goes straight to its outcome (no review owed either).
        specs = _RESEEDED + _cycle(_PROPOSAL, verdict="REJECT", commit="c3") + [("discard", {}), _NO_MOVE]
        self.assertEqual(self._opens(specs), [])

    def test_head_moved_by_a_refactor_is_measured_again(self):
        specs = _RESEEDED + _cycle(_REFACTOR, verify=_NEUTRAL, commit="c3") + [_NO_MOVE]
        self.assertEqual(self._opens(specs), [("verify_required", _E2E_MSG)])


class TestCycleNumbers(_Folds, unittest.TestCase):
    """Every event carries the cycle it belongs to: 0 is the baseline, each later recorded
    proposal opens the next, and so does the terminal that opens the close-out measurement.
    The event that opens a cycle belongs to it."""

    def _cycles(self, specs):
        f = self._fold(specs)
        return [f["event_cycles"][_id(i)] for i in range(len(specs))]

    def test_numbering(self):
        specs = _WORK_CYCLE + [_NO_MOVE, _E2E]
        self.assertEqual(self._cycles(specs), [0] * 5 + [1] * 4 + [2, 2])

    def test_unrecorded_proposal_opens_no_cycle(self):
        specs = _BASELINE_CYCLE + [("propose", {}), ("propose", _PROPOSAL)]
        self.assertEqual(self._cycles(specs)[-2:], [0, 1])

    def test_ignored_and_unfolded_events_keep_their_cycle(self):
        specs = _WORK_CYCLE + [("apply", _COMMITTED), ("note", {})]
        self.assertEqual(self._cycles(specs)[-2:], [1, 1])

    def test_cycle_no_is_the_cycle_in_flight(self):
        self.assertEqual(self._fold(_WORK_CYCLE)["cycle_no"], 1)


class TestLongSessionReplay(unittest.TestCase):
    """A long session's event log (495 events, 38 checkpoints) with every case the stale-stop
    guard and requeue handle: resumed workers re-reporting, workers ending without a Stop, and
    an operator-directed re-verify. Its dispatches name agents and its Stops do not, so each Stop
    takes the no-agent path of stop_target."""

    @classmethod
    def setUpClass(cls):
        cls.events = F.read_events(REPO_ROOT / "tests/fixtures", "long-session-events.jsonl")
        # One fold of the whole log, observing the state after each transition: the state
        # changes only in a transition, so these are the states of every prefix of the log.
        cls.states = []

        def observed(fn):
            def transition(data, outcome):
                fn(data, outcome)
                cp = data["last_checkpoint"]
                cls.states.append((outcome.get("_event_id"), [o["type"] for o in data["open"]],
                                   cp["commit"] if cp else None))
            return transition
        with mock.patch.dict(F.TRANSITIONS, {r: observed(fn) for r, fn in F.TRANSITIONS.items()}):
            F.fold_frontier(cls.events)

    def _upto(self, ts):
        return F.fold_frontier([e for e in self.events if e["ts"] <= ts])

    def test_never_two_open_obligations_of_one_type(self):
        for event_id, types, _ in self.states:
            self.assertEqual(len(types), len(set(types)), event_id)

    def test_operator_directed_reverify_leaves_no_stale_confirm(self):
        # The operator directs a third verify of 825e6f01d; after its FLAG the frontier holds
        # only the next propose, with no confirm_required left behind.
        self.assertEqual([o["type"] for o in self._upto("2026-10-07T17:37:50Z")["open"]],
                         ["propose_required"])

    def test_checkpoints_accepted_in_order(self):
        seen = [None]
        for _, _, c in self.states:
            if seen[-1] != c:
                seen.append(c)
        self.assertEqual(len(seen), 38)
        self.assertEqual(seen[:4], [None, "98a9853f4", "112c270c4", "0effc5c86"])
        self.assertEqual(seen[-3:], ["62e1db69a", "474dadd2a", "28fc68011"])
        self.assertIn("825e6f01d", seen)  # the operator-confirmed re-verify still accepts

    def test_final_frontier(self):
        f = F.fold_frontier(self.events)
        self.assertEqual([(o["type"], o["state"]) for o in f["open"]], [("apply_required", "running")])
        self.assertEqual(f["last_checkpoint"]["commit"], "28fc68011")
        self.assertEqual(len(f["ignored"]), 7)


class TestRenderTrace(unittest.TestCase):
    """render_trace produces the human per-pass record nsight-review reads — keyed by
    role, surfacing the adversary verdict and resolve/seed/discard headers."""

    def test_header_and_blocks_role_events(self):
        events = _lead(_TURN_ZERO) + [
            event("propose", _PROPOSAL, ts="2026-01-01T00:00:01Z", summary=["    move: native"]),
            _ev(0, "apply", _COMMITTED), _ev(1, "verify", _VERIFIED),
            event("adversary", {"verdict": "REJECT"}),
        ]
        trace = F.render_trace(events)
        self.assertTrue(trace.startswith("# Nsight AI Agent Session Trace"))
        self.assertIn("### [c1] 2026-01-01T00:00:01Z — propose", trace)
        self.assertIn("    move: native", trace)
        self.assertIn("Verdict: REJECT", trace)

    def test_resolve_event_rendered(self):
        events = [event("resolve", {"resolves": "confirm_required"})]
        trace = F.render_trace(events)
        self.assertIn("resolve [confirm_required]", trace)


class TestReadEventsRobustness(unittest.TestCase):
    def test_skips_blank_and_truncated_trailing_line(self):
        import tempfile
        p = Path(self.enterContext(tempfile.TemporaryDirectory())) / "events.jsonl"
        seed = L.new_event({}, [], role="seed")
        p.write_text(json.dumps(seed) + '\n\n{"id":"b","ts":"t","role":"app')  # truncated
        self.assertEqual(F.read_events(p.parent, p.name), [seed])  # blank skipped, truncated skipped



class TestFindingsLedger(unittest.TestCase):
    """The adversary's findings: numbered F-<n> in log order, cited by id, closed when a cycle
    whose proposal names them is accepted (or kept by the operator). Derived on every fold."""

    _BASE = [("seed", {}), ("propose", _PROPOSAL_BASE), ("apply", {"outcome": "committed", "commit": "o"}),
             ("verify", _BASELINE_VERIFIED), ("adversary", {"verdict": "PASS"})]
    _COV = {"type": "coverage", "text": "no case has open boundaries", "witness": "x1"}
    _PROC = {"type": "process", "text": "interleave the A/B", "roles": ["verify"], "exemplar": "a/b.md"}

    def _ledger(self, specs):
        return F.fold_frontier(_log(specs))['findings']

    def _rejected(self):
        return self._BASE + [
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "x1"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "REJECT", "findings": [self._COV, self._PROC]}),
            ("discard", {})]

    def _harden(self, closes, verdict="PASS"):
        return [("propose", {"proposal": {"intent": "harden", "closes": closes}}),
                ("apply", {"outcome": "committed", "commit": "h1"}),
                ("verify", {"verdict": "verified", "claim": {"kind": "coverage", "material": 0}}),
                ("adversary", {"verdict": verdict})]

    def test_new_findings_are_numbered_in_log_order(self):
        led = self._ledger(self._rejected())
        self.assertEqual(list(led), ["F-1", "F-2"])
        self.assertEqual(led["F-1"]["witness"], "x1")
        self.assertEqual(led["F-2"]["roles"], ["verify"])
        self.assertEqual(led["F-1"]["roles"], list(F.LOOP_ROLES))
        self.assertEqual({f["status"] for f in led.values()}, {"open"})

    def test_a_citation_counts_and_an_unknown_one_is_ignored(self):
        led = self._ledger(self._rejected() + [
            ("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "x2"}),
            ("verify", _VERIFIED), ("adversary", {"verdict": "FLAG", "findings": [{"cite": "F-2"}, {"cite": "F-9"}]})])
        self.assertEqual(len(led["F-2"]["cited"]), 1)
        self.assertEqual(list(led), ["F-1", "F-2"])

    def test_an_accepted_cycle_closes_what_it_names(self):
        led = self._ledger(self._rejected() + self._harden(["F-1"]))
        self.assertEqual((led["F-1"]["status"], led["F-1"]["closed_by"]), ("closed", "h1"))
        self.assertEqual(led["F-2"]["status"], "open")

    def test_a_rejected_or_held_cycle_closes_nothing(self):
        self.assertEqual(self._ledger(self._rejected() + self._harden(["F-1"], "REJECT"))["F-1"]["status"], "open")
        self.assertEqual(self._ledger(self._rejected() + self._harden(["F-1"], "FLAG"))["F-1"]["status"], "open")

    def test_the_operator_keeping_a_held_harden_closes_it(self):
        led = self._ledger(self._rejected() + self._harden(["F-1"], "FLAG")
                           + [("confirm", {"opens": "propose_required"})])
        self.assertEqual(led["F-1"]["status"], "closed")

    def test_format_filters_by_role_and_type(self):
        led = self._ledger(self._rejected())
        self.assertIn("F-1 [coverage] no case has open boundaries (witness: x1)", F.format_findings(led))
        self.assertNotIn("F-2", F.format_findings(led, role="apply", types=("process",)))
        self.assertIn("F-2 [process] interleave the A/B (exemplar: a/b.md)",
                      F.format_findings(led, role="verify", types=("process",)))
        self.assertEqual(F.format_findings(self._ledger(self._rejected() + self._harden(["F-1", "F-2"]))), "")

    def test_an_undrained_adversary_stop_records_nothing(self):
        specs = self._BASE + [("propose", _PROPOSAL), ("apply", {"outcome": "committed", "commit": "x1"}),
                              ("verify", _VERIFIED),
                              ("adversary", {"verdict": "UNKNOWN", "findings": [self._COV]}),
                              ("adversary", {"verdict": "PASS", "findings": [self._COV]})]
        self.assertEqual(list(self._ledger(specs)), ["F-1"])

    def test_listing_is_capped_most_cited_first(self):
        led = {f"F-{i}": {"id": f"F-{i}", "type": "process", "text": f"t{i}", "roles": list(F.LOOP_ROLES),
                          "witness": None, "exemplar": None, "opened": "e", "cited": ["c"] * (i == 30),
                          "status": "open", "closed_by": None} for i in range(1, 31)}
        out = F.format_findings(led)
        self.assertIn("F-30 [process] t30", out)
        self.assertIn("… and 10 more open", out)
        self.assertEqual(out.count("[process]"), F.MAX_FINDINGS_SHOWN)

    def test_legacy_logs_have_no_findings(self):
        events = F.read_events(REPO_ROOT / "tests/fixtures", "long-session-events.jsonl")
        self.assertEqual(F.fold_frontier(events)['findings'], {})


class TestDrainRegistry(unittest.TestCase):
    """The DRAIN_TARGETS registry is the single source of truth for
    obligation type → drainer (a ROLE). Assert it stays complete and unknowns degrade."""

    # Every loop-position obligation type a transition can open (must all be drainable).
    OPENED_TYPES = {
        "propose_required", "apply_required", "verify_required",
        "adversary_required", "confirm_required", "discard_required",
        "review_required",
    }

    def test_every_opened_type_has_a_drain_target(self):
        missing = self.OPENED_TYPES - set(F.DRAIN_TARGETS)
        self.assertEqual(missing, set(),
                         f"obligation types with no drain target: {missing}")

    def test_unknown_type_degrades_not_raises(self):
        self.assertEqual(F.drain_target("nonexistent_required"), "?")


if __name__ == "__main__":
    unittest.main()
