#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight-hostrec's `source` and `mounts` actions refuse a directory in or around
the agent's reach however its path is spelled.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
NAME = "calm-wide-river"


class PathIdentity(unittest.TestCase):
    """check_source/check_host_dir compare directories by identity, not by spelling: another
    case on a case-insensitive volume, macOS's /System/Volumes/Data firmlink, a symlink chain
    all name the same directory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.sessions = self.home / ".nsight-sessions"
        self.nsight_home = self.home / ".nsight"
        self.trap = self.sessions / NAME / "trap"
        subprocess.run(["git", "init", "-q", str(self.trap)], check=True,
                       env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"))
        (self.nsight_home / "sessions" / NAME).mkdir(parents=True)
        self.env = dict(os.environ, NSIGHT_HOME=str(self.nsight_home), NSIGHT_SESSIONS=str(self.sessions),
                        HOME=str(self.home))

    def adopt(self, *args):
        return run_limited([str(REPO / "libexec" / "nsight-hostrec"), *args], env=self.env,
                           timeout=30)

    def spellings(self, path):
        """Other names of `path` this machine resolves to the same directory."""
        out = {}
        swapped = Path(str(path).replace("/.nsight-sessions/", "/.NSIGHT-SESSIONS/"))
        if swapped.exists() and swapped != path:  # a case-insensitive volume
            out["case"] = swapped
        data = Path("/System/Volumes/Data" + str(path))
        if data.exists():
            out["firmlink"] = data
        link1, link2 = self.base / "l1", self.base / "l2"
        link1.symlink_to(path.parent)
        link2.symlink_to(link1)
        out["symlink chain"] = link2 / path.name
        return out

    def test_a_source_spelled_another_way_is_still_refused(self):
        for how, spelled in self.spellings(self.trap).items():
            with self.subTest(how=how):
                r = self.adopt("source", str(spelled))
                self.assertNotEqual(r.returncode, 0, "%s accepted: %s" % (how, r.stdout))

    def test_a_mount_spelled_another_way_is_not_mounted(self):
        data = self.sessions / NAME / "data"
        data.mkdir()
        mounts = [{"host": str(p), "container": "/m%d" % i}
                  for i, p in enumerate(list(self.spellings(data).values())
                                        + [self.home, Path("/System/Volumes/Data")
                                           / str(self.home).lstrip("/")])]
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(
            json.dumps({"name": NAME, "mounts": mounts}))
        r = self.adopt("mounts", NAME)
        self.assertEqual(r.stdout, "", r.stderr)

    @unittest.skipUnless(os.path.exists("/System/Volumes/Data"), "macOS firmlinks")
    def test_the_volume_and_its_parents_are_refused(self):
        # /System/Volumes/Data holds every user's home through the firmlinks, though no
        # ancestor of the sessions dir's real path is it.
        mounts = [{"host": h, "container": "/m%d" % i} for i, h in
                  enumerate(("/System/Volumes/Data", "/System/Volumes", "/System"))]
        (self.nsight_home / "sessions" / NAME / "host.json").write_text(
            json.dumps({"name": NAME, "mounts": mounts}))
        r = self.adopt("mounts", NAME)
        self.assertEqual(r.stdout, "", r.stderr)

    @unittest.skipUnless(os.path.exists("/System/Volumes/Data"), "macOS firmlinks")
    def test_the_firmlink_form_is_exercised_here(self):
        self.assertIn("firmlink", self.spellings(self.trap))


if __name__ == "__main__":
    unittest.main()
