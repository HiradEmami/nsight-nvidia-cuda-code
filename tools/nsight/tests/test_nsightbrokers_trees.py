#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsightbrokers.trees and jobspec.Results on the host: staging a job's files from the agent's
clone (stage_files, workspace_files), copying its results back (copy_back, extract_results)
and reading the runtime's record. The clone and the job's files are untrusted: nothing is
read through a symlink, written outside the clone, or copied past a cap.

Run: uv run python -m unittest tests.test_nsightbrokers_trees
"""
import io
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.limits import isolated

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_clonegit  # noqa: E402
import nsight_jobs  # noqa: E402
import nsight_safefs  # noqa: E402
from nsightbrokers import jobspec, trees  # noqa: E402

GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def git(clone, *args):
    subprocess.run(["git", "-C", str(clone), "-c", "user.email=t@t", "-c", "user.name=t",
                    *args], check=True, capture_output=True, env=GIT_ENV)


def make_clone(path):
    """A clone with tracked files, an untracked one (new.cu), an ignored one (build/big.o) and
    the session's .nsight."""
    path.mkdir()
    git(path, "init", "-q")
    (path / ".gitignore").write_text("build/\n*.o\n")
    (path / "src").mkdir()
    (path / "src" / "k.cu").write_text("kernel\n")
    (path / "gate.sh").write_text("true\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "init")
    (path / "new.cu").write_text("untracked but not ignored\n")
    (path / "build").mkdir()
    (path / "build" / "big.o").write_text("ignored\n")
    (path / ".nsight").mkdir()
    (path / ".nsight" / "session.yaml").write_text("schema: 1\n")
    return path


class Trees(unittest.TestCase):
    """A clone, a job's scratch tree and a host directory holding an operator's file."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name).resolve()
        self.clone, self.ws, self.host = (self.root / n for n in ("clone", "ws", "host"))
        for p in (self.clone, self.ws, self.host):
            p.mkdir()
        (self.host / "secret").write_text("TOP")

    def write(self, base, rel, text="x"):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def stage(self, files, max_bytes=100, root=""):
        return trees.stage_files(self.clone, root, files, self.ws, max_bytes)


class StageTests(Trees):
    """Staging a tree (nsightbrokers.trees.stage_files), copying results back (trees.copy_back) and
    reading the runtime's record (jobspec.Results): the agent's and the job's files are
    untrusted."""

    def test_staging_copies_files(self):
        self.write(self.clone, "a.txt", "A")
        self.write(self.clone, "d/b.txt", "B")
        self.assertEqual(self.stage(["a.txt", "d/b.txt"]), 2)
        self.assertEqual((self.ws / "d/b.txt").read_text(), "B")

    def test_a_working_trees_file_list_excludes_internals(self):
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True)
        for rel in ("a.txt", ".nsight/x", "out/z", "sub/c"):
            self.write(self.clone, rel)
        files = trees.tree_files(self.clone, {}, "out", [], 100)
        self.stage(files)
        self.assertEqual(sorted(trees.iter_files(self.ws)), ["a.txt", "sub/c"])

    def test_a_workspaces_file_list_excludes_internals(self):
        for rel in ("w/a.txt", "w/.git/x", "w/.nsight/x", "w/sub/c"):
            self.write(self.clone, rel)
        files = trees.tree_files(self.clone, {"workspace": "w"}, "out", [], 100)
        self.assertEqual(files, ["a.txt", "sub/c"])

    def test_staging_recreates_a_symlink_and_never_follows_it(self):
        os.symlink(str(self.host / "secret"), self.clone / "ln")
        os.symlink("/nonexistent/target", self.clone / "dangling")
        self.stage(["ln", "dangling"])
        self.assertEqual(os.readlink(self.ws / "ln"), str(self.host / "secret"))
        self.assertEqual(os.readlink(self.ws / "dangling"), "/nonexistent/target")

    def test_staging_refuses_a_symlinked_parent_dir(self):
        os.symlink(self.host, self.clone / "d")
        with self.assertRaises(ValueError):
            self.stage(["d/secret"])
        self.assertFalse((self.ws / "d").exists())

    def test_staging_refuses_an_escaping_path(self):
        with self.assertRaises(ValueError):
            self.stage(["../host/secret"])

    def test_staging_past_the_size_raises(self):
        self.write(self.clone, "a", "x" * 60)
        self.write(self.clone, "b", "x" * 60)
        with self.assertRaises(ValueError):
            self.stage(["a", "b"])
        self.assertEqual(list(self.ws.iterdir()), [])

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_staging_counts_a_sparse_file_by_size_not_blocks(self):
        with open(self.clone / "sparse", "wb") as f:
            f.truncate(1 << 20)  # sparse; caps under test are far below
        with self.assertRaises(ValueError):
            self.stage(["sparse"], 1000)
        self.assertFalse((self.ws / "sparse").exists())

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_staging_skips_a_fifo(self):
        os.mkfifo(self.clone / "fifo")
        self.write(self.clone, "a")
        self.assertEqual(self.stage(["fifo", "a"]), 1)
        self.assertFalse((self.ws / "fifo").exists())

    def test_copy_back_copies(self):
        self.write(self.ws, "out/r/a.txt", "A")
        self.assertEqual(trees.copy_back(self.ws, self.clone, "out", 100), ["out/r/a.txt"])
        self.assertEqual((self.clone / "out/r/a.txt").read_text(), "A")

    def test_copy_back_ignores_symlinked_dir_in_out(self):
        os.makedirs(self.ws / "out")
        os.symlink(self.host, self.ws / "out" / "d")
        got = trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(got, ["out/d"])  # recreated as a symlink, contents never read
        self.assertTrue((self.clone / "out/d").is_symlink())
        self.assertEqual(os.listdir(self.host), ["secret"])

    def test_copy_back_out_itself_a_symlink_returns_nothing(self):
        os.symlink(self.host, self.ws / "out")
        self.assertEqual(trees.copy_back(self.ws, self.clone, "out", 100), [])
        self.assertFalse((self.clone / "out").exists())

    def test_copy_back_never_writes_through_dest_symlink(self):
        self.write(self.ws, "out/f", "JOB")
        (self.clone / "out").mkdir()
        os.symlink(self.host / "secret", self.clone / "out/f")
        trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual((self.host / "secret").read_text(), "TOP")
        self.assertFalse((self.clone / "out/f").is_symlink())
        self.assertEqual((self.clone / "out/f").read_text(), "JOB")

    def test_copy_back_refuses_symlinked_dest_parent(self):
        self.write(self.ws, "out/sub/f", "JOB")
        os.symlink(self.host, self.clone / "out")
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(os.listdir(self.host), ["secret"])

    def test_copy_back_refuses_symlinked_dest_subdir(self):
        self.write(self.ws, "out/sub/f", "JOB")
        (self.clone / "out").mkdir()
        os.symlink(self.host, self.clone / "out/sub")
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(os.listdir(self.host), ["secret"])

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_copy_back_skips_fifo(self):
        os.makedirs(self.ws / "out")
        os.mkfifo(self.ws / "out" / "p")
        self.write(self.ws, "out/ok", "1")
        self.assertEqual(trees.copy_back(self.ws, self.clone, "out", 100), ["out/ok"])

    def test_copy_back_past_the_size_raises_and_writes_nothing(self):
        self.write(self.ws, "out/a", "x" * 60)
        self.write(self.ws, "out/b", "x" * 60)
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(list(self.clone.iterdir()), [])

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_copy_back_stops_at_the_entry_cap(self):
        for i in range(20):
            self.write(self.ws, "out/f%d" % i, "x")
        with mock.patch.object(trees, "MAX_ENTRIES", 5):
            with self.assertRaisesRegex(ValueError, "at most 5"):
                trees.copy_back(self.ws, self.clone, "out", 1 << 20)

    def test_copy_back_sparse_file(self):
        os.makedirs(self.ws / "out")
        with open(self.ws / "out" / "big", "wb") as f:
            f.truncate(1 << 20)  # sparse; caps under test are far below
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 1000)
        self.assertFalse((self.clone / "out/big").exists())

    def test_copy_back_dir_in_clone_where_file_goes_raises(self):
        self.write(self.ws, "out/f", "JOB")
        (self.clone / "out/f").mkdir(parents=True)
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)

    def results(self, job="j1"):
        return jobspec.Results(self.ws, "out", job)

    def test_a_runs_exit_code_is_read_from_its_record(self):
        runs = ".nsight-job/j1/runs/tree/"
        self.write(self.ws, runs + "r1/rc", "3\n")
        self.assertEqual(self.results().run("tree", 1)["exit_code"], 3)
        self.assertIsNone(self.results().run("tree", 2)["exit_code"])
        self.write(self.ws, runs + "r3/rc", "junk")
        self.assertIsNone(self.results().run("tree", 3)["exit_code"])

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_a_record_that_is_a_symlink_fifo_or_symlinked_dir_is_never_read(self):
        runs = self.ws / ".nsight-job/j1/runs/tree"
        self.write(self.host, "rc", "7")
        self.write(self.host, "r1/rc", "7")
        (runs / "r1").mkdir(parents=True)
        os.symlink(self.host / "rc", runs / "r1/rc")
        self.assertIsNone(self.results().run("tree", 1)["exit_code"])
        (runs / "r2").mkdir()
        os.mkfifo(runs / "r2/rc")
        self.assertIsNone(self.results().run("tree", 2)["exit_code"])
        os.symlink(self.host, runs.parent / "ln")
        self.assertIsNone(self.results().run("ln", 1)["exit_code"])
        os.symlink(self.host, self.ws / ".nsight-job/j2")
        self.assertIsNone(self.results("j2").run("tree", 1)["exit_code"])
        os.symlink(self.host / "rc", runs / "r1/log")
        self.assertEqual(self.results().run("tree", 1)["tail"], [])


class StageRaceTests(Trees):
    """A tree swapped for a symlink (or a file for a FIFO) between a check and the use after
    it, and files that change size or mode as they are copied."""

    def swap_after_check(self, victim):
        """After the first check_no_symlink_dirs returns, replace `victim` with a symlink to
        host."""
        real, state = nsight_jobs.check_no_symlink_dirs, {"done": False}

        def check(root, rel):
            real(root, rel)
            if not state["done"] and victim.exists():
                state["done"] = True
                if victim.is_dir():
                    shutil.rmtree(victim)
                else:
                    victim.unlink()
                os.symlink(self.host, victim)
        nsight_jobs.check_no_symlink_dirs = check
        self.addCleanup(setattr, nsight_jobs, "check_no_symlink_dirs", real)

    def test_copy_back_dest_dir_swapped_after_check(self):
        self.write(self.ws, "out/sub/f", "JOB")
        (self.clone / "out/sub").mkdir(parents=True)
        self.swap_after_check(self.clone / "out/sub")
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(os.listdir(self.host), ["secret"])

    def test_staging_source_parent_swapped_after_check(self):
        self.write(self.clone, "d/f", "A")
        self.swap_after_check(self.clone / "d")
        with self.assertRaises(ValueError):
            self.stage(["d/f"])
        self.assertEqual(list(self.ws.iterdir()), [])

    def test_staging_file_swapped_for_symlink_after_check(self):
        self.write(self.clone, "f", "A")
        real = nsight_jobs.check_no_symlink_dirs

        def check(root, rel):
            real(root, rel)
            (Path(root) / rel).unlink()
            os.symlink(self.host / "secret", Path(root) / rel)
        nsight_jobs.check_no_symlink_dirs = check
        self.addCleanup(setattr, nsight_jobs, "check_no_symlink_dirs", real)
        self.stage(["f"])
        self.assertEqual(os.readlink(self.ws / "f"), str(self.host / "secret"))

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_fifo_source_does_not_hang(self):
        os.mkfifo(self.clone / "fifo")
        os.makedirs(self.ws / "out")
        os.mkfifo(self.ws / "out" / "p")
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)
        self.assertEqual(self.stage(["fifo"]), 0)
        self.assertEqual(trees.copy_back(self.ws, self.clone, "out", 100), [])

    def test_growth_after_stat_not_copied_past_cap(self):
        self.write(self.clone, "g", "x" * 10)
        real = nsight_safefs.lstat_entry

        def grow(root_fd, rel):
            r = real(root_fd, rel)
            with open(self.clone / "g", "ab") as f:
                f.write(b"y" * 1000)
            return r
        nsight_safefs.lstat_entry = grow
        self.addCleanup(setattr, nsight_safefs, "lstat_entry", real)
        try:
            self.stage(["g"])
        except ValueError:
            pass
        got = (self.ws / "g").stat().st_size if (self.ws / "g").exists() else 0
        self.assertLessEqual(got, 100)

    def test_setuid_dropped(self):
        self.write(self.ws, "out/s", "x")
        os.chmod(self.ws / "out/s", 0o6755)
        trees.copy_back(self.ws, self.clone, "out", 100)
        mode = (self.clone / "out/s").stat().st_mode
        self.assertFalse(mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX))
        self.assertEqual(mode & 0o777, 0o755)

    def test_setuid_dropped_when_staging(self):
        self.write(self.clone, "s", "x")
        os.chmod(self.clone / "s", 0o6755)
        self.stage(["s"])
        mode = (self.ws / "s").stat().st_mode
        self.assertFalse(mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX))

    def test_bad_inputs_are_value_errors(self):
        self.write(self.clone, "a", "x")
        with self.assertRaises(ValueError):
            self.stage(["missing"])
        with self.assertRaises(ValueError):
            self.stage(["a", "a/b"])
        self.write(self.ws, "out/f", "x")
        self.write(self.clone, "out", "i am a file")
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "out", 100)

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_a_record_linked_to_a_device_is_never_opened(self):
        rec = self.ws / ".nsight-job/j1/runs/tree/r1"
        rec.mkdir(parents=True)
        os.symlink("/dev/zero", rec / "rc")
        os.symlink("/dev/zero", rec / "log")
        run = jobspec.Results(self.ws, "out", "j1").run("tree", 1)
        self.assertEqual((run["exit_code"], run["tail"]), (None, []))

    def test_workspace_happy_paths(self):
        self.write(self.clone, "w/a.txt", "A")
        self.assertEqual(self.stage(["a.txt"], root="w"), 1)
        self.assertEqual((self.ws / "a.txt").read_text(), "A")
        self.write(self.ws, "w/out/r", "R")
        self.assertEqual(trees.copy_back(self.ws, self.clone, "w/out", 100), ["w/out/r"])
        self.assertEqual((self.clone / "w/out/r").read_text(), "R")

    def test_workspace_symlink_or_missing_rejected_early(self):
        """Covers the EARLY reject only (check_no_symlink_dirs / walk before any copy), not
        the race-proof fd walk; see the *_swapped_after_check_* tests for that."""
        self.write(self.clone, "real/a", "A")
        os.symlink(self.host, self.clone / "w")
        self.write(self.host, "a", "SECRET")
        self.write(self.ws, "w/out/r", "R")
        for call in (lambda: self.stage(["a"], root="w"),
                     lambda: trees.copy_back(self.ws, self.clone, "w/out", 100),
                     lambda: self.stage(["a"], root="nope")):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(sorted(os.listdir(self.host)), ["a", "secret"])
        self.assertFalse((self.ws / "a").exists())

    def swap_workspace(self):
        real, state = nsight_jobs.check_no_symlink_dirs, {"done": False}

        def check(root, rel):
            real(root, rel)
            # Only after the CLONE-side early check (not the scratch one), so the swap lands
            # after that guard and before the fd walk.
            if not state["done"] and Path(root) == self.clone:
                state["done"] = True
                shutil.rmtree(self.clone / "w")
                os.symlink(self.host, self.clone / "w")
        nsight_jobs.check_no_symlink_dirs = check
        self.addCleanup(setattr, nsight_jobs, "check_no_symlink_dirs", real)

    def test_workspace_swapped_after_check_when_staging(self):
        """Covers the fd walk (walk_dir with O_NOFOLLOW): the swap lands after the early
        check."""
        self.write(self.clone, "w/a", "A")
        self.write(self.host, "a", "SECRET")
        self.swap_workspace()
        with self.assertRaises(ValueError):
            self.stage(["a"], root="w")
        self.assertEqual(list(self.ws.iterdir()), [])

    def test_workspace_swapped_after_check_stage_out(self):
        """Covers the fd walk for stage_out: the swap fires on the clone-side early check, so
        only copy_back's O_NOFOLLOW walk can stop it."""
        self.write(self.clone, "w/keep", "K")
        self.write(self.ws, "w/out/r", "R")
        self.swap_workspace()
        with self.assertRaises(ValueError):
            trees.copy_back(self.ws, self.clone, "w/out", 100)
        self.assertEqual(sorted(os.listdir(self.host)), ["secret"])

    def _swap_between_stat_and_open(self, make):
        real_open, state = os.open, {"done": False}
        target = self.clone / "f"

        def hook(path, flags, *a, **kw):
            if path == "f" and flags & os.O_NONBLOCK and not state["done"]:
                state["done"] = True
                target.unlink()
                make(target)
            return real_open(path, flags, *a, **kw)
        os.open = hook
        self.addCleanup(setattr, os, "open", real_open)

    def test_file_swapped_to_symlink_between_stat_and_open(self):
        self.write(self.clone, "f", "A")
        self._swap_between_stat_and_open(lambda t: os.symlink(self.host / "secret", t))
        with self.assertRaises(ValueError):
            self.stage(["f"])
        self.assertEqual(list(self.ws.iterdir()), [])

    @isolated()  # a regression would hang or exhaust the runner itself
    def test_file_swapped_to_fifo_between_stat_and_open(self):
        self.write(self.clone, "f", "A")
        self._swap_between_stat_and_open(lambda t: os.mkfifo(t))
        signal.alarm(5)
        self.addCleanup(signal.alarm, 0)
        self.assertEqual(self.stage(["f"]), 0)
        self.assertEqual(list(self.ws.iterdir()), [])

    def test_copy_back_midway_error_carries_written(self):
        self.write(self.ws, "out/a", "A")
        self.write(self.ws, "out/b", "B")
        (self.clone / "out/b").mkdir(parents=True)
        with self.assertRaises(ValueError) as cm:
            trees.copy_back(self.ws, self.clone, "out", 100)
        self.assertEqual(cm.exception.written, ["out/a"])


class WorkspaceFilesTests(unittest.TestCase):
    """trees.workspace_files: a tree's files are git's tracked and untracked-but-not-ignored
    ones, less the output directory; inputs add ignored paths inside the clone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clone = make_clone(Path(self.tmp.name) / "clone")

    def test_tracked_and_untracked_but_not_ignored(self):
        (self.clone / "out").mkdir()
        (self.clone / "out" / "old.txt").write_text("stale")
        self.assertEqual(trees.workspace_files(self.clone, "out"),
                         [".gitignore", "gate.sh", "new.cu", "src/k.cu"])

    def test_nested_output_dir_excludes_only_itself(self):
        (self.clone / "src" / "build").mkdir()
        (self.clone / "src" / "build" / "old.o").write_text("stale")
        files = trees.workspace_files(self.clone, "src/build")
        self.assertIn("src/k.cu", files)
        self.assertNotIn("src/build/old.o", files)

    def test_inputs_must_stay_inside(self):
        outside = Path(self.tmp.name) / "secret"
        outside.mkdir()
        (outside / "id_rsa").write_text("key")
        (self.clone / "link").symlink_to(outside)
        for bad in (["../secret"], ["/etc/passwd"], ["link/id_rsa"], ["missing"]):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    trees.workspace_files(self.clone, "out", bad)

    def test_tracked_file_under_swapped_symlink_dir_is_refused(self):
        outside = Path(self.tmp.name) / "secret"
        outside.mkdir()
        (outside / "k.cu").write_text("host file")
        (self.clone / "src" / "k.cu").unlink()
        (self.clone / "src").rmdir()
        (self.clone / "src").symlink_to(outside)
        files = trees.workspace_files(self.clone, "out")
        dest = Path(self.tmp.name) / "staged"
        dest.mkdir()
        with self.assertRaises(ValueError):
            trees.stage_files(self.clone, "", files, dest, 1 << 20)

    def test_extract_refuses_symlinked_output_dir(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (self.clone / "out").symlink_to(outside)
        tar_path = Path(self.tmp.name) / "r.tgz"
        with tarfile.open(tar_path, "w:gz") as tar:
            info = tarfile.TarInfo("out/x.txt")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with self.assertRaises(nsight_jobs.ProtocolError):
            trees.extract_results(tar_path, self.clone, "out", 1 << 20)
        self.assertEqual(list(outside.iterdir()), [])

    def result_tar(self, sizes):
        tar_path = Path(self.tmp.name) / "r.tgz"
        with tarfile.open(tar_path, "w:gz") as tar:
            for i, size in enumerate(sizes):
                info = tarfile.TarInfo("out/f%d" % i)
                info.size = size
                tar.addfile(info, io.BytesIO(b"\0" * size))
        return tar_path

    def test_extract_refuses_a_result_past_ten_times_the_output_limit_writing_nothing(self):
        tar_path = self.result_tar([6000, 4001])
        self.assertLess(tar_path.stat().st_size, 1000)
        with self.assertRaisesRegex(trees.ResultTooLarge, "more than 10000 bytes"):
            trees.extract_results(tar_path, self.clone, "out", 1000)
        self.assertFalse((self.clone / "out").exists())
        self.assertEqual(trees.extract_results(self.result_tar([6000, 4000]), self.clone,
                                               "out", 1000), ["out/f0", "out/f1"])

    def test_extract_refuses_a_result_past_max_entries_members(self):
        with mock.patch.object(trees, "MAX_ENTRIES", 2):
            with self.assertRaisesRegex(trees.ResultTooLarge, "more than 2 files"):
                trees.extract_results(self.result_tar([1, 1, 1]), self.clone, "out", 1000)
            self.assertEqual(len(trees.extract_results(self.result_tar([1, 1]), self.clone,
                                                       "out", 1000)), 2)


if __name__ == "__main__":
    unittest.main()
