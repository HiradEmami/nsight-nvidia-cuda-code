#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for agent/hooks/post-compact-inject.

Fires after context compaction (SessionStart[compact]). Reads
session state from the working directory — .nsight/host.json integrations, .nsight/goal.md,
.nsight/session.yaml, the open-obligation frontier + checkpoint folded from
.nsight/events.jsonl, and the session-branch git log (origin/HEAD..HEAD) — and emits
it all as `additionalContext` JSON so the agent recovers full state without manual
re-reads.

These tests PIN CURRENT BEHAVIOR (a refactoring net, not a spec). The hook
reads CWD-relative paths, so each test runs it inside a temp dir it populates.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import event, git

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "post-compact-inject"



# Role → the (role, outcome, extra fields) events from the seed that leave the obligation it
# drains open, in an advance cycle past turn zero.
_LEAD = {"propose": [("seed", {}, {})]}
_LEAD["apply"] = _LEAD["propose"] + [
    ("propose", {"proposal": {"requires_confirmation": False, "intent": "baseline"}}, {}),
    ("apply", {"outcome": "reset"}, {}),
    ("propose", {"proposal": {"requires_confirmation": False, "intent": "advance"}}, {})]
_LEAD["verify"] = _LEAD["apply"] + [("apply", {"outcome": "committed", "commit": "x"}, {})]

class CompactHarness:
    """A temp working dir; optionally a git repo with an origin for the log path."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def close(self):
        self._tmp.cleanup()

    def write(self, relpath, text):
        p = self.root / relpath
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def init_git_with_origin(self, session_commits=0):
        """Set up root as a clone with an origin so origin/HEAD..HEAD is meaningful.

        session_commits extra commits are added on top of origin/HEAD (i.e. the
        'work done this session' the hook reports).
        """
        origin = self.root.parent / (self.root.name + "_origin")
        origin.mkdir()
        git(origin, "init", "-q", "--bare")
        # Seed origin via a scratch clone.
        scratch = self.root.parent / (self.root.name + "_scratch")
        git(self.root.parent, "clone", "-q", str(origin), str(scratch))
        git(scratch, "config", "user.email", "t@t")
        git(scratch, "config", "user.name", "t")
        (scratch / "seed").write_text("seed\n")
        git(scratch, "add", "-A")
        git(scratch, "commit", "-qm", "seed")
        git(scratch, "push", "-q", "origin", "HEAD:refs/heads/main")
        # Now clone into root and set origin/HEAD.
        for child in list(self.root.iterdir()):
            pass
        git(self.root.parent, "clone", "-q", str(origin), str(self.root))
        git(self.root, "config", "user.email", "t@t")
        git(self.root, "config", "user.name", "t")
        git(self.root, "remote", "set-head", "origin", "main")
        for i in range(session_commits):
            (self.root / f"work{i}").write_text(f"work {i}\n")
            git(self.root, "add", "-A")
            git(self.root, "commit", "-qm", f"session work {i}")

    def run(self, event=None):
        payload = {}
        if event is not None:
            payload["hook_event_name"] = event
        proc = subprocess.run(
            [sys.executable, str(HOOK)], cwd=self.root,
            input=json.dumps(payload), capture_output=True, text=True,
        )
        return proc.stdout, proc.returncode

    @staticmethod
    def context(stdout):
        """Extract additionalContext from the hook's JSON stdout, or None."""
        if not stdout.strip():
            return None
        d = json.loads(stdout)
        return d["hookSpecificOutput"]["additionalContext"]


class CompactTestCase(unittest.TestCase):
    def setUp(self):
        self.h = CompactHarness()
        self.addCleanup(self.h.close)


