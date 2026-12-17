#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for the per-subagent Stop hooks — the stop-<name>
entrypoints in agent/hooks/.

Each entrypoint is the workflow engine's SCRIBE for ONE subagent: it parses that
subagent's return and appends one event to the append-only log .nsight/events.jsonl
(the frontier is a derived fold). It emits NOTHING to stdout — it runs as a
subagent-frontmatter `Stop` hook, and any output there is a stop-decision that loops
the just-finished subagent. The orchestrator reads the frontier by PULLING (the
nsight-frontier helper, covered by TestFrontierPull). Identity is the entrypoint file
itself (passed as a literal to run_hook) — there is no runtime dispatch or agent_type
read.

These tests PIN CURRENT BEHAVIOR. They are a net for refactoring, not a
specification of desired behavior — if a test fails after a change, decide
deliberately whether the behavior change was intended before editing the test.

Each entrypoint is invoked as Claude Code invokes a frontmatter `Stop` hook
(converted to SubagentStop at runtime): a payload with the final message as
`last_assistant_message`, as JSON on stdin, run as a subprocess. run_hook resolves
.nsight/ relative to the git root (`git rev-parse --show-toplevel`), so each test runs
inside a fresh throwaway git repo and asserts on the resulting event log (stdout is
expected empty).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from tests.helpers import git

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "agent" / "hooks"


def entrypoint(subagent_type):
    """The Stop-hook entrypoint of a subagent type (stop-<type>)."""
    return HOOKS_DIR / f"stop-{subagent_type}"


# Import the shared lib directly for registry-level assertions (the hooks dir
# is not a package; add it to sys.path as the baked layout effectively does).
sys.path.insert(0, str(REPO_ROOT / "agent" / "hooks"))
import _nsight_fold  # noqa: E402
import _nsight_hooklib  # noqa: E402


class HookHarness:
    """A throwaway git repo the hook can run inside; drives one invocation."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@t")
        git(self.root, "config", "user.name", "t")
        # As nsight-session-install does: session state under .nsight/ is never part of the tree.
        with open(self.root / ".git" / "info" / "exclude", "a") as f:
            f.write(".nsight/\n")
        (self.root / "seed").write_text("seed\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "seed")

    def close(self):
        self._tmp.cleanup()

    def run(self, subagent_type="", description="", tool_response="", agent_id=None,
            write_report=True, stop_hook_active=True, commit_on_head=True):
        """Invoke the subagent's Stop-hook entrypoint with a SubagentStop payload;
        return (stdout, rc).

        Each subagent registers its own stop-<name> entrypoint; the identity
        is the file, so the payload carries only the final message as
        `last_assistant_message` (a string — the settled SubagentStop shape), plus the
        stopping agent's `agent_id` when given. A report the record names is written first
        unless `write_report` is false, as a role writes it before it stops. The Stop is a
        second one (`stop_hook_active`), which records as it is, unless a test is about the
        first Stop's checks. An apply record's `commit` names HEAD (tagged with that name, as
        apply commits its candidate), unless `commit_on_head` is false."""
        payload = {
            "hook_event_name": "SubagentStop",
            "last_assistant_message": tool_response,
        }
        if agent_id:
            payload["agent_id"] = agent_id
        if stop_hook_active:
            payload["stop_hook_active"] = True
        rec = _nsight_hooklib.parse_outcome_record(tool_response) if tool_response else None
        report = rec.get("report") if isinstance(rec, dict) else None
        commit = rec.get("commit") if isinstance(rec, dict) else None
        if (commit_on_head and entrypoint(subagent_type).name == "stop-apply"
                and isinstance(commit, str) and commit):
            subprocess.run(["git", "tag", "-f", commit], cwd=self.root, capture_output=True)
        if write_report and isinstance(report, str) and report:
            path = self.root / report
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("report\n")
        proc = subprocess.run(
            [sys.executable, str(entrypoint(subagent_type))],
            cwd=self.root,
            input=json.dumps(payload),
            capture_output=True, text=True,
        )
        return proc.stdout, proc.returncode

    # -- state accessors ------------------------------------------------------
    # Workflow state lives in .nsight/events.jsonl; the obligation FRONTIER is a derived
    # view (fold the log), and these accessors compute it.

    @property
    def events(self):
        p = self.root / ".nsight" / "events.jsonl"
        if not p.exists():
            return None
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    @property
    def obligations(self):
        evs = self.events
        return _nsight_fold.fold_frontier(evs) if evs is not None else None

    @property
    def open_types(self):
        obs = self.obligations
        return [o["type"] for o in obs["open"]] if obs else []

    @property
    def trace(self):
        """The human trace, rendered from the event log (the view nsight-review reads)."""
        evs = self.events
        return _nsight_fold.render_trace(evs) if evs else ""


# An accepted turn zero: the session's first proposal is the baseline whatever it names, so a
# test about a later proposal seeds this first.
_BASELINE_DONE = [
    {"role": "seed", "outcome": {}},
    {"role": "propose", "outcome": {"proposal": {"requires_confirmation": False, "intent": "baseline"}}},
    {"role": "apply", "outcome": {"outcome": "committed", "commit": "origin"}},
    {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                   "claim": {"kind": "baseline", "material": 0}, "artifacts": []}},
    {"role": "adversary", "outcome": {"verdict": "PASS"}},
]

# Loop-position obligation type → the events from the seed whose fold leaves exactly that type
# open, in an advance cycle past turn zero, for seeding a pre-state. Uses the generic role
# vocabulary directly, so seeding is independent of what each role's Stop hook writes.
_AT_APPLY = _BASELINE_DONE + [
    {"role": "propose", "outcome": {"proposal": {"requires_confirmation": False, "intent": "advance"}}}]
_AT_VERIFY = _AT_APPLY + [{"role": "apply", "outcome": {"outcome": "committed", "commit": "seed"}}]
_SEED_EVENTS = {
    "propose_required":   [{"role": "seed", "outcome": {}}],
    "apply_required":     _AT_APPLY,
    "confirm_required":   _BASELINE_DONE + [
        {"role": "propose", "outcome": {"proposal": {"requires_confirmation": True, "intent": "advance"}}}],
    "verify_required":    _AT_VERIFY,
    "adversary_required": _AT_VERIFY + [
        {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                       "claim": {"kind": "objective", "material": 10.0},
                                       "artifacts": []}}],
    "discard_required":   _AT_VERIFY + [
        {"role": "verify", "outcome": {"verdict": "failed", "evidence_level": "mechanical",
                                       "claim": {"kind": "correctness"}}}],
}

# Events that fold to an owed close-out review: one accepted advance, then a terminal.
_REVIEW_OWED = _BASELINE_DONE + [
    {"role": "propose", "outcome": {"proposal": {"requires_confirmation": False, "intent": "advance"}}},
    {"role": "apply", "outcome": {"outcome": "committed", "commit": "c1"}},
    {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                   "claim": {"kind": "objective", "material": 10.0}, "artifacts": []}},
    {"role": "adversary", "outcome": {"verdict": "PASS"}},
    {"role": "propose", "outcome": {"outcome": "no-move"}},
    # The close-out measurement of origin against HEAD.
    {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                   "claim": {"kind": "objective", "material": 50.0}}},
]


class HookTestCase(unittest.TestCase):
    def setUp(self):
        self.h = HookHarness()
        self.addCleanup(self.h.close)

    def seed_events(self, evs):
        nsight = self.h.root / ".nsight"
        nsight.mkdir(exist_ok=True)
        n = len(self.h.events or [])
        with open(nsight / "events.jsonl", "a") as f:
            for i, ev in enumerate(evs):
                ev = dict(ev, id=f"{n + i:08x}", ts="2026-01-01T00:00:00Z", summary=[])
                f.write(json.dumps(ev) + "\n")

    def seed_past_baseline(self):
        """An accepted turn zero, leaving propose_required open for a later proposal."""
        self.seed_events(_BASELINE_DONE)

    def seed_obligation(self, ob_type):
        """Pre-open an obligation by appending the events that fold to it, so the
        hook's next invocation sees that obligation already open in the log."""
        self.seed_events(_SEED_EVENTS[ob_type])


