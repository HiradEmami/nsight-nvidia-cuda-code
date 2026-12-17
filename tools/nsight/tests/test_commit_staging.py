#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A `--commit` tree is staged from the clone's object store (nsightbrokers.trees.stage_commit):
exactly the files its build is keyed by (commit_entries), whatever git attributes the commit or
the agent-writable .git/info/attributes give them.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
from nsightbrokers import trees  # noqa: E402


class CommitStaging(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.clone = self.base / "clone"
        self.git("init", "-q", str(self.clone), cwd=self.base)
        files = {"src/a.c": "int main() { return 0; }\n", "tests/test_a.py": "assert 1\n",
                 "VERSION": "version: $Format:%h$\n", "notes.txt": "line1\nline2\n",
                 "id.c": "/* $Id$ */\n", ".nsight/goal.md": "GOAL: x\n", "out/old.log": "x\n",
                 ".gitattributes": "/tests export-ignore\nVERSION export-subst\nid.c ident\n"}
        for rel, text in files.items():
            (self.clone / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.clone / rel).write_text(text)
        (self.clone / "src" / "a.c").chmod(0o755)
        os.symlink("src/a.c", self.clone / "link")
        self.git("add", "-A", "-f")
        self.git("commit", "-qm", "c")
        self.sha = self.git("rev-parse", "HEAD").strip()
        # The agent writes the clone's .git: an attribute there must change nothing staged.
        (self.clone / ".git" / "info" / "attributes").write_text("notes.txt eol=crlf\n* export-ignore\n")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              cwd=cwd or self.clone, check=True, capture_output=True, text=True).stdout

    def stage(self, max_bytes=1 << 30):
        dest = self.base / ("stage-%d" % len(list(self.base.glob("stage-*"))))
        dest.mkdir()
        return dest, trees.stage_commit(str(self.clone), self.sha, str(dest), "out", max_bytes)

    def test_the_staged_tree_is_the_keyed_tree_whatever_the_attributes_say(self):
        dest, count = self.stage()
        keyed = trees.commit_entries(str(self.clone), self.sha, "out")
        self.assertEqual(trees.entries(str(dest)), keyed)
        self.assertEqual(count, len(keyed))
        self.assertEqual((dest / "tests" / "test_a.py").read_text(), "assert 1\n")  # export-ignore
        self.assertEqual((dest / "VERSION").read_text(), "version: $Format:%h$\n")  # export-subst
        self.assertEqual((dest / "id.c").read_text(), "/* $Id$ */\n")                # ident
        self.assertEqual((dest / "notes.txt").read_bytes(), b"line1\nline2\n")       # eol
        self.assertEqual(os.readlink(dest / "link"), "src/a.c")
        self.assertEqual((dest / "src" / "a.c").stat().st_mode & 0o777, 0o755)
        self.assertFalse((dest / ".nsight").exists())
        self.assertFalse((dest / "out").exists())

    def test_a_commit_over_the_byte_cap_is_refused_before_anything_is_written(self):
        with self.assertRaises(ValueError) as e:
            self.stage(max_bytes=10)
        self.assertIn("more than 10 bytes", str(e.exception))
        self.assertEqual(list((self.base / "stage-0").iterdir()), [])

    def test_a_name_that_is_no_commit_is_refused(self):
        dest = self.base / "x"
        dest.mkdir()
        with self.assertRaises(ValueError):
            trees.stage_commit(str(self.clone), "f" * 40, str(dest), "out", 1 << 30)


if __name__ == "__main__":
    unittest.main()