class TestEmptyState(CompactTestCase):
    def test_no_state_no_git_emits_nothing(self):
        # No files, not even a git repo → no parts → no stdout at all.
        out, rc = self.h.run()
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "")

    def test_malformed_stdin_is_safe(self):
        proc = subprocess.run(
            [sys.executable, str(HOOK)], cwd=self.h.root,
            input="not json", capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class TestStateInjection(CompactTestCase):
    def test_integrations_injected(self):
        self.h.write(".nsight/host.json",
                     json.dumps({"integrations": {"demo": True}, "notify": False}))
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("BEGIN session config", ctx)
        self.assertIn("notify (operator email, set up by the operator on this host): false", ctx)
        self.assertIn("  demo: true", ctx)

    def test_the_environment_image_is_injected(self):
        self.h.write(".nsight/environment.json", json.dumps(
            {"reference": "nvcr.io/nvidia/cuda:13", "tools": "k1"}))
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("job environment image nvcr.io/nvidia/cuda:13", ctx)

    def test_session_config_injected(self):
        self.h.write(".nsight/session.yaml", "schema: 1\nsubstrate:\n  kind: local\n")
        ctx = self.h.context(self.h.run()[0])
        self.assertIn(".nsight/session.yaml", ctx)
        self.assertIn("kind: local", ctx)

    def test_goal_md_injected(self):
        # goal.md is the orchestrator's private mission file; on compaction it is
        # re-injected (only the orchestrator runs long enough to compact) so the
        # objective + stopping criteria survive.
        self.h.write(".nsight/goal.md", "GOAL: optimize conv1d\nDONE_WHEN: adversary PASS at 2x\n")
        ctx = self.h.context(self.h.run()[0])
        self.assertIn(".nsight/goal.md", ctx)
        self.assertIn("GOAL: optimize conv1d", ctx)

    def _events(self, specs):
        """Write the log: the (role, outcome, extra fields) events of SPECS."""
        self.h.write(".nsight/events.jsonl", "".join(
            json.dumps(event(role, outcome, **extra)) + "\n" for role, outcome, extra in specs))

    def _event(self, role, outcome):
        """Write a log whose last event is ROLE's, draining the obligation the events before it
        opened."""
        self._events(_LEAD[role] + [(role, outcome, {})])

    def test_open_obligations_injected(self):
        # A committed apply folds to an open verify_required (drained by the verify
        # role). The message is the canonical one the fold produces (derived, not seeded).
        self._event("apply", {"outcome": "committed", "commit": "x"})
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("OPEN OBLIGATIONS", ctx)
        # Drain target rendered from the registry, consistent with the live block.
        # (The line carries the pending/running state note between target and message.)
        self.assertIn("[verify_required] → verify", ctx)

    def test_a_log_with_nothing_open_says_so(self):
        # A propose terminal closes propose_required and opens nothing.
        self._event("propose", {"outcome": "goal-met"})
        out, _ = self.h.run()
        self.assertIn("No open obligations.", self.h.context(out))

    def test_the_cost_banner_is_found_from_a_subdirectory(self):
        # The caps and readings are the session's, at the git root, wherever the agent cd'd.
        git(self.h.root, "init", "-q")
        self.h.write(".nsight/host.json", json.dumps({"limits": {"cost_usd": {"alpha": 1.0}}}))
        self.h.write(".nsight/meters/alpha.json", json.dumps({
            "meter": "alpha", "essential": True, "unit": "usd", "spent": 2.0, "cap": 1.0, "coverage": "complete", "as_of": 1.0}))
        sub = self.h.root / "sub"
        sub.mkdir()
        proc = subprocess.run([sys.executable, str(HOOK)], cwd=sub, input="{}",
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ctx = self.h.context(proc.stdout)
        self.assertIsNotNone(ctx)
        self.assertIn("COST BUDGET REACHED: alpha has spent $2.00 of its $1.00 budget", ctx)

    def test_malformed_events_swallowed(self):
        # A corrupt event log must not crash the hook; the bad line is skipped.
        self.h.write(".nsight/events.jsonl", "{not valid json")
        self.h.write(".nsight/session.yaml", "schema: 1\ncommands:\n  build: make\n")
        out, rc = self.h.run()
        self.assertEqual(rc, 0)
        ctx = self.h.context(out)
        self.assertIn("build: make", ctx)  # other state still injected
        self.assertNotIn("Open obligations", ctx)

    def test_all_state_combined(self):
        self.h.write(".nsight/host.json", json.dumps({"integrations": {"demo": True}}))
        self.h.write(".nsight/session.yaml", "schema: 1\nsubstrate:\n  kind: local\n")
        # A green verify-fact folds to an open adversary_required.
        self._event("verify", {"verdict": "verified", "evidence_level": "mechanical",
                               "claim": {"kind": "objective", "material": 50.0}, "artifacts": []})
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("demo: true", ctx)
        self.assertIn("kind: local", ctx)
        self.assertIn("adversary_required", ctx)

    def test_latest_artifacts_injected(self):
        # The latest event's artifacts are re-surfaced, so the baseline's paths (which ride
        # along in a comparison's artifacts) survive compaction.
        self._event("verify", {"verdict": "verified", "evidence_level": "mechanical",
                               "claim": {"kind": "objective", "material": 30.0}, "artifacts": [
                                   ".nsight/artifacts/0002-verify/baseline.ncu-rep",
                                   ".nsight/artifacts/0009-verify/candidate.ncu-rep"]})
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("ARTIFACTS: .nsight/artifacts/0002-verify/baseline.ncu-rep", ctx)
        self.assertIn("0009-verify/candidate.ncu-rep", ctx)

    def test_no_artifacts_no_artifact_block(self):
        # An event with no artifacts yields no ARTIFACTS block.
        self._event("apply", {"outcome": "committed", "commit": "x"})  # opens verify_required
        ctx = self.h.context(self.h.run()[0])
        self.assertNotIn("ARTIFACTS:", ctx)

    def test_last_checkpoint_injected_after_accept(self):
        # An accepted checkpoint (apply→verify verified→adversary PASS) surfaces as the
        # "stand on this" pointer so it survives the compact.
        self._events(_LEAD["apply"] + [
            ("apply", {"outcome": "committed", "commit": "goodsha"}, {}),
            ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                        "claim": {"kind": "objective", "material": 20},
                        "artifacts": [".nsight/artifacts/0000-verify-cand.ncu-rep"]}, {}),
            ("adversary", {"verdict": "PASS"}, {}),
        ])
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("CHECKPOINT: goodsha", ctx)

    def test_cycle_domain_injected_when_the_proposal_named_one(self):
        # A compact lands mid-cycle on long runs, and the fold is the only record of which
        # domain the acting roles were seeded with — so it has to survive.
        self._event("propose", {"proposal": {"requires_confirmation": False,
                                             "domain": "fortran-gpu"}})
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("CYCLE DOMAIN: fortran-gpu", ctx)

    def test_no_cycle_domain_block_when_the_proposal_named_none(self):
        self._event("propose", {"proposal": {"requires_confirmation": False}})
        ctx = self.h.context(self.h.run()[0])
        self.assertNotIn("CYCLE DOMAIN:", ctx)

    # An accepted advance, a terminal and the close-out measurement: the review is owed.
    _WORK = [
        *_LEAD["apply"],
        ("apply", {"outcome": "committed", "commit": "c2"}, {}),
        ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                    "claim": {"kind": "objective", "material": 20}, "artifacts": []}, {}),
        ("adversary", {"verdict": "PASS"}, {}),
        ("propose", {"outcome": "no-move"}, {}),
        ("verify", {"verdict": "verified", "evidence_level": "mechanical",
                    "claim": {"kind": "objective", "material": 50}}, {}),
    ]

    def test_review_obligation_injected_after_terminal(self):
        # A compact landing while the close-out review is owed must rehydrate it.
        self._events(self._WORK)
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("[review_required] → nsight-review", ctx)
        self.assertIn("run the close-out review of the session before stopping", ctx)

    def test_review_report_injected_after_review(self):
        self._events(self._WORK + [
            ("nsight-review", {"verdict": "caution"},
             {"summary_pointer": ".nsight/summaries/0004-nsight-review.md"}),
            ("reseed", {}, {}),
        ])
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("REVIEW: .nsight/summaries/0004-nsight-review.md", ctx)
        self.assertIn("[propose_required] → propose", ctx)

    def test_no_review_block_before_review(self):
        self._events(self._WORK[:-2])
        ctx = self.h.context(self.h.run()[0])
        self.assertNotIn("REVIEW:", ctx)

    def test_cycle_intent_injected_for_a_refactor(self):
        self._events([("seed", {}, {}), ("propose", {"proposal": {"intent": "baseline"}}, {}),
                      ("apply", {"outcome": "reset"}, {}),
                      ("propose", {"proposal": {"requires_confirmation": False,
                                                "intent": "refactor"}}, {})])
        ctx = self.h.context(self.h.run()[0])
        self.assertIn("CYCLE INTENT: refactor", ctx)