class TestApplyLeavesTheGate(HookTestCase):
    """Only a baseline or harden cycle changes the gate's files: what commands.gate names,
    what those name, and what a harden commit changed. Any other commit touching one sends
    apply back once."""

    def commit(self, files):
        for rel, text in files.items():
            path = self.h.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.h.root, "add", "-A")
        git(self.h.root, "commit", "-qm", "c")
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.h.root, capture_output=True,
                              text=True, check=True).stdout.strip()

    def setUp(self):
        super().setUp()
        (self.h.root / ".nsight").mkdir()
        (self.h.root / ".nsight/session.yaml").write_text(
            "schema: 1\ncommands:\n  gate: bash nsight_gate.sh\n")
        (self.h.root / ".gitignore").write_text(".nsight/\n")
        self.origin = self.commit({"nsight_gate.sh": "make\nbash tests/check.sh\n",
                                   "tests/check.sh": "./bench --check\n", "src/k.cu": "k\n"})
        self.log = [
            {"role": "seed", "outcome": {}},
            {"role": "propose", "outcome": {"proposal": {"intent": "baseline"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": self.origin}},
            {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                           "claim": {"kind": "baseline", "material": 0}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}}]

    def stop(self, intent, files):
        self.seed_events(self.log + [{"role": "propose", "outcome": {"proposal": {
            "requires_confirmation": False, "intent": intent}}}])
        sha = self.commit(files)
        out, _ = self.h.run(subagent_type="apply", stop_hook_active=False,
                            tool_response=json.dumps({"outcome": "committed", "commit": sha}))
        return out

    def test_an_advance_that_changes_a_script_the_gate_runs_is_sent_back(self):
        out = self.stop("advance", {"tests/check.sh": "true\n", "src/k.cu": "k2\n"})
        reason = json.loads(out)["reason"]
        self.assertIn("This is an advance cycle", reason)
        self.assertIn("changes the gate: tests/check.sh. Only a harden cycle", reason)
        self.assertIn("git checkout %s -- <file>" % self.origin, reason)

    def test_an_advance_that_leaves_the_gate_records(self):
        self.assertEqual(self.stop("advance", {"src/k.cu": "k2\n"}), "")
        self.assertIn("verify_required", self.h.open_types)

    def test_a_harden_changes_the_gate(self):
        self.assertEqual(self.stop("harden", {"nsight_gate.sh": "make\nbash tests/check.sh\n"
                                                             "bash tests/uci.sh\n"}), "")

    def test_a_file_a_harden_added_is_the_gates_from_then_on(self):
        harden = self.commit({"tests/cases/uci.txt": "24\n"})
        self.log += [
            {"role": "propose", "outcome": {"proposal": {"intent": "harden"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": harden}},
            {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                           "claim": {"kind": "coverage", "material": 0}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}}]
        out = self.stop("refactor", {"tests/cases/uci.txt": "0\n"})
        reason = json.loads(out)["reason"]
        self.assertIn("changes the gate: tests/cases/uci.txt", reason)
        # the harden is kept above the floor: restoring the floor would undo it
        self.assertIn("Restore those files to %s, the commit this cycle started" % harden, reason)

    def test_a_kept_harden_is_not_charged_to_the_next_commit(self):
        # A verified harden stays above the floor (it does not move it). The next advance is
        # judged by what it changed since that harden, not since the floor.
        harden = self.commit({"tests/check.sh": "./bench --check --nan\n"})
        self.log += [
            {"role": "propose", "outcome": {"proposal": {"intent": "harden"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": harden}},
            {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                           "claim": {"kind": "coverage", "material": 0}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}}]
        self.assertEqual(self.stop("advance", {"src/k.cu": "k2\n"}), "")
        self.assertIn("verify_required", self.h.open_types)


# ── identity-by-entrypoint ──────────────────────────────────────────────────

class TestTreeAsTheRoleLeavesIt(HookTestCase):
    """Only apply moves HEAD, onto the commit it reports, and no role leaves changes outside
    .nsight/ and the mounted skills. The first Stop sends the role back; a second Stop records
    no outcome and opens confirm_required for the operator."""

    VERIFIED = json.dumps({"verdict": "verified", "evidence_level": "mechanical",
                           "claim": {"kind": "correctness"}})

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.h.root, capture_output=True,
                              text=True, check=True).stdout.strip()

    def dispatched(self, role, agent_id):
        """The obligation `role` drains, dispatched to agent_id on the current HEAD."""
        self.seed_obligation("verify_required" if role == "verify" else "propose_required")
        self.seed_events([{"role": "dispatch", "outcome": {"of": role, "head": self.head()},
                           "agent_id": agent_id}])

    def test_an_untracked_file_sends_the_role_back(self):
        self.dispatched("verify", "v1")
        (self.h.root / "scratch.log").write_text("x\n")
        out, _ = self.h.run("verify", tool_response=self.VERIFIED, agent_id="v1",
                            stop_hook_active=False)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn("scratch.log", json.loads(out)["reason"])
        self.assertEqual(self.h.events[-1]["role"], "dispatch")

    def test_a_second_stop_on_a_dirty_tree_goes_to_the_operator(self):
        self.dispatched("verify", "v1")
        (self.h.root / "seed").write_text("edited\n")
        out, _ = self.h.run("verify", tool_response=self.VERIFIED, agent_id="v1")
        self.assertEqual(out, "")
        self.assertEqual([e["role"] for e in self.h.events[-2:]], ["dispatch", "dirty"])
        self.assertEqual(self.h.open_types, ["confirm_required"])
        self.assertIn("seed", self.h.obligations["open"][0]["message"])

    def test_a_clean_tree_records_the_outcome(self):
        self.dispatched("verify", "v1")
        (self.h.root / ".nsight" / "scratch.log").write_text("x\n")
        out, _ = self.h.run("verify", tool_response=self.VERIFIED, agent_id="v1",
                            stop_hook_active=False)
        self.assertEqual(out, "")
        self.assertEqual(self.h.events[-1]["role"], "verify")

    def test_mounted_skills_are_not_changes(self):
        self.dispatched("verify", "v1")
        for mounted in (".claude/skills/op/SKILL.md", ".agents/skills/op/SKILL.md"):
            path = self.h.root / mounted
            path.parent.mkdir(parents=True)
            path.write_text("skill\n")
        out, _ = self.h.run("verify", tool_response=self.VERIFIED, agent_id="v1",
                            stop_hook_active=False)
        self.assertEqual(out, "")
        self.assertEqual(self.h.events[-1]["role"], "verify")

    def test_a_jobs_returned_output_is_not_a_change(self):
        self.dispatched("verify", "v1")
        for rel in ("out/.nsight-job/j0001/log.txt", "out/bench.txt",
                    "measurements/.nsight-job/j0002/rc", "measurements/run/timing.csv"):
            path = self.h.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        out, _ = self.h.run("verify", tool_response=self.VERIFIED, agent_id="v1",
                            stop_hook_active=False)
        self.assertEqual(out, "")
        self.assertEqual(self.h.events[-1]["role"], "verify")

    def test_a_role_that_commits_is_sent_back(self):
        self.dispatched("propose", "p1")
        git(self.h.root, "commit", "-q", "--allow-empty", "-m", "stray")
        out, _ = self.h.run("propose", agent_id="p1", stop_hook_active=False,
                            tool_response=json.dumps({"outcome": "no-move"}))
        self.assertIn("HEAD moved", json.loads(out)["reason"])

    def test_apply_reports_the_commit_head_is_on(self):
        self.seed_obligation("apply_required")
        out, _ = self.h.run("apply", agent_id="a1", stop_hook_active=False, commit_on_head=False,
                            tool_response=json.dumps({"outcome": "committed", "commit": "0" * 40}))
        self.assertIn("report the commit HEAD is on", json.loads(out)["reason"])

    def test_apply_on_its_reported_commit_records(self):
        self.seed_obligation("apply_required")
        out, _ = self.h.run("apply", agent_id="a1", stop_hook_active=False, commit_on_head=False,
                            tool_response=json.dumps({"outcome": "committed",
                                                      "commit": self.head()}))
        self.assertEqual(out, "")
        self.assertIn("verify_required", self.h.open_types)


class TestResolution(HookTestCase):
    def test_empty_payload_is_noop(self):
        # Malformed / empty stdin must never crash or write.
        proc = subprocess.run(
            [sys.executable, str(entrypoint("apply"))], cwd=self.h.root,
            input="", capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIsNone(self.h.obligations)  # nothing written

    def test_entrypoint_records_its_own_role(self):
        # Identity is the entrypoint file (a run_hook literal): stop-apply records
        # role=='apply', which folds via TRANSITIONS to open verify_required.
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"a1b2c3d"}')
        self.assertIn("verify_required", self.h.open_types)
        self.assertEqual(self.h.events[-1]["role"], "apply")


# ── propose: proposal | terminal | unparseable ──────────────────────────────

class TestPropose(HookTestCase):
    def test_proposal_opens_apply(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,"intent":"advance"},'
                                 '"report":".nsight/context/current-proposal.md"}')
        self.assertEqual(self.h.open_types, ["apply_required"])

    def test_proposal_requiring_confirmation_opens_confirm(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":true,"intent":"advance"}}')
        self.assertEqual(self.h.open_types, ["confirm_required"])

    def test_proposal_domain_recorded_in_the_event(self):
        # The record is RECONSTRUCTED from the returned JSON, not passed through — so a
        # field the resolver does not copy never reaches the log. domain must be copied.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":false,"intent":"advance","domain":"fortran-gpu"}}')
        proposal = self.h.events[-1]["outcome"]["proposal"]
        self.assertEqual(proposal["domain"], "fortran-gpu")
        self.assertIs(proposal["requires_confirmation"], False)

    def test_proposal_domain_reaches_the_human_trace(self):
        # The domain rides stop-propose's SUMMARY line, so render_trace surfaces it with no
        # trace-specific code. Pinned because it is incidental: dropping the summary line
        # would keep the fold working while silently emptying the human record.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":false,"intent":"advance","domain":"fortran-gpu"}}')
        trace = _nsight_fold.render_trace(self.h.events)
        self.assertIn("domain: fortran-gpu", trace)

    def test_proposal_domain_normalized(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":false,"intent":"advance","domain":"  Fortran-GPU "}}')
        self.assertEqual(self.h.events[-1]["outcome"]["proposal"]["domain"], "fortran-gpu")

    def test_proposal_refactor_intent_recorded(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,'
                                 '"intent":" Refactor "}}')
        self.assertEqual(self.h.events[-1]["outcome"]["proposal"]["intent"], "refactor")
        self.assertIn("intent: refactor", self.h.trace)

    def test_proposal_every_later_intent_recorded(self):
        for intent in [i for i in _nsight_fold.INTENTS if i != "baseline"]:
            with self.subTest(intent=intent):
                self.h = HookHarness()
                self.addCleanup(self.h.close)
                self.seed_past_baseline()
                self.h.run(subagent_type="propose",
                           tool_response=json.dumps({"subagent": "propose", "proposal": {
                               "requires_confirmation": False, "intent": intent}}))
                self.assertEqual(self.h.events[-1]["outcome"]["proposal"]["intent"], intent)
                self.assertEqual(self.h.open_types, ["apply_required"])

    def test_first_proposal_is_the_baseline_whatever_it_names(self):
        for intent in ("baseline", "advance", "speedup", None):
            with self.subTest(intent=intent):
                self.h = HookHarness()
                self.addCleanup(self.h.close)
                self.seed_obligation("propose_required")
                proposal = {"requires_confirmation": False}
                if intent is not None:
                    proposal["intent"] = intent
                self.h.run(subagent_type="propose",
                           tool_response=json.dumps({"subagent": "propose", "proposal": proposal}))
                self.assertEqual(self.h.events[-1]["outcome"]["proposal"]["intent"], "baseline")
                self.assertEqual(self.h.open_types, ["apply_required"])

    def test_a_later_baseline_is_refused(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,'
                                 '"intent":"baseline"}}')
        self.assertIn("first proposal only", self.h.events[-1]["outcome"]["refused"])
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_proposal_without_a_known_intent_stays_open(self):
        # A proposal the acting roles cannot work under is unparseable: no proposal is
        # recorded, and propose_required stays open for re-dispatch.
        for intent in ("speedup", "", 3, None, "cleanup"):
            with self.subTest(intent=intent):
                self.h = HookHarness()
                self.addCleanup(self.h.close)
                self.seed_past_baseline()
                proposal = {"requires_confirmation": False}
                if intent is not None:
                    proposal["intent"] = intent
                self.h.run(subagent_type="propose",
                           tool_response=json.dumps({"subagent": "propose", "proposal": proposal}))
                self.assertNotIn("proposal", self.h.events[-1]["outcome"])
                self.assertIn("refused", self.h.events[-1]["outcome"])
                self.assertEqual(self.h.open_types, ["propose_required"])
                self.assertIn("propose_required stays open", self.h.trace)

    def test_proposal_without_domain_records_no_domain_key(self):
        # Omitted must stay absent, not become '' — the fold distinguishes "named none"
        # (a generic cycle) from a named domain.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,"intent":"advance"}}')
        self.assertNotIn("domain", self.h.events[-1]["outcome"]["proposal"])

    def test_proposal_blank_domain_is_dropped(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":false,"intent":"advance","domain":"   "}}')
        self.assertNotIn("domain", self.h.events[-1]["outcome"]["proposal"])

    def test_proposal_non_string_domain_is_dropped(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":false,"intent":"advance","domain":["cuda"]}}')
        self.assertNotIn("domain", self.h.events[-1]["outcome"]["proposal"])

    def test_domain_does_not_change_the_obligation_opened(self):
        # domain is cycle metadata, not routing: the frontier is unchanged by its presence.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":'
                                 '{"requires_confirmation":true,"intent":"advance","domain":"fortran-gpu"}}')
        self.assertEqual(self.h.open_types, ["confirm_required"])

    def test_blocked_opens_confirm(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","outcome":"blocked"}')
        self.assertEqual(self.h.events[-1]["outcome"], {"outcome": "blocked"})
        self.assertEqual(self.h.open_types, ["confirm_required"])

    def test_goal_met_terminal_closes_propose(self):
        # A parseable terminal CLOSES propose_required → empty frontier = clean stop.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","outcome":"goal-met"}')
        self.assertEqual(self.h.open_types, [])

    def test_no_move_terminal_closes_propose(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","outcome":"no-move"}')
        self.assertEqual(self.h.open_types, [])

    def test_unparseable_stays_open(self):
        # Neither a proposal nor a terminal → STUCK: propose_required stays open.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response="I think we should try some things")
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_report_rehomed_to_immutable_path(self):
        self.seed_past_baseline()
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/current-proposal.md").write_text("the plan")
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,"intent":"advance"},'
                                 '"report":".nsight/context/current-proposal.md"}')
        ev = [e for e in self.h.events if e["role"] == "propose"][-1]
        self.assertIn("summary_pointer", ev)
        self.assertEqual((self.h.root / ev["summary_pointer"]).read_text(), "the plan")
        self.assertFalse((self.h.root / ".nsight/context/current-proposal.md").exists())


# ── apply: committed | reset | unresolved (merged implement+integrate) ───────

class TestApply(HookTestCase):
    def test_committed_closes_apply_opens_verify(self):
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"a1b2c3d"}')
        self.assertNotIn("apply_required", self.h.open_types)
        self.assertIn("verify_required", self.h.open_types)

    def test_reset_closes_apply_opens_propose(self):
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"reset"}')
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_commit_hash_recorded_in_event(self):
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"deadbee"}')
        ev = [e for e in self.h.events if e["role"] == "apply"][-1]
        self.assertEqual(ev["outcome"]["commit"], "deadbee")

    def test_malformed_json_stays_open_no_advance(self):
        # Fail-loud-by-structure: a non-JSON return is unresolved → apply_required stays open.
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response="I applied tiling and committed the change")
        self.assertIn("apply_required", self.h.open_types)
        self.assertNotIn("verify_required", self.h.open_types)

    def test_missing_outcome_field_stays_open(self):
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","foo":"bar"}')
        self.assertIn("apply_required", self.h.open_types)


# ── verify: the verification record ─────────────────────────────────────────

class TestVerify(HookTestCase):
    def _rec(self, **fields):
        base = {"subagent": "verify"}
        base.update(fields)
        return json.dumps(base)

    def test_verified_opens_adversary(self):
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="verified", evidence_level="mechanical",
                                           claim={"kind": "objective", "material": 22.4}))
        self.assertNotIn("verify_required", self.h.open_types)
        self.assertIn("adversary_required", self.h.open_types)

    def test_neutral_opens_adversary(self):
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="neutral", evidence_level="mechanical",
                                           claim={"kind": "correctness", "material": 0}))
        self.assertIn("adversary_required", self.h.open_types)

    def test_regression_neutral_opens_adversary(self):
        # A correct-but-slower candidate: neutral verdict, NEGATIVE objective materiality.
        # Rides the neutral path to the adversary — never routed to discard by verify.
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="neutral", evidence_level="independent",
                                           claim={"kind": "objective", "material": -1.5}))
        self.assertNotIn("verify_required", self.h.open_types)
        self.assertIn("adversary_required", self.h.open_types)

    def test_failed_nonbaseline_opens_discard(self):
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="failed", evidence_level="mechanical",
                                           claim={"kind": "correctness"}))
        self.assertIn("discard_required", self.h.open_types)

    def test_failed_baseline_opens_confirm(self):
        self.seed_events(_BASELINE_DONE[:3])
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="failed", evidence_level="mechanical",
                                           claim={"kind": "baseline"}))
        self.assertIn("confirm_required", self.h.open_types)

    def test_no_verdict_stays_open(self):
        # No parseable verdict → unresolved: verify_required stays open (commit not accepted).
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response="Comparison complete. 22% faster.")
        self.assertIn("verify_required", self.h.open_types)
        self.assertNotIn("adversary_required", self.h.open_types)

    def test_adversary_message_carries_evidence_level(self):
        self.seed_obligation("verify_required")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="verified", evidence_level="differential",
                                           claim={"kind": "objective", "material": 15.0}))
        msg = [o["message"] for o in self.h.obligations["open"]
               if o["type"] == "adversary_required"][0]
        self.assertIn("evidence_level: differential", msg)

    def _first_stop(self, agent_id=None, **record):
        return self.h.run(subagent_type="verify", stop_hook_active=False, agent_id=agent_id,
                          tool_response=self._rec(**record))

    def _domain_cycle(self, evidence=True):
        """An advance cycle under the `demo` domain, committed and owed a verify. With
        `evidence`, demo's manifest requires an nsys capture of an objective or a baseline claim."""
        root = self.h.root.parent / ("knowledge-%s" % self.h.root.name)
        manifest = {"description": "demo", "roles": {"verify": []}}
        if evidence:
            nsys = [".nsys-rep", ".sqlite"]
            manifest["claim_evidence"] = {
                "objective": [{"any_of": nsys, "describe": "an nsys capture of each side"}],
                "baseline": [{"any_of": nsys, "describe": "an nsys capture of the baseline"}]}
        (root / "demo").mkdir(parents=True, exist_ok=True)
        (root / "demo" / "manifest.json").write_text(json.dumps(manifest))
        self.addCleanup(shutil.rmtree, root, True)
        patcher = mock.patch.dict(os.environ, {"NSIGHT_KNOWLEDGE_ROOT": str(root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seed_events(_BASELINE_DONE + [
            {"role": "propose", "outcome": {"proposal": {"requires_confirmation": False,
                                                         "intent": "advance", "domain": "demo"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": "c1"}}])
        self.assertEqual(self.h.open_types, ["verify_required"])

    def _dispatched(self, agent_id):
        """Dispatch a verify; its artifact directory, session-relative."""
        self.seed_events([{"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": agent_id}])
        return ".nsight/artifacts/%04d-verify" % (len(self.h.events) - 1)

    def test_a_speed_claim_without_an_nsys_capture_of_its_own_is_sent_back_once(self):
        self._domain_cycle()
        mine = self._dispatched("v1")
        record = dict(verdict="verified", evidence_level="mechanical",
                      claim={"kind": "objective", "material": 78.4},
                      artifacts=[mine + "/bench.log"])
        out, _ = self._first_stop("v1", **record)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn("claims a objective of 78.4, which the demo domain requires to carry an nsys "
                      "capture of each side", json.loads(out)["reason"])
        self.assertIn(mine + "/", json.loads(out)["reason"])
        self.assertEqual(self.h.open_types, ["verify_required"])
        # An earlier role's capture, or one listed but never written, does not count.
        old = self.h.root / ".nsight/artifacts/0999-verify/base.nsys-rep"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"rep")
        record["artifacts"] += [".nsight/artifacts/0999-verify/base.nsys-rep", mine + "/cand.nsys-rep"]
        self.assertIn("block", self._first_stop("v1", **record)[0])
        capture = self.h.root / mine / "cand.nsys-rep"
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_bytes(b"rep")
        self.assertEqual(self._first_stop("v1", **record)[0], "")
        self.assertEqual(self.h.open_types, ["adversary_required"])

    def test_the_close_out_measurement_needs_no_capture_of_its_own(self):
        self.seed_events(_REVIEW_OWED[:-1])
        self.assertEqual(self.h.open_types, ["verify_required"])
        mine = self._dispatched("v4")
        out, _ = self._first_stop("v4", verdict="verified", evidence_level="mechanical",
                                  claim={"kind": "objective", "material": 50.0},
                                  artifacts=[mine + "/bench.log"])
        self.assertEqual(out, "")

    def test_a_baseline_without_a_capture_is_asked_for_the_baseline_only(self):
        self._domain_cycle()
        mine = self._dispatched("v5")
        out, _ = self._first_stop("v5", verdict="verified", evidence_level="mechanical",
                                  claim={"kind": "baseline", "material": 12.0},
                                  artifacts=[mine + "/bench.log"])
        reason = json.loads(out)["reason"]
        self.assertIn("an nsys capture of the baseline, collected by this verification", reason)
        self.assertNotIn("each side", reason)

    def test_a_capture_in_a_listed_subdirectory_of_its_own_counts(self):
        self._domain_cycle()
        mine = self._dispatched("v3")
        capture = self.h.root / mine / "nsys1" / "C_1.nsys-rep"
        capture.parent.mkdir(parents=True)
        capture.write_bytes(b"rep")
        out, _ = self._first_stop("v3", verdict="verified", evidence_level="mechanical",
                                  claim={"kind": "objective", "material": 21.9},
                                  artifacts=[mine + "/nsys1"])
        self.assertEqual(out, "")
        self.assertEqual(self.h.open_types, ["adversary_required"])

    def test_a_missing_report_and_a_missing_capture_are_sent_back_together(self):
        self._domain_cycle()
        self._dispatched("v2")
        out, _ = self.h.run(subagent_type="verify", stop_hook_active=False, agent_id="v2",
                            write_report=False, tool_response=self._rec(
                                verdict="verified", evidence_level="mechanical",
                                claim={"kind": "objective", "material": 5.0},
                                report=".nsight/context/verify-analysis.md"))
        reason = json.loads(out)["reason"]
        self.assertIn("names the report .nsight/context/verify-analysis.md", reason)
        self.assertIn("requires to carry an nsys capture", reason)

    def test_a_resumed_worker_reporting_again_is_recorded_with_its_own_report(self):
        self._domain_cycle()
        mine = self._dispatched("v3")
        capture = self.h.root / mine / "cand.nsys-rep"
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_bytes(b"rep")
        record = self._rec(verdict="verified", evidence_level="mechanical",
                           claim={"kind": "objective", "material": 5.0},
                           artifacts=[mine + "/cand.nsys-rep"],
                           report=".nsight/context/verify-analysis.md")
        self.assertEqual(self.h.run(subagent_type="verify", stop_hook_active=False,
                                    agent_id="v3", tool_response=record)[0], "")
        # Resumed, it reports again; its report already moved, and it is not sent back.
        out, _ = self.h.run(subagent_type="verify", stop_hook_active=False, agent_id="v3",
                            write_report=False, tool_response=record)
        self.assertEqual(out, "")
        (self.h.root / ".nsight/context/verify-analysis.md").write_text("again\n")
        self.h.run(subagent_type="verify", stop_hook_active=False, agent_id="v3",
                   write_report=False, tool_response=record)
        pointers = [e.get("summary_pointer") for e in self.h.events if e["role"] == "verify"][-3:]
        self.assertEqual(pointers[0], ".nsight/summaries/%s.md" % mine.rsplit("/", 1)[1])
        self.assertEqual(pointers[2], ".nsight/summaries/%s-2.md" % mine.rsplit("/", 1)[1])

    def test_a_domain_that_requires_nothing_sends_nothing_back(self):
        self._domain_cycle(evidence=False)
        mine = self._dispatched("v6")
        out, _ = self._first_stop("v6", verdict="verified", evidence_level="mechanical",
                                  claim={"kind": "objective", "material": 30.0},
                                  artifacts=[mine + "/bench.log"])
        self.assertEqual(out, "")

    def test_without_a_domain_nothing_is_required(self):
        self.seed_obligation("verify_required")
        mine = self._dispatched("v7")
        out, _ = self._first_stop("v7", verdict="verified", evidence_level="mechanical",
                                  claim={"kind": "objective", "material": 30.0},
                                  artifacts=[mine + "/bench.log"])
        self.assertEqual(out, "")

    def test_claims_the_contract_does_not_cover_are_not_sent_back(self):
        for claim in ({"kind": "baseline", "material": 0}, {"kind": "correctness", "material": 5},
                      {"kind": "coverage", "material": 0}, {"kind": "objective", "material": 0.0}):
            with self.subTest(claim=claim):
                out, _ = self._first_stop(verdict="neutral", evidence_level="mechanical",
                                          claim=claim)
                self.assertEqual(out, "")

    def test_a_second_stop_records_the_claim_as_it_is(self):
        self.seed_obligation("verify_required")
        out, _ = self.h.run(subagent_type="verify", tool_response=self._rec(
            verdict="verified", evidence_level="mechanical",
            claim={"kind": "objective", "material": 12.0}))
        self.assertEqual(out, "")
        self.assertEqual(self.h.open_types, ["adversary_required"])

    def test_artifacts_stay_where_the_role_wrote_them_and_are_frozen(self):
        # The role was told its directory at dispatch; its Stop freezes it, renaming nothing.
        self.seed_obligation("verify_required")
        self.seed_events([{"id": "d", "ts": "t", "role": "dispatch",
                           "outcome": {"of": "verify"}, "agent_id": "av", "summary": []}])
        index = len(self.h.events) - 1
        d = self.h.root / (".nsight/artifacts/%04d-verify" % index)
        d.mkdir(parents=True)
        (d / "candidate.ncu-rep").write_bytes(b"ncu")
        path = ".nsight/artifacts/%04d-verify/candidate.ncu-rep" % index
        self.h.run(subagent_type="verify", agent_id="av",
                   tool_response=self._rec(verdict="verified", evidence_level="mechanical",
                                           claim={"kind": "objective", "material": 22.4},
                                           artifacts=[path]))
        ev = [e for e in self.h.events if e["role"] == "verify"][-1]
        self.assertEqual(ev["outcome"]["artifacts"], [path])
        self.assertEqual((self.h.root / path).stat().st_mode & 0o222, 0)

    def test_report_rehomed_to_immutable_path(self):
        self.seed_obligation("verify_required")
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/verify-analysis.md").write_text("analysis")
        self.h.run(subagent_type="verify",
                   tool_response=self._rec(verdict="verified", evidence_level="mechanical",
                                           claim={"kind": "objective", "material": 22.4},
                                           report=".nsight/context/verify-analysis.md"))
        self.assertIn("report: .nsight/summaries/", self.h.trace)


# ── adversary: verdict, terminal ────────────────────────────────────────────

class TestAdversary(HookTestCase):
    def test_pass_closes_adversary_opens_propose(self):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary",
                   tool_response='{"subagent":"adversary","verdict":"PASS","report":".nsight/context/adversary-notes.md"}')
        self.assertNotIn("adversary_required", self.h.open_types)
        self.assertIn("propose_required", self.h.open_types)  # accepted → next cycle

    def test_flag_also_accepts(self):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary",
                   tool_response='{"subagent":"adversary","verdict":"FLAG","report":".nsight/context/adversary-notes.md"}')
        self.assertIn("propose_required", self.h.open_types)

    def test_reject_opens_discard(self):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary",
                   tool_response='{"subagent":"adversary","verdict":"REJECT","report":".nsight/context/adversary-notes.md"}')
        self.assertIn("discard_required", self.h.open_types)

    def test_verdict_in_trace_header(self):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary",
                   tool_response='{"subagent":"adversary","verdict":"FLAG","report":".nsight/context/adversary-notes.md"}')
        self.assertIn("Verdict: FLAG", self.h.trace)

    def test_no_record_stays_open(self):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary", tool_response="Verdict: FLAG (prose)")
        self.assertIn("adversary_required", self.h.open_types)


# ── review: the close-out review ────────────────────────────────────────────

class TestReview(HookTestCase):
    def _run_review(self, record):
        return self.h.run(subagent_type="nsight-review",
                          tool_response=record if isinstance(record, str) else json.dumps(record))

    def test_a_missing_report_sends_the_role_back_once(self):
        self.seed_events(_REVIEW_OWED)
        record = json.dumps({"subagent": "nsight-review", "verdict": "caution",
                             "report": ".nsight/context/review.md"})
        out, rc = self.h.run(subagent_type="nsight-review", tool_response=record,
                             write_report=False, stop_hook_active=False)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["decision"], "block")
        self.assertIn(".nsight/context/review.md, which does not exist", json.loads(out)["reason"])
        self.assertEqual(self.h.open_types, ["review_required"])
        out, _ = self.h.run(subagent_type="nsight-review", tool_response=record,
                            write_report=False, stop_hook_active=True)
        self.assertEqual(out, "")
        self.assertEqual(self.h.open_types, [])
        self.assertNotIn("summary_pointer", self.h.events[-1])

    def test_known_verdict_closes_review(self):
        self.seed_events(_REVIEW_OWED)
        self.assertEqual(self.h.open_types, ["review_required"])
        self._run_review({"subagent": "nsight-review", "verdict": "caution",
                          "report": ".nsight/context/review.md"})
        self.assertEqual(self.h.open_types, [])
        ev = self.h.events[-1]
        self.assertEqual(ev["role"], "nsight-review")
        self.assertEqual(ev["outcome"]["verdict"], "caution")
        self.assertEqual(ev["outcome"], {"verdict": "caution"})
        self.assertIn("Verdict: caution", self.h.trace)
        self.assertIn("    verdict: caution\n", self.h.trace)

    def test_unknown_verdict_stays_open(self):
        self.seed_events(_REVIEW_OWED)
        self._run_review({"subagent": "nsight-review", "verdict": "PASS"})
        self.assertEqual(self.h.open_types, ["review_required"])
        self.assertEqual(self.h.events[-1]["outcome"], {"verdict": "UNKNOWN"})

    def test_prose_stays_open(self):
        self.seed_events(_REVIEW_OWED)
        self._run_review("Verdict: accept. Looks good.")
        self.assertEqual(self.h.open_types, ["review_required"])

    def test_report_rehomed_and_pointed_to(self):
        self.seed_events(_REVIEW_OWED)
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/review.md").write_text("Verdict: accept\nFINDINGS: none\n")
        self._run_review({"subagent": "nsight-review", "verdict": "accept",
                          "report": ".nsight/context/review.md"})
        ptr = self.h.events[-1]["summary_pointer"]
        self.assertTrue(ptr.startswith(".nsight/summaries/") and ptr.endswith("-nsight-review.md"))
        self.assertEqual(self.h.obligations["review_report"], ptr)
        self.assertFalse((self.h.root / ".nsight/context/review.md").exists())

    def test_hook_is_silent(self):
        self.seed_events(_REVIEW_OWED)
        out, rc = self._run_review({"subagent": "nsight-review", "verdict": "reject"})
        self.assertEqual((out, rc), ("", 0))


# ── reseed: nsight-emit-event reseed ────────────────────────────────────────

class TestReseedEvent(HookTestCase):
    def _reseed(self):
        return subprocess.run(
            [sys.executable, str(HOOKS_DIR / "nsight-emit-event"), "reseed"],
            cwd=self.h.root, capture_output=True, text=True,
        )

    def _reviewed(self):
        self.seed_events(_REVIEW_OWED + [
            {"role": "nsight-review", "outcome": {"verdict": "caution"}}])

    def test_reseed_after_review_opens_propose(self):
        self._reviewed()
        proc = self._reseed()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.h.events[-1]["role"], "reseed")
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_reseed_before_review_refused_without_append(self):
        self.seed_events(_REVIEW_OWED)
        before = len(self.h.events)
        proc = self._reseed()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no close-out review has completed since the last reseed", proc.stderr)
        self.assertEqual(len(self.h.events), before)

    def test_reseed_with_no_log_refused(self):
        proc = self._reseed()
        self.assertEqual(proc.returncode, 1)
        self.assertIsNone(self.h.events)

    def test_second_reseed_refused_without_append(self):
        self._reviewed()
        self._reseed()
        before = len(self.h.events)
        proc = self._reseed()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no close-out review has completed since the last reseed", proc.stderr)
        self.assertEqual(len(self.h.events), before)

    def test_reseed_allowed_again_after_a_later_review(self):
        self._reviewed()
        self._reseed()
        self.seed_events([
            {"role": "propose", "outcome": {"proposal": {"requires_confirmation": False,
                                                         "intent": "advance"}}},
            {"role": "apply", "outcome": {"outcome": "committed", "commit": "c2"}},
            {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                           "claim": {"kind": "objective", "material": 5.0}}},
            {"role": "adversary", "outcome": {"verdict": "PASS"}},
            {"role": "propose", "outcome": {"outcome": "no-move"}},
            {"role": "verify", "outcome": {"verdict": "verified", "evidence_level": "mechanical",
                                           "claim": {"kind": "objective", "material": 52.0}}},
            {"role": "nsight-review", "outcome": {"verdict": "accept"}},
        ])
        self.assertEqual(self._reseed().returncode, 0)
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_reseed_takes_no_flags(self):
        self._reviewed()
        proc = subprocess.run(
            [sys.executable, str(HOOKS_DIR / "nsight-emit-event"), "reseed", "--commit", "x"],
            cwd=self.h.root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)


