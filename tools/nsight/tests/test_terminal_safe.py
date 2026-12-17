#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent-written text reaches the operator's terminal (summary, describe, ls, the tools
notice, share's warnings): no escape sequence may reach it intact (OSC 52 writes the
clipboard, OSC 0 the window title, CSI 2J clears the screen, CSI 8m hides text), nor C1 or
bidi controls.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
NAME = "calm-wide-river"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
OSC52 = "\x1b]52;c;ZWNobyBwd25lZA==\x07"
EVIL = OSC52 + "\x1b[2J\x1b[8mhidden\x1b]0;title\x07‮\u0085"


sys.path.insert(0, str(REPO / "libexec"))
import nsight_jobs  # noqa: E402

# Shown escaped by both helpers: C1, the Arabic letter mark, zero-width and directional marks,
# line and paragraph separators, bidi embeddings and isolates, invisible operators, BOM.
INVISIBLE = "\x7f\x85\x9f؜​‎  ‮⁠⁤⁦⁩﻿"


class Helpers(unittest.TestCase):
    def test_invisible_characters_are_escaped(self):
        for f in (nsight_jobs.terminal_safe, nsight_jobs.one_line):
            for c in INVISIBLE:
                with self.subTest(f=f.__name__, c="%04x" % ord(c)):
                    out = f("a" + c + "b")
                    self.assertNotIn(c, out)
                    self.assertTrue(out.startswith("a\\") and out.endswith("b"), out)

    def test_terminal_safe_keeps_tab_and_newline_and_drops_escapes(self):
        self.assertEqual(nsight_jobs.terminal_safe("a\tb\nc" + EVIL), "a\tb\nchidden\\u202e\\x85")

    def test_one_line_escapes_tab_and_newline(self):
        self.assertEqual(nsight_jobs.one_line("a\tb\nc"), "a\\x09b\\x0ac")

    def test_one_copy(self):
        """nsight_jobs holds the only definition; a second copy would drift from it."""
        for path in [REPO / "bin" / "nsight", *(REPO / "libexec").rglob("*"),
                     *(REPO / "agent").rglob("*")]:
            if path.is_file() and path.name != "nsight_jobs.py":
                text = path.read_text(errors="replace")
                with self.subTest(path=str(path.relative_to(REPO))):
                    self.assertNotIn("def terminal_safe", text)
                    self.assertNotIn("class TerminalSafeStream", text)


class TerminalSafe(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "nsight"
        self.sessions = self.base / "sessions"
        self.clone = self.sessions / NAME
        (self.clone / ".nsight").mkdir(parents=True)
        (self.clone / ".nsight" / "goal.md").write_text("GOAL: speed %s up\n" % EVIL)
        (self.home / "sessions" / NAME).mkdir(parents=True)
        (self.home / "sessions" / NAME / "host.json").write_text(json.dumps(
            {"name": NAME, "source": "/src", "created": "2026-01-01T00:00:00Z"}))
        project = self.home / "projects" / SLUG
        project.mkdir(parents=True)
        turn = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                "message": {"model": "claude-x" + EVIL, "role": "assistant",
                            "content": [{"type": "tool_use", "name": "T" + EVIL, "input": {}}],
                            "usage": {"input_tokens": 1, "output_tokens": 1}}}
        (project / "0b6e1d2c-3f4a-4b5c-8d9e-0123456789ab.jsonl").write_text(
            json.dumps(turn) + "\n")
        self.env = dict(os.environ, NSIGHT_HOME=str(self.home), NSIGHT_SESSIONS=str(self.sessions))

    def assert_clean(self, r):
        self.assertIsNone(r.stopped)
        out = r.stdout + r.stderr
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertNotIn("‮", out)
        self.assertNotIn("\u0085", out)

    def test_summary(self):
        r = run_limited([str(REPO / "libexec" / "nsight-summary"), NAME], env=self.env, timeout=30)
        self.assertIn("speed", r.stdout, r.stderr)
        self.assert_clean(r)

    def test_ls(self):
        r = run_limited([str(REPO / "libexec" / "nsight-session-list")], env=self.env, timeout=30)
        self.assertIn("speed", r.stdout, r.stderr)
        self.assert_clean(r)

    def test_describe(self):
        r = run_limited([sys.executable, str(REPO / "agent" / "hooks" / "nsight-session-config"),
                         "--root", str(self.clone), "--operator", "describe"],
                        env=dict(self.env, NSIGHT_HOST_JSON=str(self.home / "sessions" / NAME
                                                             / "host.json")), timeout=30)
        self.assertIn("speed", r.stdout + r.stderr)
        self.assert_clean(r)


if __name__ == "__main__":
    unittest.main()
