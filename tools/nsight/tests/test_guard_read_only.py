#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/guard-read-only: a Codex subagent whose role definition lists neither
Edit nor Write has its apply_patch refused.
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "guard-read-only"
AGENTS = REPO_ROOT / "agent" / "subagents"


def decision(payload):
    r = subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True,
                       input=json.dumps(payload), env=dict(os.environ, NSIGHT_AGENTS_DIR=str(AGENTS)))
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout else None


def patch(role=None, tool="apply_patch"):
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool,
               "tool_input": {"command": "*** Begin Patch\n*** Add File: x\n+x\n*** End Patch"}}
    if role:
        payload.update(agent_type=role, agent_id="a1")
    return payload


class GuardReadOnly(unittest.TestCase):
    def test_the_roles_without_edit_or_write_are_refused(self):
        for role in ("propose", "verify", "adversary", "nsight-review", "nsight-notify"):
            self.assertEqual(decision(patch(role)), "deny", role)

    def test_apply_and_the_main_thread_edit(self):
        self.assertIsNone(decision(patch("apply")))
        self.assertIsNone(decision(patch()))

    def test_other_tools_and_unknown_roles_pass(self):
        self.assertIsNone(decision(patch("verify", tool="Bash")))
        self.assertIsNone(decision(patch("no-such-role")))
        self.assertIsNone(decision(patch("../etc/passwd")))


if __name__ == "__main__":
    unittest.main()