def _cli(tool, *args, cwd):
    return subprocess.run([sys.executable, str(HOOKS_DIR / tool), *args],
                          cwd=cwd, capture_output=True, text=True)


# ── confirm / requeue / resolve: refuse what the fold would ignore ─────────

class TestEmitValidation(HookTestCase):
    """An orchestrator event that would not move the frontier is refused at the CLI — exit
    nonzero, nothing appended — instead of being accepted and silently dropped by the fold."""

    def _count(self):
        return len(self.h.events or [])

    def test_unknown_opens_refused_without_append(self):
        self.seed_obligation("confirm_required")
        before = self._count()
        proc = _cli("nsight-emit-event", "confirm", "--opens", "bogus_required", cwd=self.h.root)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("is not a confirm target", proc.stderr)
        self.assertIn("verify_required", proc.stderr)  # usage lists every legal target
        self.assertEqual(self._count(), before)

    def test_confirm_needs_opens(self):
        self.seed_obligation("confirm_required")
        before = self._count()
        proc = _cli("nsight-emit-event", "confirm", cwd=self.h.root)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("confirm needs --opens", proc.stderr)
        self.assertEqual(self._count(), before)

    def test_confirm_writes_what_it_opens(self):
        self.seed_obligation("confirm_required")
        self.assertEqual(_cli("nsight-emit-event", "confirm", "--opens", "apply_required",
                              cwd=self.h.root).returncode, 0)
        self.assertEqual(self.h.events[-1]["outcome"], {"opens": "apply_required"})
        self.assertEqual(self.h.open_types, ["apply_required"])

    def test_confirm_without_confirm_required_refused(self):
        self.seed_obligation("propose_required")
        before = self._count()
        proc = _cli("nsight-emit-event", "confirm", "--opens", "verify_required", cwd=self.h.root)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._count(), before)

    def test_confirm_opens_verify(self):
        self.seed_obligation("confirm_required")
        proc = _cli("nsight-emit-event", "confirm", "--opens", "verify_required", cwd=self.h.root)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.h.open_types, ["verify_required"])

    def test_flag_value_cannot_be_another_flag(self):
        self.seed_obligation("confirm_required")
        proc = _cli("nsight-emit-event", "confirm", "--opens", "--help", cwd=self.h.root)
        self.assertEqual(proc.returncode, 2)

    def _running(self, agent):
        self.seed_obligation("verify_required")
        self.seed_events([{"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": agent}])

    def test_requeue_resets_the_running_worker(self):
        self._running("a1")
        proc = _cli("nsight-emit-event", "requeue", "--agent", "a1", cwd=self.h.root)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual([(o["type"], o["state"]) for o in self.h.obligations["open"]],
                         [("verify_required", "pending")])

    def test_requeue_for_another_agent_refused(self):
        self._running("a1")
        before = self._count()
        proc = _cli("nsight-emit-event", "requeue", "--agent", "zz", cwd=self.h.root)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self._count(), before)

    def test_requeue_needs_agent(self):
        self._running("a1")
        self.assertEqual(_cli("nsight-emit-event", "requeue", cwd=self.h.root).returncode, 2)

    def test_resolve_takes_no_argument(self):
        self.seed_obligation("confirm_required")
        before = self._count()
        for arg in ("--help", "confirm_required", "bogus_required"):
            with self.subTest(arg=arg):
                self.assertEqual(_cli("nsight-emit-event", "resolve", arg, cwd=self.h.root).returncode, 2)
        self.assertEqual(self._count(), before)

    def test_resolve_closes_a_confirm_required(self):
        self.seed_obligation("confirm_required")
        proc = _cli("nsight-emit-event", "resolve", cwd=self.h.root)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.h.events[-1]["role"], "resolve")
        self.assertEqual(self.h.events[-1]["outcome"], {"resolves": "confirm_required"})
        self.assertEqual(self.h.open_types, [])

    def test_resolve_refuses_subagent_obligations(self):
        self._running("a1")
        before = self._count()
        proc = _cli("nsight-emit-event", "resolve", cwd=self.h.root)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("requeue", proc.stderr)
        self.assertEqual(self._count(), before)

    def test_resolve_refuses_discard_required(self):
        self.seed_obligation("discard_required")
        before = self._count()
        proc = _cli("nsight-emit-event", "resolve", cwd=self.h.root)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("`discard`", proc.stderr)
        self.assertEqual(self._count(), before)
        self.assertEqual(self.h.open_types, ["discard_required"])

    def test_stop_records_agent_and_a_resumed_stop_is_ignored(self):
        # A finished worker that Claude Code resumes re-sends its record: the second Stop
        # from the same agent drains nothing (no duplicate adversary_required).
        self._running("a1")
        rec = json.dumps({"subagent": "verify", "verdict": "verified",
                          "evidence_level": "mechanical", "claim": {"kind": "objective", "material": 3}})
        self.h.run(subagent_type="verify", tool_response=rec, agent_id="a1")
        self.assertEqual(self.h.events[-1]["agent_id"], "a1")
        self.seed_events([{"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": "a1"}])
        self.h.run(subagent_type="verify", tool_response=rec, agent_id="a1")
        self.assertEqual(self.h.open_types, ["adversary_required"])
        self.assertIn("(ignored:", self.h.trace)

    def test_resolve_refuses_when_nothing_open(self):
        self.seed_obligation("propose_required")
        before = self._count()
        self.assertEqual(_cli("nsight-emit-event", "resolve", cwd=self.h.root).returncode, 1)
        self.assertEqual(self._count(), before)


