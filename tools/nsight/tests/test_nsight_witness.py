#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsight-witness builds a harden cycle's witness as a commit on no branch, leaving the session's
branch, index and working tree as they were.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WITNESS = REPO / "agent" / "hooks" / "nsight-witness"


class Witness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "r"
        self.git("init", "-q", str(self.repo), cwd=self._tmp.name)
        self.write("src/a.c", "v1\n")
        self.write("tests/gate.sh", "gate1\n")
        self.rejected = self.commit("the rejected code")
        self.write("src/a.c", "v2 fixed\n")
        self.commit("the fix")
        self.write("tests/gate.sh", "gate1 + new check\n")
        self.write("tests/new.case", "case\n")
        (self.repo / "tests" / "gate.sh").chmod(0o755)
        self.harden = self.commit("harden")
        self.write("wip.txt", "uncommitted\n")
        self.git("add", "wip.txt")  # staged work in the session's own index
        self.branches = self.git("branch", "--format=%(refname:short)").split()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, check=True,
                              capture_output=True, text=True,
                              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD").strip()

    def witness(self, *args):
        return subprocess.run([str(WITNESS), *args], cwd=self.repo, capture_output=True, text=True,
                              timeout=30)

    def untouched(self):
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.harden)
        self.assertEqual(self.git("diff", "--cached", "--name-only").split(), ["wip.txt"])
        self.assertEqual((self.repo / "src" / "a.c").read_text(), "v2 fixed\n")
        self.assertEqual(self.git("branch", "--format=%(refname:short)").split(), self.branches)

    def test_a_rejected_commit_carries_the_harden_commits_gate(self):
        r = self.witness("rejected", self.harden, self.rejected)
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = r.stdout.strip()
        self.assertEqual(self.git("show", sha + ":src/a.c"), "v1\n")
        self.assertEqual(self.git("show", sha + ":tests/gate.sh"), "gate1 + new check\n")
        self.assertEqual(self.git("show", sha + ":tests/new.case"), "case\n")
        self.assertIn("100755 blob", self.git("ls-tree", sha, "--", "tests/gate.sh"))
        self.assertEqual(self.git("rev-parse", sha + "^").strip(), self.rejected)
        self.untouched()

    def test_a_perturbation_is_the_harden_tree_with_the_edit_and_its_patch(self):
        edited = Path(self._tmp.name) / "a.c"
        edited.write_text("v2 broken\n")
        patch = Path(self._tmp.name) / "perturbation.patch"
        r = self.witness("perturb", self.harden, "src/a.c=%s" % edited, "--patch", str(patch))
        self.assertEqual(r.returncode, 0, r.stderr)
        sha = r.stdout.strip()
        self.assertEqual(self.git("show", sha + ":src/a.c"), "v2 broken\n")
        self.assertEqual(self.git("show", sha + ":tests/gate.sh"), "gate1 + new check\n")
        self.assertIn("+v2 broken", patch.read_text())
        self.assertEqual(self.git("rev-parse", sha + "^").strip(), self.harden)
        self.untouched()

    def test_refusals(self):
        self.assertEqual(self.witness("rejected", self.harden, "nope").returncode, 1)
        self.assertEqual(self.witness("perturb", self.harden, "src/a.c=/no/such/file").returncode, 1)
        self.assertEqual(self.witness("perturb", self.harden, "src/a.c").returncode, 1)
        self.assertEqual(self.witness("perturb", self.harden).returncode, 2)
        self.assertEqual(self.witness("bogus").returncode, 2)
        self.untouched()


if __name__ == "__main__":
    unittest.main()
