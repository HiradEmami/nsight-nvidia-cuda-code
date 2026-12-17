#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for tests/run's SUITE arguments: one that is not a directory of tests is an error
naming it, not a silent pass with nothing run."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN = REPO_ROOT / "tests" / "run"


def run(*args):
    # tests/run wants a python3 with pydantic: this one.
    env = dict(os.environ, PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    return subprocess.run([str(RUN), *args], capture_output=True, text=True, timeout=120,
                          cwd=REPO_ROOT, env=env)


class SuiteArguments(unittest.TestCase):
    def assertRefused(self, r, *words):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        for word in words:
            self.assertIn(word, r.stderr)
        self.assertNotIn("0 modules", r.stdout + r.stderr)

    def test_a_suite_that_does_not_exist_is_refused(self):
        self.assertRefused(run("tests/nope"), "no such suite", "tests/nope")

    def test_a_file_is_not_a_suite(self):
        self.assertRefused(run("tests/test_run_suite_args.py"), "no such suite",
                           "tests/test_run_suite_args.py")

    def test_a_directory_with_no_tests_is_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertRefused(run(empty), "no test_*.py", empty)

    def test_a_bad_suite_among_good_ones_stops_the_run(self):
        r = run("tests", "tests/nope")
        self.assertRefused(r, "tests/nope")
        self.assertNotIn("ok ", r.stdout)  # nothing ran

    def test_a_directory_of_tests_runs(self):
        with tempfile.TemporaryDirectory() as suite:
            Path(suite, "test_one.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
            r = run(suite)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 modules, 0 failed, 1 suites", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
