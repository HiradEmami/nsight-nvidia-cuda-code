#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/guard-cost-dispatch: the PreToolUse hook that refuses the orchestrator's
dispatches (Claude's Agent, Codex's spawn_agent) and resumes (Claude's SendMessage, Codex's
followup_task and send_message) while an essential meter's spend is at or over the operator's
cap. nsight-notify is still dispatched, and anything unreadable lets the call through.

The hook runs as Claude Code and Codex run it: the event as JSON on stdin, with the session's git
clone as the payload's `cwd`.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "guard-cost-dispatch"
SETTINGS = REPO_ROOT / "agent" / "settings.json"


class Fixture(unittest.TestCase):
    """A session clone with a host record and a meters directory; the hook run on a stdin."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.clone = self.tmp / "clone"
        (self.clone / ".nsight" / "meters").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        self.caps = {}

    def tearDown(self):
        self._tmp.cleanup()

    def setup_meter(self, meter, spent, cap, essential=True):
        if cap is not None:
            self.caps[meter] = cap
        (self.clone / ".nsight" / "host.json").write_text(
            json.dumps({"limits": {"cost_usd": self.caps}}))
        (self.clone / ".nsight" / "meters" / f"{meter}.json").write_text(json.dumps({
            "meter": meter, "essential": essential, "unit": "usd", "spent": spent,
            "cap": None, "coverage": "complete", "as_of": 1.0}))

    def run_hook(self, data):
        # The process runs outside the clone: the payload's cwd names the session.
        r = subprocess.run([sys.executable, str(HOOK)], input=data, text=True,
                           capture_output=True, cwd=self.tmp, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        return r.stdout

    def decision(self, out):
        hso = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        return hso


class Hook(Fixture):
    """Claude Code's payload: Agent and SendMessage."""

    def fire(self, tool="Agent", tool_input=None, stdin=None, cwd=None, **extra):
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_use_id": "t",
                   "agent_type": "orch", "cwd": str(cwd or self.clone), "tool_name": tool,
                   "tool_input": tool_input if tool_input is not None
                   else {"subagent_type": "propose", "prompt": "go"}, **extra}
        return self.run_hook(stdin if stdin is not None else json.dumps(payload))

    def test_denies_another_subagent_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        hso = self.decision(self.fire())
        self.assertEqual(hso["permissionDecision"], "deny")
        reason = hso["permissionDecisionReason"]
        self.assertIn("alpha has spent $5.00 of its $5.00 budget", reason)
        self.assertIn("nsight-frontier", reason)

    def test_names_every_meter_over(self):
        self.setup_meter("alpha", 6.0, 5.0)
        self.setup_meter("beta", 2.5, 1.0)
        reason = self.decision(self.fire())["permissionDecisionReason"]
        self.assertIn("alpha has spent $6.00 of its $5.00 budget", reason)
        self.assertIn("beta has spent $2.50 of its $1.00 budget", reason)

    def test_allows_nsight_notify_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire(tool_input={"subagent_type": "nsight-notify", "prompt": "x"}), "")

    def test_the_reason_names_nsight_notify_only_when_email_is_set_up(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertNotIn("nsight-notify", self.decision(self.fire())["permissionDecisionReason"])
        rec = json.loads((self.clone / ".nsight" / "host.json").read_text())
        rec["notify"] = True
        (self.clone / ".nsight" / "host.json").write_text(json.dumps(rec))
        reason = self.decision(self.fire())["permissionDecisionReason"]
        self.assertIn("nsight-notify is the only exception", reason)
        self.assertIn("Notify the operator with nsight-notify", reason)
        self.assertTrue(reason.endswith("Run nsight-frontier and tell the operator."), reason)
        self.assertEqual(self.fire(tool_input={"subagent_type": "nsight-notify"}), "")

    def test_denies_send_message_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        out = self.fire("SendMessage", {"to": "a123", "message": "continue", "summary": "s"})
        self.assertEqual(self.decision(out)["permissionDecision"], "deny")
        # A SendMessage is denied whatever it names: it resumes a worker.
        out = self.fire("SendMessage", {"to": "nsight-notify", "message": "x"})
        self.assertEqual(self.decision(out)["permissionDecision"], "deny")

    def test_payload_cwd_in_a_subdirectory_resolves_to_the_clone(self):
        self.setup_meter("alpha", 5.0, 5.0)
        sub = self.clone / "demo"
        sub.mkdir()
        self.assertEqual(self.decision(self.fire(cwd=sub))["permissionDecision"], "deny")

    def test_allows_under_the_cap(self):
        self.setup_meter("alpha", 4.99, 5.0)
        self.assertEqual(self.fire(), "")
        self.assertEqual(self.fire("SendMessage", {"to": "a1", "message": "m"}), "")

    def test_allows_with_no_caps(self):
        self.setup_meter("alpha", 50.0, None)
        self.assertEqual(self.fire(), "")
        (self.clone / ".nsight" / "host.json").unlink()
        self.assertEqual(self.fire(), "")

    def test_allows_with_no_readings(self):
        (self.clone / ".nsight" / "host.json").write_text(
            json.dumps({"limits": {"cost_usd": {"alpha": 0.0}}}))
        self.assertEqual(self.fire(), "")
        (self.clone / ".nsight" / "meters").rmdir()
        self.assertEqual(self.fire(), "")

    def test_an_optional_meter_never_blocks(self):
        self.setup_meter("alpha", 50.0, 1.0, essential=False)
        self.assertEqual(self.fire(), "")

    def test_corrupt_files_fail_open(self):
        self.setup_meter("alpha", 5.0, 5.0)
        (self.clone / ".nsight" / "host.json").write_text("{not json")
        self.assertEqual(self.fire(), "")
        self.setup_meter("alpha", 5.0, 5.0)
        (self.clone / ".nsight" / "meters" / "alpha.json").write_text("garbage")
        self.assertEqual(self.fire(), "")

    def test_bad_payloads_fail_open(self):
        self.setup_meter("alpha", 5.0, 5.0)
        for stdin in ("", "not json", "[]", "null", '{"tool_name": 3}',
                      json.dumps({"tool_name": "Agent", "tool_input": "x", "cwd": 7})):
            with self.subTest(stdin=stdin):
                out = self.fire(stdin=stdin)
                self.assertIn(out, ("", ))

    def test_a_missing_cwd_fails_open(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire(cwd=self.tmp / "gone"), "")

    def test_a_subagents_own_call_is_ignored(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire(agent_id="a77"), "")
        self.assertEqual(self.fire("SendMessage", {"to": "a1", "message": "m"}, agent_id="a77"),
                         "")

    def test_other_tools_are_ignored(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire("Bash", {"command": "ls"}), "")


class Codex(Fixture):
    """Codex's payload: its collaboration tools (namespaced, as observed on codex-cli 0.163.0)
    and no agent_id or top-level agent_type."""

    def fire(self, tool="collaborationspawn_agent", tool_input=None, stdin=None, cwd=None,
             **extra):
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_use_id": "t",
                   "turn_id": "u", "model": "m", "permission_mode": "bypassPermissions",
                   "transcript_path": "/x/rollout.jsonl", "cwd": str(cwd or self.clone),
                   "tool_name": tool,
                   "tool_input": tool_input if tool_input is not None
                   else {"agent_type": "propose", "message": "go", "task_name": "t1"},
                   **extra}
        return self.run_hook(stdin if stdin is not None else json.dumps(payload))

    def test_denies_spawning_another_role_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        hso = self.decision(self.fire())
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("alpha has spent $5.00 of its $5.00 budget", hso["permissionDecisionReason"])
        self.assertTrue(hso["permissionDecisionReason"].endswith(
            "Run nsight-frontier and tell the operator."))

    def test_allows_spawning_nsight_notify_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire(tool_input={"agent_type": "nsight-notify", "message": "x",
                                               "task_name": "n"}), "")

    def test_denies_follow_ups_and_messages_when_over(self):
        self.setup_meter("alpha", 5.0, 5.0)
        for tool in ("collaborationfollowup_task", "collaborationsend_message"):
            for target in ("probe", "nsight-notify"):
                with self.subTest(tool=tool, target=target):
                    out = self.fire(tool, {"message": "again", "target": target})
                    self.assertEqual(self.decision(out)["permissionDecision"], "deny")

    def test_never_denies_waiting_or_other_tools(self):
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.fire("collaborationwait_agent", {"timeout_ms": 30000}), "")
        self.assertEqual(self.fire("Bash", {"command": "ls"}), "")
        self.assertEqual(self.fire("apply_patch", {"input": "x"}), "")

    def test_allows_everything_with_no_meter_over(self):
        self.setup_meter("alpha", 4.99, 5.0)
        self.assertEqual(self.fire(), "")
        self.assertEqual(self.fire("collaborationfollowup_task",
                                   {"message": "m", "target": "probe"}), "")
        self.assertEqual(self.fire("collaborationsend_message",
                                   {"message": "m", "target": "probe"}), "")

    def test_corrupt_files_fail_open(self):
        self.setup_meter("alpha", 5.0, 5.0)
        (self.clone / ".nsight" / "host.json").write_text("{not json")
        self.assertEqual(self.fire(), "")
        self.setup_meter("alpha", 5.0, 5.0)
        (self.clone / ".nsight" / "meters" / "alpha.json").write_text("garbage")
        self.assertEqual(self.fire(), "")
        self.assertEqual(self.fire("collaborationsend_message",
                                   {"message": "m", "target": "probe"}), "")

    def test_a_payload_without_agent_id_is_the_main_thread(self):
        # Codex's payload never carries agent_id: every call is judged as the main thread's.
        self.setup_meter("alpha", 5.0, 5.0)
        self.assertEqual(self.decision(self.fire())["permissionDecision"], "deny")


class Registration(unittest.TestCase):
    def test_registered_on_agent_and_send_message(self):
        groups = json.loads(SETTINGS.read_text())["hooks"]["PreToolUse"]
        matchers = [g.get("matcher") for g in groups for h in g["hooks"]
                    if h["command"].endswith("/hooks/guard-cost-dispatch")]
        self.assertEqual(matchers, ["Agent|SendMessage"])

    def test_executable(self):
        self.assertTrue(os.access(HOOK, os.X_OK))


if __name__ == "__main__":
    unittest.main()
