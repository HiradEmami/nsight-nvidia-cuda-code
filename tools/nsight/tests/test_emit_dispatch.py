#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Characterization tests for agent/hooks/emit-dispatch.

The SubagentStart hook appends a `dispatch` event naming the spawned role (`of`) and
its agent_id, which the fold reads to flip the matching obligation to 'running'. It
injects NOTHING into the subagent (SubagentStart stdout would land in the subagent's
context) — its only effect is the appended log line. Fail-open: bad input / an
unknown role appends nothing and never blocks the spawn.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import git

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "agent" / "hooks" / "emit-dispatch"


class Harness:
    """A temp git repo the hook resolves .nsight/events.jsonl from (via git root)."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q")
        (self.root / ".nsight").mkdir()

    def close(self):
        self._tmp.cleanup()

    def run(self, payload):
        proc = subprocess.run(
            [sys.executable, str(HOOK)], cwd=self.root,
            input=json.dumps(payload), capture_output=True, text=True,
        )
        return proc

    def events(self):
        p = self.root / ".nsight" / "events.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


class EmitDispatchTestCase(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)


class TestEmit(EmitDispatchTestCase):
    def test_appends_dispatch_event_with_role_and_agent(self):
        proc = self.h.run({"hook_event_name": "SubagentStart",
                           "agent_type": "propose", "agent_id": "aa33f5"})
        self.assertEqual(proc.returncode, 0)
        evs = self.h.events()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev["role"], "dispatch")
        self.assertEqual((ev["outcome"], ev["agent_id"]), ({"of": "propose"}, "aa33f5"))

    def test_records_the_commit_the_role_starts_on(self):
        git(self.h.root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
             "--allow-empty", "-m", "c")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.h.root, capture_output=True,
                              text=True, check=True).stdout.strip()
        self.h.run({"agent_type": "verify", "agent_id": "v1"})
        self.assertEqual(self.h.events()[0]["outcome"]["head"], head)

    def test_tells_the_role_its_artifact_directory(self):
        # SubagentStart stdout reaches the subagent as additionalContext.
        self.h.run({"agent_type": "propose", "agent_id": "p"})
        proc = self.h.run({"agent_type": "verify", "agent_id": "x"})
        context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Your artifact directory is .nsight/artifacts/0001-verify/.", context)
        self.assertTrue((self.h.root / ".nsight/artifacts/0001-verify").is_dir())
        # A resumed worker fires SubagentStart again and keeps its first number.
        proc = self.h.run({"agent_type": "verify", "agent_id": "x"})
        self.assertIn(".nsight/artifacts/0001-verify/",
                      json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_a_role_with_no_obligation_hears_nothing(self):
        proc = self.h.run({"agent_type": "general-purpose", "agent_id": "g"})
        self.assertEqual(proc.stdout.strip(), "")

    def test_missing_agent_id_still_dispatches(self):
        self.h.run({"agent_type": "apply"})
        ev = self.h.events()[0]
        self.assertEqual(ev["outcome"]["of"], "apply")
        self.assertNotIn("agent_id", ev)

    def test_review_role_dispatches(self):
        # nsight-review dispatched as the close-out review drains review_required, so its spawn is
        # recorded too. (Run by the operator, it is the main agent and no SubagentStart fires.)
        self.h.run({"agent_type": "nsight-review", "agent_id": "r1"})
        ev = self.h.events()[0]
        self.assertEqual((ev["outcome"], ev["agent_id"]), ({"of": "nsight-review"}, "r1"))


class TestNoEmit(EmitDispatchTestCase):
    def test_unknown_role_appends_nothing(self):
        # Only the subagent-drained roles have an obligation to flip.
        proc = self.h.run({"agent_type": "nsight-notify", "agent_id": "x"})
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.h.events(), [])

    def test_missing_role_appends_nothing(self):
        self.h.run({"agent_id": "x"})
        self.assertEqual(self.h.events(), [])

    def test_malformed_payload_is_safe(self):
        proc = subprocess.run(
            [sys.executable, str(HOOK)], cwd=self.h.root, input="not json",
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.h.events(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
