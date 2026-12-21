#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight_proc.broker_pid: a session's running broker found from its pid file and its
command line, through /proc or, without it, `ps`.

Run: uv run python -m unittest tests.test_nsight_proc
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.limits import track

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_proc  # noqa: E402


class BrokerPid(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)
        # The child says it is running before the tests read its command line: Popen returns
        # while exec may still be filling it in, when /proc/<pid>/cmdline reads empty.
        self.proc = track(subprocess.Popen(
            [sys.executable, "-c", "import time; print(flush=True); time.sleep(60)",
             "--session", "s1", "x-broker"], stdout=subprocess.PIPE))
        self.addCleanup(self.proc.stdout.close)
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.kill)
        self.proc.stdout.readline()
        (self.state / "broker.pid").write_text("%d\n" % self.proc.pid)

    def test_finds_by_session_and_script_with_proc_or_ps(self):
        for proc in (nsight_proc.PROC, "/nonexistent-proc"):  # the second forces `ps`
            with self.subTest(proc=proc), mock.patch.object(nsight_proc, "PROC", proc):
                self.assertEqual(nsight_proc.broker_pid(self.state, "s1", "x-broker"),
                                 self.proc.pid)
                self.assertIsNone(nsight_proc.broker_pid(self.state, "s2", "x-broker"))
                self.assertIsNone(nsight_proc.broker_pid(self.state, "s1", "y-broker"))

    def test_a_live_pid_that_is_not_the_broker_is_not_found(self):
        (self.state / "broker.pid").write_text("%d\n" % os.getpid())  # a reused pid
        self.assertIsNone(nsight_proc.broker_pid(self.state, "s1", "x-broker"))

    def test_eperm_counts_as_alive_then_the_command_line_decides(self):
        with mock.patch.object(nsight_proc.os, "kill", side_effect=PermissionError):
            self.assertEqual(nsight_proc.broker_pid(self.state, "s1", "x-broker"), self.proc.pid)
            (self.state / "broker.pid").write_text("%d\n" % os.getpid())
            self.assertIsNone(nsight_proc.broker_pid(self.state, "s1", "x-broker"))

    def test_dead_or_garbage_pid(self):
        self.proc.kill()
        self.proc.wait()
        self.assertIsNone(nsight_proc.broker_pid(self.state, "s1", "x-broker"))
        (self.state / "broker.pid").write_text("junk")
        self.assertIsNone(nsight_proc.broker_pid(self.state, "s1", "x-broker"))
        self.assertIsNone(nsight_proc.broker_pid(self.state / "none", "s1", "x-broker"))


if __name__ == "__main__":
    unittest.main()