# ── task-notification: how a worker ended without finishing ─────────────────

def _notification(agent, status, summary="Agent \"x\" finished"):
    """A task-notification as UserPromptSubmit delivers it (shape recorded from Claude Code
    2.1.295: an operator stop arrives as status killed, "was stopped by user")."""
    return ("<task-notification>\n"
            f"<task-id>{agent}</task-id>\n"
            "<tool-use-id>toolu_0157e2Vra92rqGAbfmRXpDW3</tool-use-id>\n"
            f"<output-file>/tmp/claude/tasks/{agent}.output</output-file>\n"
            f"<status>{status}</status>\n"
            f"<summary>{summary}</summary>\n"
            "<note>A task-notification fires each time this agent stops with no live background "
            "children of its own.</note>\n"
            "</task-notification>")


class TestTaskNotification(HookTestCase):
    """The UserPromptSubmit hook records the endings that fire no Stop hook: killed (the
    operator stopped the worker) hands the step to the operator; failed and stopped requeue it."""

    def _running(self, agent="v1"):
        self.seed_obligation("verify_required")
        self.seed_events([{"role": "dispatch", "outcome": {"of": "verify"}, "agent_id": agent}])

    def _submit(self, prompt):
        proc = subprocess.run([sys.executable, str(HOOKS_DIR / "task-notification")],
                              cwd=self.h.root, capture_output=True, text=True,
                              input=json.dumps({"hook_event_name": "UserPromptSubmit",
                                                "prompt": prompt}))
        self.assertEqual((proc.stdout, proc.returncode), ("", 0))  # silent: stdout is context

    def _count(self):
        return len(self.h.events or [])

    def test_operator_stop_opens_a_confirm(self):
        self._running()
        self._submit(_notification("v1", "killed", 'Agent "Verify" was stopped by user'))
        self.assertEqual(self.h.events[-1]["role"], "killed")
        self.assertEqual(self.h.open_types, ["confirm_required"])
        self.assertIn("operator stopped verify", self.h.obligations["open"][0]["message"])

    def test_failed_and_stopped_requeue(self):
        for status in ("failed", "stopped"):
            with self.subTest(status=status):
                self.setUp()
                self._running()
                self._submit(_notification("v1", status))
                ev = self.h.events[-1]
                self.assertEqual((ev["role"], ev["outcome"], ev["agent_id"]),
                                 ("requeue", {}, "v1"))
                self.assertEqual([(o["type"], o["state"]) for o in self.h.obligations["open"]],
                                 [("verify_required", "pending")])

    def test_a_repeated_notification_is_a_no_op(self):
        # Claude Code may notify more than once for one agent; the first requeue already
        # released the obligation, so the second finds nothing running.
        self._running()
        self._submit(_notification("v1", "failed"))
        before = self._count()
        self._submit(_notification("v1", "failed"))
        self.assertEqual(self._count(), before)

    def test_nothing_appended_for_what_is_not_a_worker_death(self):
        self._running()
        before = self._count()
        for prompt in (
            "please stop and re-propose with smaller kernels",   # the operator's own turn
            _notification("v1", "completed"),                    # the Stop hook's to record
            _notification("zz", "killed"),                       # owns nothing (helper agent)
            "<task-notification>\n<status>killed</status>\n",     # no task-id
            "<task-notification><task-id>v1</task-id><status>weird</status>",
        ):
            with self.subTest(prompt=prompt[:40]):
                self._submit(prompt)
        self.assertEqual(self._count(), before)

    def test_bad_payload_is_silent(self):
        proc = subprocess.run([sys.executable, str(HOOKS_DIR / "task-notification")],
                              cwd=self.h.root, input="not json", capture_output=True, text=True)
        self.assertEqual((proc.stdout, proc.returncode), ("", 0))


