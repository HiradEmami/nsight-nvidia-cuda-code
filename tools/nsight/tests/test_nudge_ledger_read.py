#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for agent/hooks/nudge-ledger-read: the hook that lets the orchestrator read the raw event
ledger (.nsight/events.jsonl) and tells it, beside the result, that the workflow state comes from
nsight-frontier. It never refuses a call. Claude runs it before the call (PreToolUse), Codex after
the shell call (PostToolUse).
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "nudge-ledger-read"
SETTINGS = REPO_ROOT / "agent" / "settings.json"
LEDGER = "/home/nsight-user/.nsight-sessions/s/.nsight/events.jsonl"


def fire(tool=None, tool_input=None, stdin=None, event="PreToolUse", **extra):
    payload = {"hook_event_name": event, "session_id": "s", "tool_use_id": "t",
               "cwd": "/home/nsight-user/.nsight-sessions/s", "tool_name": tool,
               "tool_input": tool_input, **extra}
    data = stdin if stdin is not None else json.dumps(payload)
    r = subprocess.run([sys.executable, str(HOOK)], input=data, text=True, capture_output=True,
                       timeout=30)
    assert r.returncode == 0 and r.stderr == "", (r.returncode, r.stderr)
    return r.stdout


class Hook(unittest.TestCase):
    def assertNudged(self, out):
        hso = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "allow")
        self.assertNotIn("permissionDecisionReason", hso)
        text = hso["additionalContext"]
        for word in (".nsight/events.jsonl", "nsight-frontier", "nsight-summary", "render-trace"):
            self.assertIn(word, text)

    def test_read_of_the_ledger_nudges(self):
        self.assertNudged(fire("Read", {"file_path": LEDGER}))
        self.assertNudged(fire("Read", {"file_path": ".nsight/events.jsonl", "limit": 20}))

    def test_grep_on_the_ledger_nudges(self):
        self.assertNudged(fire("Grep", {"pattern": "seed", "path": LEDGER}))
        self.assertNudged(fire("Grep", {"pattern": "seed", "path": ".nsight",
                                        "glob": "events.jsonl"}))

    def test_bash_that_reads_the_ledger_nudges(self):
        for command in ("cat .nsight/events.jsonl", "tail -n 5 .nsight/events.jsonl",
                        "jq . .nsight/events.jsonl", f"wc -l {LEDGER}",
                        "grep -c dispatch .nsight/events.jsonl | head",
                        "python3 -c \"import json; [print(l) for l in "
                        "open('.nsight/events.jsonl')]\"",
                        "test -f .nsight/events.jsonl && cat .nsight/events.jsonl",
                        "if [ -f .nsight/events.jsonl ]; then tail .nsight/events.jsonl; fi"):
            with self.subTest(command=command):
                self.assertNudged(fire("Bash", {"command": command}))

    def test_bash_that_only_checks_or_lists_is_silent(self):
        for command in ("test -f .nsight/events.jsonl", "test -e .nsight/events.jsonl && echo yes",
                        "[ -f .nsight/events.jsonl ] && echo present",
                        "[[ -e .nsight/events.jsonl ]]", "ls .nsight/", "ls -l .nsight/events.jsonl",
                        "stat .nsight/events.jsonl", "git status", "nsight-frontier"):
            with self.subTest(command=command):
                self.assertEqual(fire("Bash", {"command": command}), "")

    def test_other_files_are_silent(self):
        self.assertEqual(fire("Read", {"file_path": "/repo/.nsight/session.yaml"}), "")
        self.assertEqual(fire("Read", {"file_path": "/repo/events.jsonl.bak"}), "")
        self.assertEqual(fire("Grep", {"pattern": "x", "path": "/repo/src"}), "")

    def test_a_subagents_own_call_is_silent(self):
        self.assertEqual(fire("Read", {"file_path": LEDGER}, agent_id="a1"), "")
        self.assertEqual(fire("Bash", {"command": "cat .nsight/events.jsonl"}, agent_id="a1"), "")

    def test_garbage_is_silent(self):
        for stdin in ("", "not json", "[]", "null", '{"tool_name": "Read"}',
                      '{"tool_name": "Bash", "tool_input": {"command": 3}}',
                      '{"tool_name": "Read", "tool_input": "x"}'):
            with self.subTest(stdin=stdin):
                self.assertEqual(fire(stdin=stdin), "")

    def test_it_nudges_every_time(self):
        for _ in range(2):
            self.assertNudged(fire("Read", {"file_path": LEDGER}))


class CodexPostToolUse(unittest.TestCase):
    """Codex delivers a PostToolUse hook's additionalContext, not a PreToolUse one's: the nudge
    comes after its shell call."""

    def post(self, tool_input, tool="Bash", **extra):
        return fire(tool, tool_input, event="PostToolUse", turn_id="u", model="m",
                    tool_response="{}", **extra)

    def test_a_shell_read_of_the_ledger_nudges_after_the_call(self):
        for command in ("cat .nsight/events.jsonl", f"tail -n 5 {LEDGER}",
                        "test -f .nsight/events.jsonl && cat .nsight/events.jsonl"):
            with self.subTest(command=command):
                hso = json.loads(self.post({"command": command}))["hookSpecificOutput"]
                self.assertEqual(hso["hookEventName"], "PostToolUse")
                self.assertNotIn("permissionDecision", hso)
                self.assertNotIn("permissionDecisionReason", hso)
                for word in (".nsight/events.jsonl", "nsight-frontier", "nsight-summary",
                             "render-trace"):
                    self.assertIn(word, hso["additionalContext"])

    def test_a_shell_check_or_listing_is_silent(self):
        for command in ("ls .nsight", "test -f .nsight/events.jsonl", "stat .nsight/events.jsonl",
                        "nsight-frontier"):
            with self.subTest(command=command):
                self.assertEqual(self.post({"command": command}), "")

    def test_other_tools_are_silent(self):
        self.assertEqual(self.post({"file_path": LEDGER}, tool="Read"), "")
        self.assertEqual(self.post({"input": "*** Begin Patch .nsight/events.jsonl"},
                                   tool="apply_patch"), "")
        self.assertEqual(self.post({"agent_type": "propose", "message": "cat .nsight/events.jsonl"},
                                   tool="collaborationspawn_agent"), "")

    def test_garbage_is_silent(self):
        for stdin in ('{"hook_event_name": "PostToolUse", "tool_name": "Bash"}',
                      '{"hook_event_name": "PostToolUse", "tool_name": "Bash", '
                      '"tool_input": {"command": 3}}'):
            with self.subTest(stdin=stdin):
                self.assertEqual(fire(stdin=stdin), "")


class Registration(unittest.TestCase):
    def test_registered_on_read_bash_and_grep(self):
        groups = json.loads(SETTINGS.read_text())["hooks"]["PreToolUse"]
        matchers = [g.get("matcher") for g in groups for h in g["hooks"]
                    if h["command"].endswith("/hooks/nudge-ledger-read")]
        self.assertEqual(matchers, ["Read|Bash|Grep"])

    def test_executable(self):
        self.assertTrue(os.access(HOOK, os.X_OK))


if __name__ == "__main__":
    unittest.main()
