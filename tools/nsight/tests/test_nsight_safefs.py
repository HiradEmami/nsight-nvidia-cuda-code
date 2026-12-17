#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight_safefs.py (fd-based copying that never follows symlinks)."""
import os
import signal
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import nsight_safefs as fs  # noqa: E402
from tests.limits import isolated  # noqa: E402



def alarm_guard(test, seconds):
    """Fail `test` (not the whole run) when it takes more than `seconds`."""
    def expired(signum, frame):
        raise TimeoutError("the test took more than %d s" % seconds)
    old = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    test.addCleanup(signal.signal, signal.SIGALRM, old)
    test.addCleanup(signal.alarm, 0)

class SafeFsTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        r = Path(d.name).resolve()
        self.src, self.dst, self.host = r / "src", r / "dst", r / "host"
        for p in (self.src, self.dst, self.host):
            p.mkdir()
        (self.host / "secret").write_text("TOP")
        self.sfd, self.dfd = fs.open_root(self.src), fs.open_root(self.dst)
        self.addCleanup(os.close, self.sfd)
        self.addCleanup(os.close, self.dfd)

    def test_copy_file_keeps_mode_and_mtime(self):
        (self.src / "d").mkdir()
        f = self.src / "d/f"
        f.write_text("hello")
        os.chmod(f, 0o750)
        os.utime(f, (1000, 2000))
        self.assertEqual(fs.copy_entry(self.sfd, "d/f", self.dfd, "d/f", 100), 5)
        g = self.dst / "d/f"
        self.assertEqual(g.read_text(), "hello")
        self.assertEqual(stat.S_IMODE(g.stat().st_mode), 0o750)
        self.assertEqual(int(g.stat().st_mtime), 2000)
        self.assertEqual([p.name for p in (self.dst / "d").iterdir()], ["f"])

    def test_symlink_recreated(self):
        os.symlink("../x", self.src / "l")
        self.assertEqual(fs.copy_entry(self.sfd, "l", self.dfd, "l", 0), 0)
        self.assertEqual(os.readlink(self.dst / "l"), "../x")

    def test_over_budget(self):
        (self.src / "f").write_text("x" * 10)
        with self.assertRaises(ValueError):
            fs.copy_entry(self.sfd, "f", self.dfd, "f", 9)
        self.assertEqual(list(self.dst.iterdir()), [])

    @isolated()  # a regression would hang the runner itself
    def test_fifo_skipped(self):
        os.mkfifo(self.src / "p")
        self.assertIsNone(fs.copy_entry(self.sfd, "p", self.dfd, "p", 10))
        self.assertEqual(fs.lstat_entry(self.sfd, "p"), (None, 0))

    def test_symlinked_components_refused(self):
        os.symlink(self.host, self.src / "d")
        with self.assertRaises(ValueError):
            fs.lstat_entry(self.sfd, "d/secret")
        (self.src / "f").write_text("x")
        os.symlink(self.host, self.dst / "o")
        with self.assertRaises(ValueError):
            fs.copy_entry(self.sfd, "f", self.dfd, "o/f", 10)
        self.assertEqual(os.listdir(self.host), ["secret"])

    def test_final_symlink_replaced_not_followed(self):
        (self.src / "f").write_text("NEW")
        os.symlink(self.host / "secret", self.dst / "f")
        fs.copy_entry(self.sfd, "f", self.dfd, "f", 10)
        self.assertEqual((self.host / "secret").read_text(), "TOP")
        self.assertEqual((self.dst / "f").read_text(), "NEW")

    def test_dir_at_destination_name_cleans_tmp(self):
        (self.src / "f").write_text("x")
        (self.dst / "f").mkdir()
        with self.assertRaises(ValueError):
            fs.copy_entry(self.sfd, "f", self.dfd, "f", 10)
        self.assertEqual([p.name for p in self.dst.iterdir()], ["f"])

    def test_bad_paths(self):
        for rel in ("", "/abs", "../x", "a/../b"):
            with self.assertRaises(ValueError):
                fs.lstat_entry(self.sfd, rel)
        with self.assertRaises(ValueError):
            fs.lstat_entry(self.sfd, "missing")

    @isolated()  # a regression would hang the runner itself
    def test_read_small(self):
        (self.src / "rc").write_text("12345678")
        self.assertEqual(fs.read_small(self.sfd, "rc", 4), b"1234")
        os.symlink(self.host / "secret", self.src / "l")
        with self.assertRaises(ValueError):
            fs.read_small(self.sfd, "l", 10)
        os.mkfifo(self.src / "p")
        with self.assertRaises(ValueError):
            fs.read_small(self.sfd, "p", 10)


