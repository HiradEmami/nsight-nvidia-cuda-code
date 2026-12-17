#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for libexec/nsight_hostenv.py: an integration's own Python environment,
$NSIGHT_HOME/<integration>/venv, made by `nsight configure <integration>` from the packages the
integration lists."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "libexec"))
import nsight_hostenv  # noqa: E402


def fake_python(home, name, exit_status):
    """A `bin/python` that answers the import probe (-c) with `exit_status`."""
    python = Path(home) / name / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit %d\n" % exit_status)
    python.chmod(0o755)
    return python


class HostEnv(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.requirements = self.home / "requirements.txt"
        self.requirements.write_text("# nothing\n")

    def test_each_integration_has_its_own_venv_under_its_own_directory(self):
        self.assertEqual(nsight_hostenv.venv_path(self.home, "alpha"), self.home / "alpha" / "venv")
        self.assertEqual(nsight_hostenv.venv_path(self.home, "beta"), self.home / "beta" / "venv")

    def test_no_venv_has_no_python(self):
        self.assertIsNone(nsight_hostenv.venv_python(self.home, "alpha", "alpha"))

    def test_a_venv_where_the_module_does_not_import_has_no_python(self):
        fake_python(self.home, "alpha", 1)
        self.assertIsNone(nsight_hostenv.venv_python(self.home, "alpha", "alpha"))

    def test_a_venv_where_the_module_imports_is_its_interpreter(self):
        python = fake_python(self.home, "alpha", 0)
        self.assertEqual(nsight_hostenv.venv_python(self.home, "alpha", "alpha"), python)

    def test_another_integrations_venv_is_not_used(self):
        fake_python(self.home, "beta", 0)
        self.assertIsNone(nsight_hostenv.venv_python(self.home, "alpha", "alpha"))

    def test_an_interpreter_that_cannot_run_has_no_python(self):
        python = self.home / "alpha" / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("not a program\n")
        python.chmod(0o755)
        self.assertIsNone(nsight_hostenv.venv_python(self.home, "alpha", "alpha"))

    def test_ensure_leaves_a_usable_venv_alone(self):
        python = fake_python(self.home, "alpha", 0)
        real_run = subprocess.run

        def run(argv, **kw):
            if argv[0] != str(python) or "-c" not in argv:
                self.fail("installed into a usable venv: %r" % (argv,))
            return real_run(argv, **kw)

        with mock.patch.object(nsight_hostenv.subprocess, "run", side_effect=run):
            got = nsight_hostenv.ensure(self.home, "alpha", self.requirements, "alpha")
        self.assertEqual(got, python)

    def test_ensure_makes_the_venv_with_uv_when_there_is_uv(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[0] != "/bin/uv":  # the import probe, after the install
                return subprocess.CompletedProcess(argv, 0, "", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        said = []
        with mock.patch.object(nsight_hostenv.shutil, "which", return_value="/bin/uv"), \
                mock.patch.object(nsight_hostenv.subprocess, "run", side_effect=run):
            python = nsight_hostenv.ensure(self.home, "alpha", self.requirements, "alpha",
                                        say=said.append)
        venv = str(self.home / "alpha" / "venv")
        self.assertEqual(python, Path(venv) / "bin" / "python")
        self.assertEqual(calls[0][:3], ["/bin/uv", "venv", "--quiet"])
        self.assertIn(venv, calls[0])
        self.assertEqual(calls[1][:3], ["/bin/uv", "pip", "install"])
        self.assertIn(str(self.requirements), calls[1])
        self.assertEqual(len(said), 1)
        self.assertIn(venv, said[0])

    def test_ensure_makes_the_venv_with_pip_when_there_is_no_uv(self):
        calls = []
        with mock.patch.object(nsight_hostenv.shutil, "which", return_value=None), \
                mock.patch.object(nsight_hostenv.subprocess, "run",
                                  side_effect=lambda argv, **kw: calls.append(argv)
                                  or subprocess.CompletedProcess(argv, 0, "", "")):
            nsight_hostenv.ensure(self.home, "alpha", self.requirements, "alpha")
        venv = str(self.home / "alpha" / "venv")
        self.assertEqual(calls[0], [sys.executable, "-m", "venv", venv])
        self.assertEqual(calls[1][:4], [venv + "/bin/python", "-m", "pip", "install"])
        self.assertIn(str(self.requirements), calls[1])

    def test_a_failed_install_says_what_the_installer_said(self):
        def run(argv, **kw):
            if "pip" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "line1\nERROR: no such package\n")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(nsight_hostenv.shutil, "which", return_value=None), \
                mock.patch.object(nsight_hostenv.subprocess, "run", side_effect=run):
            with self.assertRaises(nsight_hostenv.HostEnvError) as e:
                nsight_hostenv.ensure(self.home, "alpha", self.requirements, "alpha")
        self.assertIn("ERROR: no such package", str(e.exception))
        self.assertIn(str(self.requirements), str(e.exception))

    def test_a_package_that_does_not_import_after_the_install_is_an_error(self):
        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, 1 if "-c" in argv else 0, "", "")

        with mock.patch.object(nsight_hostenv.shutil, "which", return_value=None), \
                mock.patch.object(nsight_hostenv.subprocess, "run", side_effect=run):
            with self.assertRaises(nsight_hostenv.HostEnvError) as e:
                nsight_hostenv.ensure(self.home, "alpha", self.requirements, "alpha")
        self.assertIn("alpha", str(e.exception))

    def test_a_real_venv_is_made_and_reused(self):
        said = []
        python = nsight_hostenv.ensure(self.home, "demo", self.requirements, "json", say=said.append)
        self.assertEqual(python, self.home / "demo" / "venv" / "bin" / "python")
        self.assertTrue(python.is_file())
        self.assertEqual(len(said), 1)
        again = nsight_hostenv.ensure(self.home, "demo", self.requirements, "json", say=said.append)
        self.assertEqual(again, python)
        self.assertEqual(len(said), 1)  # nothing to make the second time

    def test_reexec_runs_the_script_under_the_venv_interpreter(self):
        python = Path("/somewhere/venv/bin/python")
        with mock.patch.dict(os.environ), mock.patch.object(nsight_hostenv.os, "execv") as execv:
            nsight_hostenv.reexec(python, "/x/configure", ["--no-check"])
        execv.assert_called_once_with(str(python), [str(python), "/x/configure", "--no-check"])

    def test_reexec_flushes_what_was_printed_before_replacing_the_process(self):
        order = []
        out, err = mock.Mock(), mock.Mock()
        out.flush.side_effect = lambda: order.append("stdout")
        err.flush.side_effect = lambda: order.append("stderr")
        with mock.patch.dict(os.environ), mock.patch.object(nsight_hostenv.sys, "stdout", out), \
                mock.patch.object(nsight_hostenv.sys, "stderr", err), \
                mock.patch.object(nsight_hostenv.os, "execv",
                                  side_effect=lambda *a: order.append("exec")):
            nsight_hostenv.reexec(Path("/somewhere/venv/bin/python"), "/x/configure", [])
        self.assertEqual(order, ["stdout", "stderr", "exec"])

    def test_reexec_marks_the_environment_so_the_new_process_does_not_exec_again(self):
        python = Path("/somewhere/venv/bin/python")
        with mock.patch.dict(os.environ):
            os.environ.pop(nsight_hostenv.REEXEC_MARK, None)
            with mock.patch.object(nsight_hostenv.os, "execv"):
                nsight_hostenv.reexec(python, "/x/configure", [])
            self.assertEqual(os.environ[nsight_hostenv.REEXEC_MARK], "/somewhere/venv")
            with mock.patch.object(nsight_hostenv.os, "execv") as execv:
                nsight_hostenv.reexec(python, "/x/configure", [])  # the process it started
            execv.assert_not_called()

    def test_reexec_does_nothing_when_already_in_that_venv(self):
        venv = self.home / "alpha" / "venv"
        python = venv / "bin" / "python"
        with mock.patch.object(nsight_hostenv.sys, "prefix", str(venv)), \
                mock.patch.object(nsight_hostenv.os, "execv") as execv:
            venv.mkdir(parents=True)
            nsight_hostenv.reexec(python, "/x/configure", [])
        execv.assert_not_called()


if __name__ == "__main__":
    unittest.main()
