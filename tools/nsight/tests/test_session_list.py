#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight session ls --running` lists only sessions whose agent container is up;
`--limit N` lists at most N, most recently active first.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NSIGHT = REPO / "bin" / "nsight"

# `podman ps` prints the container names in $RUNNING; anything else fails.
PODMAN = '#!/bin/sh\n[ "$1" = ps ] || exit 1\nfor n in $RUNNING; do echo "$n"; done\n'

# Oldest first: each later session's commit is a day newer.
NAMES = ["old-gray-rock", "mid-blue-lake", "new-red-hill"]


class SessionList(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home, self.sessions = self.base / "home", self.base / "sessions"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        (self.bin / "podman").write_text(PODMAN)
        (self.bin / "podman").chmod(0o755)
        for day, name in enumerate(NAMES, start=1):
            clone = self.sessions / name
            subprocess.run(["git", "init", "-q", str(clone)], check=True)
            # The source repository's commit (its base), then the session's own work.
            for msg, stamp in (("base", "2025-06-01T00:00:00Z"),
                               ("work", "2026-01-%02dT00:00:00Z" % day)):
                subprocess.run(["git", "-C", str(clone), "-c", "user.name=t", "-c",
                                "user.email=t@example.com", "commit", "-q", "--allow-empty",
                                "-m", msg], check=True,
                               env={**os.environ, "GIT_COMMITTER_DATE": stamp,
                                    "GIT_AUTHOR_DATE": stamp})
            base = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD~1"], check=True,
                                  capture_output=True, text=True).stdout.strip()
            host = self.home / "sessions" / name / "host.json"
            host.parent.mkdir(parents=True)
            host.write_text(json.dumps({"name": name, "source": "/src", "branch": "nsight/" + name,
                                        "base": base, "created": "2025-12-31T00:00:00Z"}))

    def ls(self, *args, running=""):
        return subprocess.run(["bash", str(NSIGHT), "session", "ls", *args],
                              capture_output=True, text=True, timeout=60, env={
            "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "HOME": str(self.base),
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions),
            "NSIGHT_LIBEXEC": str(REPO / "libexec"), "RUNNING": running,
            "GIT_CONFIG_NOSYSTEM": "1"})

    def listed(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        return [n for line in r.stdout.splitlines() for n in NAMES if line.startswith(n + " ")]

    def test_all_sessions_newest_first(self):
        self.assertEqual(self.listed(self.ls()), list(reversed(NAMES)))

    def test_a_session_rm_older_than_would_remove_is_listed(self):
        """A host record with no clone is a session (nsight-hostrec activity), so ls shows it."""
        host = self.home / "sessions" / "lone-dry-reed" / "host.json"
        host.parent.mkdir(parents=True)
        host.write_text(json.dumps({"name": "lone-dry-reed", "created": "2026-02-01T00:00:00Z"}))
        r = self.ls()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lone-dry-reed  (no clone: remove it with `nsight session rm lone-dry-reed`)",
                      r.stdout)

    def test_a_record_that_is_a_symlink_is_not_followed(self):
        host = self.home / "sessions" / NAMES[0] / "host.json"
        target = self.base / "elsewhere.json"
        target.write_text(host.read_text())
        host.unlink()
        host.symlink_to(target)
        r = self.ls()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(NAMES[0] + "  (corrupt metadata)", r.stdout)

    def test_running_lists_only_sessions_with_an_agent_up(self):
        r = self.ls("--running", running="nsight-old-gray-rock-agent nsight-new-red-hill-proxy")
        self.assertEqual(self.listed(r), ["old-gray-rock"])

    def test_running_with_none_up(self):
        r = self.ls("--running")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("No running sessions.", r.stdout)

    def test_limit_keeps_the_most_recent(self):
        self.assertEqual(self.listed(self.ls("--limit", "2")), ["new-red-hill", "mid-blue-lake"])

    def test_limit_applies_after_running(self):
        r = self.ls("--running", "--limit", "1",
                    running="nsight-old-gray-rock-agent nsight-mid-blue-lake-agent")
        self.assertEqual(self.listed(r), ["mid-blue-lake"])

    def test_bad_limit_is_a_usage_error(self):
        for bad in ("0", "x"):
            r = self.ls("--limit", bad)
            self.assertEqual(r.returncode, 2, r.stdout)

    def test_help_shows_the_flags(self):
        r = self.ls("--help")
        self.assertIn("--running", r.stdout)
        self.assertIn("--limit N", r.stdout)


if __name__ == "__main__":
    unittest.main()
