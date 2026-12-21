#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight session inject` (libexec/nsight-session-inject) copies operator files into a session
clone the agent can write: it must never write through a symlink the agent planted (in the
destination path, at .git/info or at .git/info/exclude), and still copy like `rsync -a`.
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.limits import run_limited

REPO = Path(__file__).resolve().parent.parent
INJECT = REPO / "libexec" / "nsight-session-inject"
NAME = "calm-wide-river"


class Inject(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.base = base
        self.home, self.sessions = base / "home", base / "sessions"
        self.clone = self.sessions / NAME
        (self.clone / ".git" / "info").mkdir(parents=True)
        self.exclude = self.clone / ".git" / "info" / "exclude"
        self.exclude.write_text(".nsight/\n")
        host = self.home / "sessions" / NAME / "host.json"
        host.parent.mkdir(parents=True)
        host.write_text(json.dumps({"name": NAME}))
        # The operator's assets.
        self.src = base / "assets"
        (self.src / "sub").mkdir(parents=True)
        (self.src / "a.bin").write_text("A")
        (self.src / "sub" / "b.bin").write_text("B")
        (self.src / "sub" / "run.sh").write_text("#!/bin/sh\n")
        (self.src / "sub" / "run.sh").chmod(0o755)
        (self.src / "link").symlink_to("a.bin")
        # Somewhere the agent must not reach.
        self.victim = base / "victim"
        self.victim.mkdir()
        (self.victim / "a.bin").write_text("precious")
        (self.victim / "secret").write_text("precious")

    def inject(self, src, dest=None):
        argv = [str(INJECT), NAME, str(src)] + ([dest] if dest is not None else [])
        # Limited: a deep tree, a FIFO, a large source end fast (tests.limits).
        return run_limited(argv, timeout=60, env={
            "PATH": os.environ["PATH"], "HOME": str(self.base),
            "NSIGHT_HOME": str(self.home), "NSIGHT_SESSIONS": str(self.sessions)})

    def assert_victim_untouched(self):
        self.assertEqual(sorted(p.name for p in self.victim.iterdir()), ["a.bin", "secret"])
        self.assertEqual((self.victim / "a.bin").read_text(), "precious")
        self.assertEqual((self.victim / "secret").read_text(), "precious")

    # ── honest use ──
    def test_a_directory_is_copied_like_rsync_a(self):
        r = self.inject(self.src, "data/vectors")
        self.assertEqual(r.returncode, 0, r.stderr)
        dest = self.clone / "data" / "vectors"
        self.assertEqual((dest / "a.bin").read_text(), "A")
        self.assertEqual((dest / "sub" / "b.bin").read_text(), "B")
        self.assertTrue(os.access(dest / "sub" / "run.sh", os.X_OK))
        self.assertEqual(os.readlink(dest / "link"), "a.bin")
        self.assertEqual(self.exclude.read_text().split(), [".nsight/", "data/vectors"])
        self.assertIn("Injected assets", r.stdout)
        # Again, into what is there: merged, overwritten, nothing deleted; excluded once.
        (dest / "mine").write_text("kept")
        (self.src / "a.bin").write_text("A2")
        r = self.inject(self.src, "data/vectors")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((dest / "a.bin").read_text(), "A2")
        self.assertEqual((dest / "mine").read_text(), "kept")
        self.assertEqual(self.exclude.read_text().split(), [".nsight/", "data/vectors"])

    def test_a_file_goes_to_its_name_or_into_an_existing_directory(self):
        r = self.inject(self.src / "a.bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.clone / "a.bin").read_text(), "A")
        r = self.inject(self.src / "a.bin", "deep/x.bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.clone / "deep" / "x.bin").read_text(), "A")
        (self.clone / "into").mkdir()
        r = self.inject(self.src / "a.bin", "into")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.clone / "into" / "a.bin").read_text(), "A")

    def test_a_source_that_is_a_symlink_to_a_directory_is_copied_by_content(self):
        # The source is the operator's own tree: its top-level link is followed, never a link
        # inside the clone.
        link = self.base / "assets-link"
        link.symlink_to(self.src)
        r = self.inject(link, "data")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.clone / "data").is_symlink())
        self.assertEqual((self.clone / "data" / "sub" / "b.bin").read_text(), "B")
        flink = self.base / "a-link"
        flink.symlink_to(self.src / "a.bin")
        r = self.inject(flink, "f.bin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.clone / "f.bin").is_symlink())
        self.assertEqual((self.clone / "f.bin").read_text(), "A")

    def test_a_very_deep_source_is_a_clear_error(self):
        deep = self.base / "deep"
        deep.mkdir()
        fd = os.open(deep, os.O_RDONLY)
        for _ in range(1100):  # deeper than Python's recursion limit
            os.mkdir("d", dir_fd=fd)
            nfd = os.open("d", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        os.close(fd)
        self.addCleanup(self.remove_deep, deep)
        r = self.inject(deep, "deep")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("too deep", r.stderr)

    @staticmethod
    def remove_deep(top):
        """Remove the deep chain iteratively (moving each level up), whatever rmtree can do."""
        while True:
            inner = top / "d"
            if not inner.exists():
                break
            tmp = top.parent / ("x" + os.urandom(4).hex())
            inner.rename(tmp)
            if (tmp / "d").exists():
                (tmp / "d").rename(top / "d")
            os.rmdir(tmp)
        top.rmdir()

    def test_dest_must_stay_inside_the_session(self):
        for bad in ("/etc/x", "../x", "a/../../x", ".."):
            r = self.inject(self.src / "a.bin", bad)
            self.assertNotEqual(r.returncode, 0, bad)
        self.assert_victim_untouched()

    def test_no_session_no_copy(self):
        (self.home / "sessions" / NAME / "host.json").unlink()
        r = self.inject(self.src / "a.bin")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not found", r.stderr)

    # ── what the agent plants ──
    def test_a_symlinked_dest_directory(self):
        (self.clone / "data").symlink_to(self.victim)
        r = self.inject(self.src, "data")
        self.assertNotEqual(r.returncode, 0)
        self.assert_victim_untouched()

    def test_a_symlinked_parent(self):
        (self.clone / "data").symlink_to(self.victim)
        r = self.inject(self.src, "data/vectors")
        self.assertNotEqual(r.returncode, 0)
        self.assert_victim_untouched()
        self.assertFalse((self.victim / "vectors").exists())

    def test_a_symlinked_dest_file(self):
        (self.clone / "a.bin").symlink_to(self.victim / "a.bin")
        r = self.inject(self.src / "a.bin")
        self.assertEqual(r.returncode, 0, r.stderr)  # the link is replaced, not written through
        self.assert_victim_untouched()
        self.assertEqual((self.clone / "a.bin").read_text(), "A")
        self.assertFalse((self.clone / "a.bin").is_symlink())

    def test_a_symlink_inside_an_existing_dest_directory(self):
        (self.clone / "data").mkdir()
        (self.clone / "data" / "sub").symlink_to(self.victim)  # src has sub/ too
        r = self.inject(self.src, "data")
        self.assertNotEqual(r.returncode, 0)
        self.assert_victim_untouched()

    def test_a_symlinked_git_info(self):
        os.remove(self.exclude)
        os.rmdir(self.clone / ".git" / "info")
        (self.clone / ".git" / "info").symlink_to(self.victim)
        (self.victim / "exclude").write_text("precious")
        r = self.inject(self.src / "a.bin")
        self.assertEqual((self.victim / "exclude").read_text(), "precious", r.stderr)
        self.assertEqual((self.clone / "a.bin").read_text(), "A")

    def test_a_symlinked_exclude(self):
        os.remove(self.exclude)
        self.exclude.symlink_to(self.victim / "secret")
        r = self.inject(self.src / "a.bin")
        self.assert_victim_untouched()
        self.assertEqual((self.clone / "a.bin").read_text(), "A", r.stderr)

    def test_a_symlinked_dot_git(self):
        (self.victim / "info").mkdir()
        (self.victim / "info" / "exclude").write_text("precious")
        os.remove(self.exclude)
        os.rmdir(self.clone / ".git" / "info")
        os.rmdir(self.clone / ".git")
        (self.clone / ".git").symlink_to(self.victim)
        r = self.inject(self.src / "a.bin")
        self.assertEqual((self.victim / "info" / "exclude").read_text(), "precious", r.stderr)

    def test_a_fifo_exclude_does_not_hang(self):
        os.remove(self.exclude)
        os.mkfifo(self.exclude)
        r = self.inject(self.src / "a.bin")  # the 60 s timeout would raise
        self.assertEqual((self.clone / "a.bin").read_text(), "A", r.stderr)


if __name__ == "__main__":
    unittest.main()
