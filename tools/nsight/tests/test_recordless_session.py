#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A session directory without a host record ($NSIGHT_HOME/sessions/<name>/host.json): every
command that needs the record refuses it with one plain error, its clone's .nsight/host.json is
never read, `nsight session ls` lists it with that error and `nsight session rm` removes it.
"""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import configure_provider, fake_programs, installed_libexec, logging_podman

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"
NAME = "calm-wide-river"
SLUG = "-home-nsight-user--nsight-sessions-" + NAME
ERROR = ("session '%s' has no host record (%%s); its create did not finish: "
         "remove it with `nsight session rm %s`" % (NAME, NAME))

class RecordlessSession(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.base = base
        self.home, self.sessions = base / "home", base / "sessions"
        self.bin, self.log = base / "bin", base / "podman.log"
        fake_programs(self.bin, podman=logging_podman())
        self.clone = self.sessions / NAME
        (self.clone / ".nsight").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        # What a session from an older nsight holds: its record in the clone only.
        self.src = base / "src"
        self.src.mkdir()
        (self.clone / ".nsight" / "host.json").write_text(json.dumps(
            {"name": NAME, "source": str(self.src), "branch": "nsight/" + NAME}))
        (self.home / "projects" / SLUG).mkdir(parents=True)
        configure_provider(self.home)
        self.libexec = installed_libexec(base)
        self.host_json = self.home / "sessions" / NAME / "host.json"

    def nsight(self, *args, stdin=""):
        return subprocess.run(["bash", str(NSIGHT), *args], capture_output=True, text=True,
                              input=stdin, timeout=60, cwd=self.base, env={
            "PATH": "%s:/usr/bin:/bin" % self.bin, "HOME": str(self.base),
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_LIBEXEC": str(self.libexec), "PODMAN_LOG": str(self.log)})

    def test_every_command_that_needs_the_record_refuses_it_plainly(self):
        commands = [("session", "resume", NAME), ("session", "accept", NAME),
                    ("session", "review", NAME), ("session", "summary", NAME),
                    ("session", "config", NAME), ("session", "alias", NAME, "my-alias"),
                    ("session", "share", NAME, str(self.base)),
                    ("session", "inject", NAME, str(self.src)),
                    ("session", "allowurl", NAME, "example.com"),
                    ("session", "rejecturl", NAME, "example.com")]
        for args in commands:
            with self.subTest(command=" ".join(args[:2])):
                r = self.nsight(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.stderr, "nsight: %s\n" % (ERROR % self.host_json))
                self.assertNotIn("Traceback", r.stdout + r.stderr)
                self.assertFalse(self.host_json.exists())
        self.assertFalse(self.log.exists(), self.log.read_text() if self.log.exists() else "")

    def test_ls_lists_it_with_the_error(self):
        r = subprocess.run([str(REPO / "libexec" / "nsight-session-list")], capture_output=True,
                           text=True, timeout=60, env={
            "PATH": "/usr/bin:/bin", "HOME": str(self.base), "NSIGHT_HOME": str(self.home),
            "NSIGHT_SESSIONS": str(self.sessions)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("%s  (no host record: its create did not finish; remove it with "
                      "`nsight session rm %s`)" % (NAME, NAME), r.stdout)
        self.assertNotIn(str(self.src), r.stdout)
        self.assertNotIn("Traceback", r.stderr)

    def test_rm_removes_it(self):
        r = self.nsight("session", "rm", "--yes", NAME)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.clone.exists())
        self.assertFalse((self.home / "projects" / SLUG).exists())
        self.assertFalse((self.home / "sessions" / NAME).exists())
        self.assertNotIn("Traceback", r.stderr)
        r = self.nsight("session", "ls")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nsight session create <repo-path> --environment <image>", r.stdout)

    def test_rm_older_than_removes_it(self):
        old = time.time() - 7200
        os.utime(self.clone, (old, old))
        r = self.nsight("session", "rm", "--older-than", "1h", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(NAME, r.stdout)
        self.assertFalse(self.clone.exists())


if __name__ == "__main__":
    unittest.main()