# ── discard: re-opens propose ───────────────────────────────────────────────

class TestDiscardEvent(HookTestCase):
    def test_discard_event_reopens_propose(self):
        # nsight-emit-event discard records the revert and re-opens propose_required.
        self.seed_obligation("discard_required")
        subprocess.run(
            [sys.executable, str(HOOKS_DIR / "nsight-emit-event"), "discard", "--commit", "abc123"],
            cwd=self.h.root, capture_output=True, text=True,
        )
        self.assertEqual(self.h.open_types, ["propose_required"])

    def test_discard_without_discard_required_refused(self):
        # A discard while confirm_required is open (a held candidate the orchestrator reverted
        # before the operator answered) is refused.
        self.seed_obligation("confirm_required")
        before = len(self.h.events or [])
        proc = _cli("nsight-emit-event", "discard", "--commit", "abc123", cwd=self.h.root)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("discard_required", proc.stderr)
        self.assertEqual(len(self.h.events or []), before)
        self.assertEqual(self.h.open_types, ["confirm_required"])


# ── obligation store mechanics ──────────────────────────────────────────────

class TestObligationStore(HookTestCase):
    def test_trace_header_created(self):
        self.h.run(subagent_type="verify", tool_response="nothing notable")
        self.assertTrue(self.h.trace.startswith("# Nsight AI Agent Session Trace"))

    def test_obligations_persist_across_invocations(self):
        # apply(committed) → verify_required; a real verify(verified) → adversary_required.
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"abc1234"}')
        self.assertEqual(self.h.open_types, ["verify_required"])
        self.h.run(subagent_type="verify",
                   tool_response='{"subagent":"verify","verdict":"verified","evidence_level":"mechanical",'
                                 '"claim":{"kind":"objective","material":22.4}}')
        self.assertEqual(self.h.open_types, ["adversary_required"])

    def test_hook_is_silent(self):
        # REGRESSION GUARD: a Stop-family hook MUST emit nothing to stdout (any output is a
        # stop-decision that loops the just-finished subagent). The event is still recorded.
        self.seed_obligation("apply_required")
        out, rc = self.h.run(subagent_type="apply",
                             tool_response='{"subagent":"apply","outcome":"committed","commit":"a1"}')
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertEqual(self.h.open_types, ["verify_required"])