class CopyTreeCost(unittest.TestCase):
    """copy_tree charges every entry (empty files and directories cost inodes and time),
    and stops at an entry cap."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.src = Path(self._tmp.name) / "src"
        self.dst = Path(self._tmp.name) / "dst"
        (self.src / "d").mkdir(parents=True)
        self.dst.mkdir()
        for i in range(100):
            (self.src / "d" / ("e%d" % i)).write_bytes(b"")

    def copy(self, budget):
        s, d = fs.open_root(self.src), fs.open_root(self.dst)
        try:
            return fs.copy_tree(s, d, budget)
        finally:
            os.close(s)
            os.close(d)

    def test_empty_entries_are_charged(self):
        with self.assertRaises(ValueError):
            self.copy(10 * 4096)  # 100 empty files would cost nothing before

    def test_the_entry_cap(self):
        with unittest.mock.patch.object(fs, "_MAX_COPY_ENTRIES", 50):
            with self.assertRaisesRegex(ValueError, "more than 50"):
                self.copy(1 << 40)

    def test_an_honest_tree_still_copies(self):
        self.assertGreater(self.copy(1 << 30), 0)
        self.assertEqual(len(list((self.dst / "d").iterdir())), 100)


class RemoveTreeTests(unittest.TestCase):
    """remove_tree: a tree a job wrote goes, whatever modes it set; nothing outside is touched."""

    def setUp(self):
        alarm_guard(self, 20)  # a hang fails the test, not the run
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        r = Path(d.name).resolve()
        self.tree, self.host = r / "tree", r / "host"
        self.tree.mkdir()
        self.host.mkdir()
        (self.host / "keep").mkdir()
        (self.host / "keep" / "f").write_text("TOP")
        os.chmod(self.host / "keep", 0o500)
        self.addCleanup(os.chmod, self.host / "keep", 0o700)

    def test_mode_000_directory(self):
        (self.tree / "d" / "e").mkdir(parents=True)
        (self.tree / "d" / "e" / "f").write_text("x")
        os.chmod(self.tree / "d", 0)
        self.assertEqual(fs.remove_tree(self.tree), [])
        self.assertFalse(os.path.lexists(self.tree))

    def test_nested_000_and_0500(self):
        (self.tree / "a" / "b" / "c").mkdir(parents=True)
        (self.tree / "a" / "b" / "c" / "f").write_text("x")
        (self.tree / "a" / "g").write_text("x")
        os.chmod(self.tree / "a" / "b" / "c", 0)
        os.chmod(self.tree / "a" / "b", 0o500)
        os.chmod(self.tree / "a", 0)
        os.chmod(self.tree, 0o500)
        self.assertEqual(fs.remove_tree(self.tree), [])
        self.assertFalse(os.path.lexists(self.tree))

    def test_planted_symlink_to_a_host_dir_is_not_followed(self):
        os.symlink(self.host / "keep", self.tree / "ln")
        (self.tree / "d").mkdir()
        os.symlink(self.host, self.tree / "d" / "ln2")
        os.chmod(self.tree / "d", 0)
        self.assertEqual(fs.remove_tree(self.tree), [])
        self.assertEqual((self.host / "keep" / "f").read_text(), "TOP")
        self.assertEqual(stat.S_IMODE(os.stat(self.host / "keep").st_mode), 0o500)
        self.assertEqual(sorted(os.listdir(self.host)), ["keep"])

    def test_deep_tree(self):
        d = self.tree
        for _ in range(300):
            d = d / "d"
            os.mkdir(d)
        (d / "f").write_text("x")
        self.assertEqual(fs.remove_tree(self.tree), [])
        self.assertFalse(os.path.lexists(self.tree))

    def chain(self, levels):
        d = self.tree
        for _ in range(levels):
            d = d / "d"
            d.mkdir()
        (d / "f").write_text("x")

    def test_a_chain_deeper_than_the_fd_cap_goes_in_rounds_until_no_progress(self):
        # Depth cap 4: a 40-level chain needs ~10 rounds of moving the deep part up.
        self.chain(40)
        with unittest.mock.patch.object(fs, "_MAX_RM_DEPTH", 4), \
                unittest.mock.patch.object(fs, "_RM_BUDGET_S", 10):
            self.assertEqual(fs.remove_tree(self.tree), [])
        self.assertFalse(os.path.lexists(self.tree))

    def test_the_time_budget_returns_what_is_left(self):
        self.chain(40)
        with unittest.mock.patch.object(fs, "_MAX_RM_DEPTH", 4):
            errors = fs.remove_tree(self.tree, budget_s=0)
        self.assertTrue(any("out of time" in e for e in errors), errors)
        self.assertTrue(os.path.lexists(self.tree))

    def test_chmod_fallback_through_an_o_path_descriptor(self):
        """The Linux path for a kernel without fchmodat(AT_SYMLINK_NOFOLLOW): an O_PATH fd,
        checked to be a directory, chmodded through /proc/self/fd. On macOS O_PATH is emulated
        with O_SYMLINK and /proc/self/fd/N with fchmod."""
        real_chmod = os.chmod
        (self.tree / "d").mkdir(mode=0o500)
        (self.tree / "f").write_text("x")
        os.chmod(self.tree / "f", 0o644)
        os.symlink(self.host / "keep", self.tree / "ln")

        def chmod(path, mode, *, dir_fd=None, follow_symlinks=True):
            if not follow_symlinks:
                raise NotImplementedError("chmod: follow_symlinks unavailable")
            if isinstance(path, str) and path.startswith("/proc/self/fd/") \
                    and not os.path.exists("/proc/self/fd"):
                return os.fchmod(int(path.rsplit("/", 1)[1]), mode)
            return real_chmod(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        patches = [unittest.mock.patch.object(os, "chmod", chmod)]
        if not hasattr(os, "O_PATH"):
            patches.append(unittest.mock.patch.object(os, "O_PATH", os.O_SYMLINK, create=True))
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)
        fd = os.open(self.tree, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        self.assertTrue(fs._chmod_dir(fd, "d"))
        self.assertEqual(stat.S_IMODE(os.stat(self.tree / "d").st_mode), 0o700)
        self.assertFalse(fs._chmod_dir(fd, "f"))
        self.assertEqual(stat.S_IMODE(os.stat(self.tree / "f").st_mode), 0o644)
        self.assertFalse(fs._chmod_dir(fd, "ln"))
        self.assertEqual(stat.S_IMODE(os.stat(self.host / "keep").st_mode), 0o500)

    def test_missing_and_symlinked_root(self):
        self.assertEqual(fs.remove_tree(self.tree / "nope"), [])
        os.symlink(self.host, self.tree / "root")
        self.assertEqual(fs.remove_tree(self.tree / "root"), [])
        self.assertFalse(os.path.lexists(self.tree / "root"))
        self.assertEqual((self.host / "keep" / "f").read_text(), "TOP")


class TreeUsageTests(unittest.TestCase):
    def setUp(self):
        alarm_guard(self, 20)  # a hang fails the test, not the run
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        r = Path(d.name).resolve()
        self.tree, self.host = r / "tree", r / "host"
        self.tree.mkdir()
        self.host.mkdir()
        for i in range(50):
            (self.host / ("h%d" % i)).write_text("x" * 1000)

    def test_counts_bytes_blocks_and_entries(self):
        (self.tree / "d").mkdir()
        (self.tree / "d" / "f").write_text("x" * 10000)
        for i in range(10):
            (self.tree / ("e%d" % i)).touch()
        used, entries, problem = fs.tree_usage(self.tree, 1000)
        self.assertIsNone(problem)
        self.assertEqual(entries, 12)
        self.assertGreaterEqual(used, 10000 + 12 * 4096)

    def test_too_many_entries_or_too_deep(self):
        for i in range(30):
            (self.tree / ("e%d" % i)).touch()
        self.assertIn("more than 20", fs.tree_usage(self.tree, 20)[2])
        d = self.tree
        for _ in range(10):
            d = d / "d"
            d.mkdir()
        self.assertIn("deeper than 5", fs.tree_usage(self.tree, 1000, max_depth=5)[2])

    def test_symlinks_never_walked(self):
        os.symlink(self.host, self.tree / "ln")
        self.assertEqual(fs.tree_usage(self.tree, 1000)[1], 1)

    def test_dir_swapped_for_a_symlink_during_the_walk_is_not_walked(self):
        (self.tree / "d").mkdir()
        (self.tree / "d" / "f").touch()
        real_open, swapped = os.open, []

        def hook(path, flags, *a, **kw):
            if path == "d" and not swapped:
                swapped.append(1)
                os.unlink(self.tree / "d" / "f")
                os.rmdir(self.tree / "d")
                os.symlink(self.host, self.tree / "d")
            return real_open(path, flags, *a, **kw)
        os.open = hook
        self.addCleanup(setattr, os, "open", real_open)
        used, entries, _ = fs.tree_usage(self.tree, 1000)
        self.assertEqual(swapped, [1])
        self.assertEqual(entries, 1)  # d itself; none of the host's 50 files
        self.assertLess(used, 50 * 1000)

    def test_unreadable_dir_is_opened_and_counted(self):
        (self.tree / "d").mkdir()
        (self.tree / "d" / "f").write_text("x" * 100000)
        os.chmod(self.tree / "d", 0)
        self.addCleanup(os.chmod, self.tree / "d", 0o700)
        used, entries, _ = fs.tree_usage(self.tree, 1000)
        self.assertEqual(entries, 2)
        self.assertGreaterEqual(used, 100000)

    def test_deadline_stops_the_walk(self):
        for i in range(100):
            (self.tree / ("e%d" % i)).touch()
        used, entries, problem = fs.tree_usage(self.tree, 1000, deadline=0)
        self.assertLessEqual(entries, 1)
        self.assertEqual(problem, fs.INCOMPLETE)

    def test_allocated_blocks_count_beyond_the_size(self):
        (self.tree / "one").write_text("x")
        if os.lstat(self.tree / "one").st_blocks * 512 <= 1:
            self.skipTest("this filesystem allocates no block for a 1-byte file")
        used, _, _ = fs.tree_usage(self.tree, 1000, overhead=0)
        self.assertGreaterEqual(used, 512)


if __name__ == "__main__":
    unittest.main()
