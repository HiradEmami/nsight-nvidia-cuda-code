#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/stop-orchestrator — the orchestrator's frontmatter Stop hook.

When the orchestrator ends its turn with an open obligation no worker is on, the hook
holds the turn open once and lists what is open; otherwise it stays silent. The hook
resolves .nsight/ from the git root, so each test runs in a throwaway git repo.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "stop-orchestrator"


def seed():
    return {"id": "00000001", "ts": "2026-10-06T00:00:00Z", "role": "seed", "summary": [], "outcome": {}}


def dispatch(of, agent_id="a1"):
    return {"id": "00000002", "ts": "2026-10-06T00:00:01Z", "role": "dispatch", "summary": [],
            "outcome": {"of": of}, "agent_id": agent_id}


def proposal():
    return {"id": "00000003", "ts": "2026-10-06T00:00:02Z", "role": "propose", "summary": [],
            "outcome": {"proposal": {"requires_confirmation": False}}}


def no_move():
    return {"id": "00000003", "ts": "2026-10-06T00:00:02Z", "role": "propose", "summary": [],
            "outcome": {"outcome": "no-move"}}


class StopOrchestratorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def tearDown(self):
        self._tmp.cleanup()

    def write_events(self, *events):
        log = self.root / ".nsight" / "events.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.write_text("".join(json.dumps(e) + "\n" for e in events))

    def run_hook(self, payload=None, backend="claude"):
        stdin = json.dumps(payload if payload is not None else {"hook_event_name": "Stop"})
        out = subprocess.run([str(HOOK)], cwd=self.root, input=stdin,
                             capture_output=True, text=True, check=True,
                             env=dict(os.environ, NSIGHT_BACKEND=backend))
        return json.loads(out.stdout) if out.stdout.strip() else None

    def test_no_log_allows_stop(self):
        self.assertIsNone(self.run_hook())

    def test_pending_obligation_holds_the_turn_and_lists_it(self):
        self.write_events(seed())
        decision = self.run_hook()
        self.assertEqual(decision["decision"], "block")
        self.assertIn("[propose_required] → propose — PENDING", decision["reason"])

    def test_running_obligation_allows_stop(self):
        self.write_events(seed(), dispatch("propose"))
        self.assertIsNone(self.run_hook())

    def test_under_codex_a_running_obligation_holds_the_turn_to_wait(self):
        self.write_events(seed(), dispatch("propose", "p7"))
        decision = self.run_hook(backend="codex")
        self.assertEqual(decision["decision"], "block")
        self.assertIn("propose (agent p7)", decision["reason"])
        self.assertIsNone(self.run_hook({"hook_event_name": "Stop", "stop_hook_active": True},
                                        backend="codex"))

    def test_under_codex_a_question_to_the_operator_ends_the_turn(self):
        self.write_events(seed(), dispatch("propose"), {
            "id": "00000003", "ts": "2026-10-06T00:00:02Z", "role": "propose", "summary": [],
            "outcome": {"proposal": {"requires_confirmation": True}}})
        self.assertIsNone(self.run_hook(backend="codex"))
        self.assertIn("[confirm_required]", self.run_hook()["reason"])

    def test_lists_only_the_unowned_obligation(self):
        self.write_events(seed(), dispatch("propose"), proposal())
        decision = self.run_hook()
        self.assertIn("[apply_required]", decision["reason"])
        self.assertNotIn("[propose_required]", decision["reason"])

    def test_empty_frontier_after_terminal_allows_stop(self):
        self.write_events(seed(), dispatch("propose"), no_move())
        self.assertIsNone(self.run_hook())

    def test_second_stop_in_the_same_turn_is_allowed(self):
        self.write_events(seed())
        self.assertIsNone(self.run_hook({"hook_event_name": "Stop", "stop_hook_active": True}))

    def test_unreadable_stdin_still_reports(self):
        self.write_events(seed())
        out = subprocess.run([str(HOOK)], cwd=self.root, input="not json",
                             capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(out.stdout)["decision"], "block")


if __name__ == "__main__":
    unittest.main()