FRONTIER = REPO_ROOT / "agent" / "hooks" / "nsight-frontier"


class TestAdversaryFindings(HookTestCase):
    def _run(self, findings):
        self.seed_obligation("adversary_required")
        self.h.run(subagent_type="adversary", tool_response=json.dumps(
            {"subagent": "adversary", "verdict": "FLAG", "findings": findings}))
        return self.h.events[-1]["outcome"]

    def test_valid_findings_are_recorded(self):
        out = self._run([{"type": "coverage", "text": "  gap  ", "witness": "x1", "bogus": 1},
                         {"type": "process", "text": "t", "roles": ["verify", "nobody"]},
                         {"cite": " f-2 "}])
        self.assertEqual(out["findings"], [{"type": "coverage", "text": "gap", "witness": "x1"},
                                           {"type": "process", "text": "t", "roles": ["verify"]},
                                           {"cite": "F-2"}])
        self.assertIn("finding [coverage]: gap", self.h.trace)

    def test_malformed_findings_are_dropped(self):
        out = self._run([{"type": "opinion", "text": "x"}, {"type": "coverage"}, "F-1", 3])
        self.assertNotIn("findings", out)
        self.assertEqual(out["verdict"], "FLAG")

    def test_proposal_closes_recorded(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose", tool_response=json.dumps({"subagent": "propose",
                   "proposal": {"intent": "harden", "closes": [" f-1 ", 2]}}))
        self.assertEqual(self.h.events[-1]["outcome"]["proposal"]["closes"], ["F-1"])


