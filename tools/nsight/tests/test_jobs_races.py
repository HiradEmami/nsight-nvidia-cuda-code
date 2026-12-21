#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A broker stages a job's files from, and unpacks its results into, the agent's clone while
the agent runs (nsightbrokers.trees, on the host). Any directory there can become a symlink
between a check and the use that follows it. Each test makes that swap happen exactly at
that moment (hooking the metadata call both the old and the new code make) and checks that
no operator file is read into a job and none is written outside the clone.
"""
import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "libexec"))
import nsight_jobs  # noqa: E402
from nsightbrokers import trees  # noqa: E402

SECRET = b"operator-private-key-material"


class Races(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.clone = base / "clone"
        (self.clone / "sub").mkdir(parents=True)
        (self.clone / "sub" / "key.txt").write_bytes(b"public")
        self.secret = base / "ssh"
        self.secret.mkdir()
        (self.secret / "key.txt").write_bytes(SECRET)

    def swap_sub_for_a_link(self):
        os.rename(self.clone / "sub", self.clone / "sub.orig")
        os.symlink(self.secret, self.clone / "sub")

    def hooked(self, names, when):
        """Patch os.stat, os.lstat and os.mkdir: the first call on a path ending in one of
        `names` gives its real answer (or error), then runs `when`."""
        real = {"stat": os.stat, "lstat": os.lstat, "mkdir": os.mkdir}
        fired = []

        def hook(fn):
            def call(path, *a, **kw):
                try:
                    return fn(path, *a, **kw)
                finally:
                    if not fired and str(os.fspath(path)).endswith(names):
                        fired.append(path)
                        when()
            return call
        return mock.patch.multiple(os, **{k: hook(v) for k, v in real.items()}), fired

    def stage(self):
        """Stage sub/key.txt; what the staged tree holds (b"" when staging refused)."""
        dest = Path(self._tmp.name) / "staged"
        dest.mkdir(exist_ok=True)
        try:
            trees.stage_files(self.clone, "", ["sub/key.txt"], dest, 1 << 20)
        except (ValueError, OSError):
            pass
        return _contents(dest)

    def test_staging_reads_no_file_through_a_directory_swapped_after_the_check(self):
        patch, fired = self.hooked(("key.txt",), self.swap_sub_for_a_link)
        with patch:
            data = self.stage()
        self.assertTrue(fired)
        self.assertNotIn(SECRET[:6], data)

    def test_staging_reads_no_file_swapped_for_a_link_after_the_check(self):
        def swap_file():
            os.rename(self.clone / "sub" / "key.txt", self.clone / "sub" / "key.orig")
            os.symlink(self.secret / "key.txt", self.clone / "sub" / "key.txt")
        patch, fired = self.hooked(("key.txt",), swap_file)
        with patch:
            data = self.stage()
        self.assertTrue(fired)
        self.assertNotIn(SECRET[:6], data)

    def result_tar(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, body in (("out/a/f.txt", b"result"),):
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        path = Path(self._tmp.name) / "r.tgz"
        path.write_bytes(buf.getvalue())
        return path

    def test_unpack_writes_nothing_through_a_directory_swapped_after_the_check(self):
        (self.clone / "out" / "a").mkdir(parents=True)
        victim = Path(self._tmp.name) / "victim"
        victim.mkdir()

        def swap_out():
            os.rename(self.clone / "out" / "a", self.clone / "out" / "a.orig")
            os.symlink(victim, self.clone / "out" / "a")
        patch, fired = self.hooked(("/a", "out/a", "a"), swap_out)
        with patch:
            try:
                trees.extract_results(self.result_tar(), self.clone, "out", 1 << 30)
            except (ValueError, OSError, nsight_jobs.ProtocolError):
                pass
        self.assertTrue(fired)
        self.assertEqual(list(victim.iterdir()), [])

    def test_honest_staging_and_unpack(self):
        self.assertEqual(self.stage(), b"public")
        written = trees.extract_results(self.result_tar(), self.clone, "out", 1 << 30)
        self.assertEqual(written, ["out/a/f.txt"])
        self.assertEqual((self.clone / "out" / "a" / "f.txt").read_bytes(), b"result")


def _contents(root):
    """Every regular file's bytes under `root`, symlinks not followed."""
    out = b""
    for dirpath, _, names in os.walk(root):
        for name in sorted(names):
            path = os.path.join(dirpath, name)
            if not os.path.islink(path) and os.path.isfile(path):
                out += Path(path).read_bytes()
    return out


if __name__ == "__main__":
    unittest.main()
