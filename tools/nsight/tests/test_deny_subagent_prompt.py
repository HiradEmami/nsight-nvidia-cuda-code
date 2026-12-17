#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for agent/hooks/deny-subagent-prompt.

A PermissionRequest hook: denies at once a prompt raised by a subagent (payload has
agent_id), says nothing for the main agent, and fails open on bad input.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "agent" / "hooks" / "deny-subagent-prompt"


def run(stdin):
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True)


class DenySubagentPrompt(unittest.TestCase):
    def test_subagent_prompt_is_denied(self):
        payload = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                   "agent_id": "ac8de1c392c6d3c18", "agent_type": "verify"}
        r = run(json.dumps(payload))
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PermissionRequest")
        self.assertEqual(out["decision"]["behavior"], "deny")
        self.assertIn("literal absolute path", out["decision"]["message"])

    def test_main_agent_prompt_is_left_alone(self):
        r = run(json.dumps({"hook_event_name": "PermissionRequest", "tool_name": "Bash"}))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_bad_input_fails_open(self):
        for bad in ("", "not json", "[]", "null"):
            r = run(bad)
            self.assertEqual((r.returncode, r.stdout), (0, ""), bad)


if __name__ == "__main__":
    unittest.main()
