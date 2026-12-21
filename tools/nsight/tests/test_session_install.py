#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsight-session-install clones the operator's source and scaffolds .nsight/ in it, with real
repositories, without a container or model. A source that tracks .nsight (a symlink to somewhere
else, say) must not make the scaffolding write there.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
GITENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
              GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
              GIT_COMMITTER_EMAIL="t@e")


class Install(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.src = self.base / "src"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.src)], check=True, env=GITENV)
        (self.src / "a").write_text("a")
        self.victim = self.base / "victim"
        self.victim.mkdir()

    def commit(self):
        subprocess.run(["git", "-C", str(self.src), "add", "-A"], check=True, env=GITENV)
        subprocess.run(["git", "-C", str(self.src), "commit", "-qm", "x"], check=True, env=GITENV)

    def install(self):
        return run_limited([str(REPO / "libexec" / "nsight-session-install"), str(self.src),
                            "abc-def-ghi"], timeout=60, env=dict(
            GITENV, NSIGHT_SESSIONS=str(self.base / "sessions"), NSIGHT_HOME=str(self.base / "home")))

    def test_a_tracked_dot_nsight_symlink_is_refused(self):
        (self.src / ".nsight").symlink_to(self.victim)
        self.commit()
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(".nsight", r.stderr)
        self.assertEqual(list(self.victim.iterdir()), [])

    def test_a_tracked_dot_nsight_directory_is_refused(self):
        (self.src / ".nsight").mkdir()
        (self.src / ".nsight" / "x").write_text("x")
        self.commit()
        r = self.install()
        self.assertNotEqual(r.returncode, 0)

    def test_an_honest_source(self):
        self.commit()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.base / "sessions" / "abc-def-ghi" / ".nsight" / "context").is_dir())


INSTALL = Path(__file__).resolve().parents[1] / "libexec" / "nsight-session-install"


class SessionInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = dict(os.environ, NSIGHT_SESSIONS=str(self.root / "sessions"),
                        NSIGHT_HOME=str(self.root / "nsight-home"),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_TERMINAL_PROMPT="0")
        self.origin = self.root / "origin"
        self.git(self.root, "init", "-q", "--initial-branch=main", str(self.origin))
        self.git(self.origin, "config", "user.name", "Test")
        self.git(self.origin, "config", "user.email", "test@example.invalid")
        (self.origin / "kernel.txt").write_text("original\n")
        self.git(self.origin, "add", "kernel.txt")
        self.git(self.origin, "commit", "-qm", "Original source")
        self.original = self.git(self.origin, "rev-parse", "HEAD")

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], env=self.env,
                              text=True, capture_output=True, check=True).stdout.strip()

    def install(self, source, name, base=""):
        subprocess.run(["bash", str(INSTALL), str(source), name, "", "", base],
                       env=self.env, text=True, capture_output=True, check=True)
        return self.root / "sessions" / name

    def test_shared_source_objects_are_available_without_host_origin(self):
        source = self.root / "shared source"
        self.git(self.root, "clone", "--shared", str(self.origin), str(source))
        self.assertTrue((source / ".git/objects/info/alternates").is_file())
        session = self.install(source, "shared-session")

        # A host-only path is unavailable inside the agent container. Moving our
        # temporary origin reproduces that without deleting any real repository.
        self.origin.rename(self.root / "unavailable-origin")
        self.assertEqual(self.git(session, "show", "HEAD:kernel.txt"), "original")
        self.assertEqual(self.git(session, "rev-parse", "HEAD"), self.original)
        self.git(session, "fsck", "--connectivity-only")
        self.assertFalse((session / ".git/objects/info/alternates").exists())

    def test_default_and_explicit_base_keep_session_metadata(self):
        self.git(self.origin, "branch", "original")
        (self.origin / "kernel.txt").write_text("updated\n")
        self.git(self.origin, "commit", "-qam", "Updated source")
        latest = self.git(self.origin, "rev-parse", "HEAD")
        for base, expected in (("", latest), ("original", self.original)):
            with self.subTest(base=base):
                name = "default-session" if not base else "base-session"
                session = self.install(self.origin, name, base)
                self.assertEqual(self.git(session, "rev-parse", "HEAD"), expected)
                self.assertEqual(self.git(session, "branch", "--show-current"), "nsight/" + name)
                self.assertEqual(self.git(session, "status", "--porcelain"), "")
                metadata = json.loads((self.root / "nsight-home/sessions" / name / "host.json").read_text())
                self.assertEqual(metadata["base"], base or "main")
                self.assertEqual(metadata["branch"], "nsight/" + name)


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
