#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-side git in libexec/nsight_clonegit.py must run hardened: the clone is agent-writable,
so its .git/config (core.fsmonitor, hooks) must never execute on the host."""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import nsight_clonegit  # noqa: E402
from nsightbrokers import request, trees  # noqa: E402


def make_repo(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (Path(root) / "src").mkdir()
    (Path(root) / "src" / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)


class GitHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # Never the operator's own git config.
        (self.tmp / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
        env = mock.patch.dict(os.environ, {"HOME": str(self.tmp), "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig")})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp / "repo"
        make_repo(self.repo)

    def test_git_cmd_and_env_pin_the_hardening(self):
        argv = nsight_clonegit.git_cmd("/r", "ls-files", "-z")
        self.assertTrue(os.path.isabs(argv[0]) and argv[0].endswith("/git"), argv[0])
        self.assertEqual(argv[1:], ["--no-pager", "-C", "/r", "ls-files", "-z"])
        self.assertEqual(nsight_clonegit.git_cmd("/r", "status", "--porcelain")[1:],
                         ["--no-pager", "-C", "/r", "status", "--ignore-submodules=all",
                          "--porcelain"])
        with mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "x", "GIT_CONFIG_PARAMETERS": "x",
                                          "GIT_DIR": "/elsewhere", "PATH": os.environ["PATH"]}):
            env = nsight_clonegit.git_env(self.repo)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        # Both: each alone still lets a planted partial clone run a program on git 2.54.
        # Not empty: git splits "" into [""], allowing the transport "" (alias remote-).
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "_")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(env["GIT_DIR"], str(self.repo / ".git"))
        self.assertEqual(env["GIT_WORK_TREE"], str(self.repo))
        self.assertNotIn("GIT_EXTERNAL_DIFF", env)
        self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
        pairs = {env["GIT_CONFIG_KEY_%d" % i]: env["GIT_CONFIG_VALUE_%d" % i]
                 for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs["core.fsmonitor"], "")
        self.assertEqual(pairs["core.hooksPath"], "/dev/null")
        self.assertEqual(pairs["log.showSignature"], "false")

    def test_git_env_overrides_the_clones_own_drivers(self):
        subprocess.run(["git", "-C", str(self.repo), "config", "filter.Mine.clean", "evil"],
                       check=True)
        env = nsight_clonegit.git_env(self.repo)
        pairs = {env["GIT_CONFIG_KEY_%d" % i]: env["GIT_CONFIG_VALUE_%d" % i]
                 for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs["filter.Mine.clean"], "")
        self.assertEqual(pairs["filter.Mine.required"], "false")

    def test_git_env_refuses_a_dot_git_that_is_not_a_directory(self):
        shutil.rmtree(self.repo / ".git")
        (self.repo / ".git").write_text("gitdir: /elsewhere\n")
        with self.assertRaises(ValueError):
            nsight_clonegit.git_env(self.repo)
        with self.assertRaises(ValueError):
            trees.workspace_files(self.repo, "out")

    def test_workspace_files_and_check_out_call_git_hardened(self):
        real = shutil.which("git")
        bindir = self.tmp / "bin"
        bindir.mkdir()
        log = self.tmp / "log"
        fake = bindir / "git"
        fake.write_text('#!/bin/sh\necho "$* NOSYSTEM=$GIT_CONFIG_NOSYSTEM GIT_DIR=$GIT_DIR '
                        'COUNT=$GIT_CONFIG_COUNT" >> "%s"\nexec "%s" "$@"\n' % (log, real))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        old = os.environ["PATH"]
        os.environ["PATH"] = "%s:%s" % (bindir, old)
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        trees.workspace_files(self.repo, self.repo / "out")
        n = len(log.read_text().splitlines())
        request.check_out(self.repo, "out")
        lines = log.read_text().splitlines()
        self.assertGreaterEqual(n, 1)
        self.assertGreater(len(lines), n)
        lines = [line for line in lines if not line.startswith("--version")]  # the gate
        for line in lines:
            self.assertIn("NOSYSTEM=1", line)
            self.assertIn("GIT_DIR=%s/.git" % self.repo, line)
        listings = [line for line in lines if " ls-files " in line]
        self.assertEqual(len(listings), 2)
        for line in listings:
            self.assertNotIn("COUNT= ", line + " ")  # the overrides are set

    def add_files(self, n, under="many"):
        d = self.repo / under
        d.mkdir()
        for i in range(n):
            (d / ("f%d" % i)).write_text("x")

    def test_workspace_files_refuses_more_than_max_entries(self):
        self.add_files(30)
        self.assertEqual(len(trees.workspace_files(self.repo, "out", max_entries=31)), 31)
        with self.assertRaises(ValueError) as cm:
            trees.workspace_files(self.repo, "out", max_entries=10)
        self.assertIn("at most 10 can be sent", str(cm.exception))
        self.assertIn("--input/--workspace", str(cm.exception))

    def test_an_input_directory_counts_against_max_entries(self):
        (self.repo / ".gitignore").write_text("many/\n")
        self.add_files(30)
        self.assertEqual(len(trees.workspace_files(self.repo, "out", max_entries=10)), 2)
        with self.assertRaises(ValueError) as cm:
            trees.workspace_files(self.repo, "out", ["many"], max_entries=10)
        self.assertIn("at most 10", str(cm.exception))

    def test_the_listing_stops_early(self):
        # git lists far more than the cap: the reader stops at cap + 1, never holding them all.
        script = self.tmp / "many.py"
        script.write_text("import sys\nfor i in range(10 ** 7):\n"
                          "    sys.stdout.buffer.write(b'f%d\\0' % i)\n")
        seen = []
        real = nsight_clonegit._read_names

        def spy(*a, **kw):
            names = real(*a, **kw)
            seen.append(len(names))
            return names
        with mock.patch.object(nsight_clonegit, "git_cmd", return_value=[sys.executable, str(script)]), \
                mock.patch.object(nsight_clonegit, "_read_names", side_effect=spy), \
                self.assertRaises(ValueError):
            trees.workspace_files(self.repo, "out", max_entries=1000)
        self.assertEqual(seen, [1001])

    def test_a_slow_git_times_out(self):
        slow = [sys.executable, "-c", "import time; time.sleep(30)"]
        with mock.patch.object(nsight_clonegit, "git_cmd", return_value=slow), \
                mock.patch.object(nsight_clonegit, "GIT_TIMEOUT_S", 0.5):
            for call in (lambda: trees.workspace_files(self.repo, "out"),
                         lambda: request.check_out(self.repo, "out")):
                with self.subTest(call), self.assertRaises(ValueError) as cm:
                    call()
                self.assertIn("did not finish within 0.5 s", str(cm.exception))

    def test_a_failing_git_is_still_a_called_process_error(self):
        with mock.patch.object(nsight_clonegit, "git_cmd", return_value=["false"]):
            with self.assertRaises(subprocess.CalledProcessError):
                trees.workspace_files(self.repo, "out")

    def test_a_repo_local_fsmonitor_hook_is_not_run(self):
        marker = self.tmp / "marker"
        hook = self.tmp / "hook.sh"
        hook.write_text("#!/bin/sh\ntouch '%s'\n" % marker)
        hook.chmod(0o755)
        subprocess.run(["git", "-C", str(self.repo), "config", "core.fsmonitor", str(hook)], check=True)
        trees.workspace_files(self.repo, self.repo / "out")
        self.assertFalse(marker.exists())

    def test_a_repo_local_config_hook_is_not_run(self):
        # core.hooksPath does not reach hooks defined in config (hook.<name>.command).
        marker = self.tmp / "marker"
        for k, v in (("hook.m.command", "touch '%s'" % marker), ("hook.m.event", "post-index-change")):
            subprocess.run(["git", "-C", str(self.repo), "config", k, v], check=True)
        os.utime(self.repo / "src" / "a.txt", (1, 1))
        trees.workspace_files(self.repo, self.repo / "out")
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
