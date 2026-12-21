#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight_podman.py: the podman version Nsight AI Agent needs."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_podman as pm  # noqa: E402


class Problem(unittest.TestCase):
    def test_a_podman_that_is_new_enough_has_no_problem(self):
        for line in ("podman version 4.9.0", "podman version 4.9.3", "podman version 5.4.2",
                     "podman version 5.0.0-dev", "podman version 10.0.0", "podman version 4.10.1"):
            with self.subTest(line):
                self.assertIsNone(pm.problem(line))

    def test_an_older_one_is_named_with_what_is_needed_and_where_to_get_it(self):
        for line, found in (("podman version 3.4.4", "3.4.4"), ("podman version 4.8.3", "4.8.3"),
                            ("podman version 4.3.1-dev", "4.3.1"), ("podman version 4.2", "4.2.0")):
            with self.subTest(line):
                said = pm.problem(line)
                self.assertIn("podman %s " % found, said)
                self.assertIn("4.9", said)
                self.assertIn("https://podman.io/docs/installation", said)
                self.assertNotIn("\n", said)

    def test_a_version_that_cannot_be_read_is_not_refused(self):
        for line in ("", "podman", "docker version 3.4.4 emulating podman", None):
            with self.subTest(line):
                self.assertIsNone(pm.problem(line))


def podman(directory, says, rc=0):
    path = Path(directory) / "podman"
    path.write_text("#!/bin/sh\necho '%s'\nexit %d\n" % (says, rc))
    path.chmod(0o755)
    return str(path)


class Command(unittest.TestCase):
    def check(self, *argv):
        return subprocess.run([sys.executable, str(REPO / "libexec" / "nsight_podman.py"), *argv],
                              capture_output=True, text=True)

    def test_an_old_podman_is_refused_in_one_line(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.check("check", podman(d, "podman version 3.4.4"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        self.assertTrue(r.stderr.startswith("nsight: podman 3.4.4 is older than the 4.9"))

    def test_a_new_podman_passes_quietly(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.check("check", podman(d, "podman version 4.9.3"))
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_no_podman_is_left_to_the_other_checks(self):
        r = self.check("check", "/nonexistent/podman")
        self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_usage(self):
        self.assertEqual(self.check().returncode, 2)
        self.assertEqual(self.check("nope").returncode, 2)


if __name__ == "__main__":
    unittest.main()