class TestEventName(CompactTestCase):
    def test_default_event_is_sessionstart(self):
        self.h.write(".nsight/session.yaml", "schema: 1\ncommands:\n  build: make\n")
        out, _ = self.h.run()  # no event in payload
        d = json.loads(out)
        self.assertEqual(d["hookSpecificOutput"]["hookEventName"], "SessionStart")

    def test_event_name_echoed_from_payload(self):
        self.h.write(".nsight/session.yaml", "schema: 1\ncommands:\n  build: make\n")
        out, _ = self.h.run(event="SessionStart")
        d = json.loads(out)
        self.assertEqual(d["hookSpecificOutput"]["hookEventName"], "SessionStart")


class TestGitLog(CompactTestCase):
    def test_session_commits_injected(self):
        self.h.init_git_with_origin(session_commits=2)
        ctx = self.h.context(self.h.run()[0])
        self.assertIsNotNone(ctx)
        self.assertIn("Session commits", ctx)
        self.assertIn("session work 0", ctx)
        self.assertIn("session work 1", ctx)

    def test_no_session_commits_no_git_block(self):
        # Clone with no commits beyond origin/HEAD → origin/HEAD..HEAD is empty.
        self.h.init_git_with_origin(session_commits=0)
        out, _ = self.h.run()
        # No other state present, and the git range is empty → nothing emitted.
        self.assertEqual(out.strip(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
