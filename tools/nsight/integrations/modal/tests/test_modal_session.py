#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal broker's session helper (integrations/modal/host/session): its configuration gate (a
Modal token and the integration's Python environment) and what it says, the interpreter it
starts the broker under, and its wait constants. nsightbrokers.lifecycle.SessionHelper itself is
tested by tests/test_session_helper.py.

The helper starts the broker that sits beside its own real path, under the integration's own
interpreter ($NSIGHT_HOME/modal/venv), so each test runs a copy of the repo's script in a
temporary libexec whose other entries are symlinks to the repo's, with a fake `nsight-modal-broker`
and a fake venv. No podman, no ~/.nsight: NSIGHT_HOME is a temporary directory.
"""
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import load_script

REPO_ROOT = Path(__file__).resolve().parents[3]
LIBEXEC = REPO_ROOT / "libexec"
HOST = REPO_ROOT / "integrations" / "modal" / "host"
HELPER = HOST / "session"
TOKEN_ID = "ak-0123456789abcdefghij"
TOKEN_SECRET = "as-0123456789abcdefghijklmnop"
sys.path.insert(0, str(LIBEXEC))
sys.path.insert(0, str(HOST))
from nsightbrokers.broker import CLOSE_WAIT_S  # noqa: E402
from nsight_modal import credential as nsight_modal  # noqa: E402

FAKE_BROKER = """#!%s
import os, signal, socket, sys, time
args = sys.argv[1:]
clone = args[args.index("--clone") + 1]
with open(os.environ["FAKE_Modal_LOG"], "a") as f:
    f.write("%%d %%s | %%s\\n" %% (os.getpid(), os.environ.get("FAKE_VENV"), " ".join(args)))
path = os.path.join(clone, ".nsight", "modal.sock")
s = socket.socket(socket.AF_UNIX)
os.chdir(os.path.join(clone, ".nsight"))  # as the real broker does: bound by name, any depth
s.bind("modal.sock")
s.listen()
def bye(*_):
    os.unlink(path)
    sys.exit(0)
signal.signal(signal.SIGTERM, bye)
while True:
    time.sleep(1)
""" % sys.executable

# A venv's bin/python: the SDK check (-c) succeeds, anything else runs the real interpreter,
# marked as run from the venv.
FAKE_VENV_PYTHON = """#!/bin/sh
if [ "$1" = "-c" ]; then exit 0; fi
FAKE_VENV=1 exec %s "$@"
""" % sys.executable


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.libexec = self.base / "libexec"
        self.libexec.mkdir()
        for entry in LIBEXEC.iterdir():
            if entry.name == "__pycache__":
                continue
            (self.libexec / entry.name).symlink_to(entry)
        # The installed layout: the helper three levels below the core's libexec.
        host = self.libexec / "integrations" / "modal" / "host"
        host.mkdir(parents=True)
        (host / "nsight_modal").symlink_to(HOST / "nsight_modal")
        self.script = host / "session"
        self.script.write_text(HELPER.read_text())
        self.script.chmod(0o755)
        broker = host / "broker"
        broker.write_text(FAKE_BROKER)
        broker.chmod(0o755)
        self.nsight_home = self.base / "home"
        self.nsight_home.mkdir()
        self.clone = self.base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.sock = self.clone / ".nsight" / "modal.sock"
        self.fake_log = self.base / "fake.log"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("NSIGHT_", "FAKE_"))}
        self.env.update(NSIGHT_HOME=str(self.nsight_home), FAKE_Modal_LOG=str(self.fake_log))
        self.addCleanup(self.kill_fakes)

    def kill_fakes(self):
        if not self.fake_log.exists():
            return
        for line in self.fake_log.read_text().splitlines():
            try:
                os.kill(int(line.split()[0]), signal.SIGKILL)
            except OSError:
                pass

    def configure(self, key=True, venv=True):
        if key:
            nsight_modal.save(self.nsight_home, TOKEN_ID, TOKEN_SECRET)
        if venv:
            python = self.nsight_home / "modal" / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text(FAKE_VENV_PYTHON)
            python.chmod(0o755)

    def helper(self, *args):
        p = subprocess.run([sys.executable, str(self.script), *args], env=self.env,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def launches(self):
        return self.fake_log.read_text().splitlines() if self.fake_log.exists() else []


class NoKey(Base):
    def test_start_is_a_silent_no_op(self):
        self.configure(key=False)
        self.assertEqual(self.helper("start", "s1", str(self.clone)), (0, "", ""))
        self.assertEqual(self.launches(), [])

    def test_a_token_in_the_env_file_is_no_token(self):
        self.configure(key=False)
        (self.nsight_home / "env").write_text(
            "MODAL_TOKEN_ID=%s\nMODAL_TOKEN_SECRET=%s\n" % (TOKEN_ID, TOKEN_SECRET))
        self.assertEqual(self.helper("start", "s1", str(self.clone)), (0, "", ""))

    def test_a_broken_credential_file_is_reported_and_starts_nothing(self):
        self.configure(key=False)
        d = self.nsight_home / "credentials" / "modal"
        d.mkdir(parents=True, mode=0o700)
        (d / "modal.json").write_text("not json")
        (d / "modal.json").chmod(0o600)
        code, out, err = self.helper("start", "s1", str(self.clone))
        self.assertEqual((code, out), (0, ""))
        self.assertIn("nsight configure modal", err)
        self.assertEqual(self.launches(), [])

    def test_status_says_not_configured(self):
        self.assertEqual(self.helper("status", "s1"), (0, "not-configured\n", ""))


class NoVenv(Base):
    def test_a_token_without_the_venv_says_how_to_fix_it_and_starts_nothing(self):
        self.configure(venv=False)
        code, out, err = self.helper("start", "s1", str(self.clone))
        self.assertEqual((code, out), (0, ""))
        self.assertIn("nsight configure modal", err)
        self.assertNotIn(TOKEN_SECRET, err)
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.helper("status", "s1")[1], "not-configured\n")


class Running(Base):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_start_runs_the_broker_under_the_venv_python_and_the_token_is_in_no_argument(self):
        code, out, err = self.helper("start", "s1", str(self.clone))
        self.assertEqual(code, 0)
        self.assertTrue(self.sock.is_socket())
        (launch,) = self.launches()
        self.assertIn(" 1 | --session s1 --clone %s" % self.clone, launch)
        self.assertEqual(self.helper("status", "s1"), (0, "running\n", ""))
        self.assertNotIn(TOKEN_SECRET, launch + out + err)

    def test_the_wait_constants(self):
        """The broker binds before it asks Modal anything, so the start wait is short. close()
        gives each running job up to CLOSE_WAIT_S to write its summary after its Modal Sandbox
        is stopped: a helper that kills the broker sooner leaves the record unfinished. Remove
        has the broker forget what the session keeps on Modal."""
        module = load_script(HELPER, "nsight_modal_session_t")
        self.assertLessEqual(module.HELPER.START_WAIT_S, 15)
        self.assertGreater(module.HELPER.STOP_WAIT_S, CLOSE_WAIT_S)
        self.assertTrue(module.HELPER.forget)

    def test_the_usage_is_printed_for_a_wrong_command(self):
        code, out, err = self.helper("start", "s1")
        self.assertEqual(code, 2)
        self.assertIn("nsight-modal-session start", err)


if __name__ == "__main__":
    unittest.main()