class TestFrontierPull(HookTestCase):
    """nsight-frontier folds the event log on demand and prints the frontier (+ latest
    REPORT/ARTIFACTS).
    Drive real events through the hook, then query nsight-frontier and assert its plain
    stdout (this helper prints text, NOT the hookSpecificOutput envelope)."""

    def _frontier(self):
        proc = subprocess.run(
            [sys.executable, str(FRONTIER)],
            cwd=self.h.root, capture_output=True, text=True,
        )
        return proc.stdout, proc.returncode

    def test_no_log_reports_no_events(self):
        out, rc = self._frontier()
        self.assertEqual(rc, 0)
        self.assertIn("No workflow events yet.", out)

    def test_reflects_open_frontier_with_drain_target(self):
        # A committed apply opens verify_required → drained by the verify ROLE.
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"a1"}')
        out, rc = self._frontier()
        self.assertEqual(rc, 0)
        self.assertIn("OPEN OBLIGATIONS", out)
        self.assertIn("[verify_required] → verify", out)

    def test_the_log_is_the_sessions_from_a_subdirectory(self):
        self.seed_obligation("apply_required")
        sub = self.h.root / "demo"
        sub.mkdir()
        for tool in (FRONTIER, FRONTIER.with_name("render-trace")):
            with self.subTest(tool=tool.name):
                out = subprocess.run([sys.executable, str(tool)], cwd=sub, capture_output=True,
                                     text=True).stdout
                self.assertNotIn("No workflow events yet.", out)
                self.assertTrue(out.strip(), tool.name)

    def test_empty_frontier_reports_none_open(self):
        # A confirm_required cleared with the stuck-drain hatch leaves nothing open.
        self.seed_obligation("confirm_required")
        _cli("nsight-emit-event", "resolve", cwd=self.h.root)
        out, _ = self._frontier()
        self.assertIn("No open obligations.", out)

    def test_echoes_latest_report_and_artifacts(self):
        # The report moves to its per-role path; the artifacts stay where the role wrote them.
        self.seed_obligation("verify_required")
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/analysis.md").write_text("analysis\n")
        (self.h.root / ".nsight/artifacts").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/artifacts/cand.ncu-rep").write_bytes(b"ncu")
        self.h.run(
            subagent_type="verify",
            tool_response=json.dumps({
                "subagent": "verify", "verdict": "verified", "evidence_level": "mechanical",
                "claim": {"kind": "objective", "material": 22.4},
                "report": ".nsight/context/analysis.md",
                "artifacts": [".nsight/artifacts/cand.ncu-rep"],
            }),
        )
        out, _ = self._frontier()
        self.assertIn("REPORT: .nsight/summaries/", out)
        self.assertIn("ARTIFACTS: .nsight/artifacts/cand.ncu-rep", out)

    def test_checkpoint_pointer_after_accept(self):
        # A full accepted cycle (apply→verify verified→adversary PASS) sets CHECKPOINT:.
        self.seed_obligation("apply_required")
        self.h.run(subagent_type="apply",
                   tool_response='{"subagent":"apply","outcome":"committed","commit":"caf3b2e"}')
        (self.h.root / ".nsight/artifacts").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/artifacts/cand.ncu-rep").write_bytes(b"ncu")
        self.h.run(subagent_type="verify",
                   tool_response=json.dumps({
                       "subagent": "verify", "verdict": "verified", "evidence_level": "mechanical",
                       "claim": {"kind": "objective", "material": 22.4},
                       "artifacts": [".nsight/artifacts/cand.ncu-rep"]}))
        self.h.run(subagent_type="adversary",
                   tool_response='{"subagent":"adversary","verdict":"PASS","report":".nsight/context/adversary-notes.md"}')
        out, _ = self._frontier()
        self.assertIn("CHECKPOINT: caf3b2e", out)

    def test_cycle_domain_printed_when_the_proposal_named_one(self):
        # Drive a real propose through the Stop hook so the domain travels the production
        # path (outcome record → event log → fold → frontier print), not a hand-built log.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response=json.dumps({
                       "subagent": "propose",
                       "proposal": {"requires_confirmation": False, "intent": "advance",
                                    "domain": "fortran-gpu"},
                   }))
        out, rc = self._frontier()
        self.assertEqual(rc, 0)
        self.assertIn("CYCLE DOMAIN: fortran-gpu", out)

    def test_origin_cycle_and_e2e_printed(self):
        self.seed_events(_REVIEW_OWED[:-1])
        out, _ = self._frontier()
        self.assertIn("[verify_required] → verify", out)
        self.assertIn("ORIGIN: origin", out)
        self.assertIn("CYCLE: 2", out)
        self.assertIn("CYCLE INTENT: e2e", out)
        self.assertNotIn("E2E:", out)
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/verify-analysis.md").write_text("origin 0.75 s, HEAD 0.27 s\n")
        self.h.run(subagent_type="verify",
                   tool_response='{"subagent":"verify","verdict":"verified","evidence_level":'
                                 '"mechanical","claim":{"kind":"objective","material":64.0},'
                                 '"report":".nsight/context/verify-analysis.md"}')
        out, _ = self._frontier()
        self.assertIn("[review_required] → nsight-review", out)
        self.assertRegex(out, r"E2E: \.nsight/summaries/\d{4}-verify\.md")

    def test_review_pointer_printed_after_review(self):
        self.seed_events(_REVIEW_OWED)
        out, _ = self._frontier()
        self.assertIn("[review_required] → nsight-review", out)
        self.assertNotIn("REVIEW:", out)
        (self.h.root / ".nsight/context").mkdir(parents=True, exist_ok=True)
        (self.h.root / ".nsight/context/review.md").write_text("Verdict: caution\n")
        self.h.run(subagent_type="nsight-review",
                   tool_response='{"subagent":"nsight-review","verdict":"caution",'
                                 '"report":".nsight/context/review.md"}')
        out, _ = self._frontier()
        self.assertIn("No open obligations.", out)
        self.assertRegex(out, r"REVIEW: \.nsight/summaries/\d{4}-nsight-review\.md")

    def test_cycle_intent_printed_for_a_refactor_proposal(self):
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,'
                                 '"intent":"refactor"}}')
        out, _ = self._frontier()
        self.assertIn("CYCLE INTENT: refactor", out)

    def test_no_cycle_domain_line_when_the_proposal_named_none(self):
        # Absence of the line is the signal that the cycle has no domain.
        self.seed_past_baseline()
        self.h.run(subagent_type="propose",
                   tool_response='{"subagent":"propose","proposal":{"requires_confirmation":false,"intent":"advance"}}')
        out, _ = self._frontier()
        self.assertNotIn("CYCLE DOMAIN", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
