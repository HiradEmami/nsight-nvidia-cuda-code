#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the local broker's session helper (host/session): its host check (the GPU probe,
which stop and remove never ask), the broker command, the job containers stop removes, its test
hooks and its start wait. nsightbrokers.lifecycle.SessionHelper itself is tested by
tests/test_session_helper.py.

The helper spawns the real broker with NSIGHT_LOCAL_NO_GPU=1 (test-only), so it starts on
macOS; every test stops what it started. Podman is a fake that logs its calls.
"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import load_script

LOCAL = Path(__file__).resolve().parent.parent
HOST = LOCAL / "host"
REPO_ROOT = LOCAL.parents[1]
sys.path.insert(0, str(REPO_ROOT / "libexec"))
sys.path.insert(0, str(HOST))

HELPER = HOST / "session"
FAKE_PODMAN = """#!/bin/sh
echo "$*" >> "$PODMAN_LOG"
case "$1" in ps) printf 'nsight-local-s1-j1\\nnsight-local-s1-probe\\n' ;; esac
exit 0
"""

# Honours `--filter name=REGEX` with re.search on a fixed list, as podman does.
REGEX_PODMAN = f"""#!{sys.executable}
import os, re, sys
a = sys.argv[1:]
open(os.environ["PODMAN_LOG"], "a").write(" ".join(a) + "\\n")
if a[0] == "ps":
    rx = [x.split("=", 1)[1] for x in a if x.startswith("name=")][0]
    for n in ("nsight-local-s1-j0001", "nsight-local-s1-probe", "nsight-local-s1-home",
              "nsight-local-s1-limits", "nsight-local-s1-other", "nsight-local-s1-x-j0001",
              "nsight-local-s10-j0001"):
        if re.search(rx, n):
            print(n)
"""


def load_helper(env):
    """The helper script as a module, imported under `env` (its constants read it)."""
    with mock.patch.dict(os.environ, env, clear=True):
        return load_script(HELPER, "nsight_local_session_t")


class LocalSession(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.nsight_home, self.clone = base / "home", base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.log = base / "podman.log"
        podman = base / "podman"
        podman.write_text(FAKE_PODMAN)
        podman.chmod(0o755)
        self.env = dict(os.environ, NSIGHT_HOME=str(self.nsight_home), NSIGHT_LOCAL_NO_GPU="1",
                        NSIGHT_LOCAL_TEST="1", NSIGHT_LOCAL_PODMAN=str(podman), PODMAN_LOG=str(self.log),
                        PYTHONPATH=str(REPO_ROOT / "libexec"))  # as nsight_integrations.host_env
        self.state = self.nsight_home / "local" / "sessions" / "s1"
        self.sock = self.clone / ".nsight" / "local.sock"
        self.addCleanup(self.helper, "stop", "s1")

    def helper(self, *args, env=None):
        p = subprocess.run([sys.executable, str(HELPER), *args], env=env or self.env,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout.strip(), p.stderr

    def pid(self):
        return int((self.state / "broker.pid").read_text())

    def test_start_runs_the_broker_and_status(self):
        self.assertEqual(self.helper("status", "s1")[1], "stopped")
        self.assertEqual(self.helper("start", "s1", str(self.clone))[0], 0)
        self.assertTrue(self.sock.is_socket())
        self.assertEqual(self.helper("status", "s1")[1], "running")

    def test_stop_kills_broker_and_removes_containers(self):
        self.helper("start", "s1", str(self.clone))
        pid = self.pid()
        self.assertEqual(self.helper("stop", "s1")[0], 0)
        with self.assertRaises(OSError):
            os.kill(pid, 0)
        self.assertFalse(self.sock.exists())
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertEqual(self.helper("status", "s1")[1], "stopped")
        calls = self.log.read_text()
        self.assertIn("ps -a --filter name=^nsight-local-s1-", calls)
        self.assertIn("rm -f -t 0 nsight-local-s1-j1", calls)
        self.assertIn("rm -f -t 0 nsight-local-s1-probe", calls)

    def test_missing_podman_is_not_an_error(self):
        env = dict(self.env, NSIGHT_LOCAL_PODMAN="/nonexistent/podman")
        self.helper("start", "s1", str(self.clone))
        self.assertEqual(self.helper("stop", "s1", env=env)[0], 0)

    def test_unavailable_host_is_a_silent_no_op(self):
        env = self.probe_fails()
        self.assertEqual(self.helper("start", "s1", str(self.clone), env=env),
                         (0, "", ""))
        self.assertFalse(self.state.exists())
        self.assertFalse(self.sock.exists())
        self.assertEqual(self.helper("status", "s1", env=env)[1], "unavailable")
        self.assertEqual(self.helper("stop", "s1", env=env)[0], 0)
        self.assertFalse(self.log.exists())

    def probe_fails(self):
        """The environment of a host whose GPU probe fails (as a transient nvidia-smi
        failure would): no test GPU hook, no nvidia-smi, no CDI spec."""
        env = {k: v for k, v in self.env.items() if k != "NSIGHT_LOCAL_NO_GPU"}
        env.update(NSIGHT_LOCAL_NVIDIA_SMI="/nonexistent/nvidia-smi",
                   NSIGHT_LOCAL_CDI_SPECS="/nonexistent/cdi.json")
        return env

    def test_stop_kills_a_running_broker_even_when_the_probe_fails(self):
        self.assertEqual(self.helper("start", "s1", str(self.clone))[0], 0)
        pid = self.pid()
        self.assertEqual(self.helper("stop", "s1", env=self.probe_fails())[0], 0)
        self.assertTrue(self.until_dead(pid), "the broker is still running")
        self.assertFalse((self.state / "broker.pid").exists())
        calls = self.log.read_text()
        self.assertIn("rm -f -t 0 nsight-local-s1-j1", calls)
        self.assertIn("rm -f -t 0 nsight-local-s1-probe", calls)

    def test_status_says_why_local_jobs_are_unavailable(self):
        code, out, err = self.helper("status", "s1", env=self.probe_fails())
        self.assertEqual((code, out), (0, "unavailable"))
        self.assertIn("local jobs need", err)

    def test_the_production_start_wait_is_a_minute(self):
        env = {k: v for k, v in self.env.items() if k != "NSIGHT_LOCAL_TEST"}
        env["NSIGHT_LOCAL_START_WAIT_S"] = "1"
        self.assertEqual(load_helper(env).HELPER.START_WAIT_S, 60)

    def until_dead(self, pid, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return True
            time.sleep(0.05)
        return False

    def test_stop_removes_only_its_own_sessions_containers(self):
        podman = Path(self._tmp.name) / "regex-podman"
        podman.write_text(REGEX_PODMAN)
        podman.chmod(0o755)
        env = dict(self.env, NSIGHT_LOCAL_PODMAN=str(podman))
        self.helper("start", "s1", str(self.clone))
        self.log.write_text("")  # what `start` logged is not what stop removes
        self.assertEqual(self.helper("stop", "s1", env=env)[0], 0)
        removed = [c.split()[-1] for c in self.log.read_text().splitlines()
                   if c.startswith("rm -f")]
        self.assertEqual(set(removed), {"nsight-local-s1-j0001", "nsight-local-s1-probe",
                                        "nsight-local-s1-home", "nsight-local-s1-limits"})
        self.assertIn("name=^nsight-local-s1-", self.log.read_text())

    def test_stop_without_state_still_removes_containers_on_a_capable_host(self):
        self.assertEqual(self.helper("stop", "s1")[0], 0)
        self.assertIn("rm -f -t 0 nsight-local-s1-j1", self.log.read_text())
        self.assertIn("rm -f -t 0 nsight-local-s1-probe", self.log.read_text())

    def test_no_gpu_needs_the_test_marker(self):
        env = dict(self.probe_fails(), NSIGHT_LOCAL_NO_GPU="1")
        del env["NSIGHT_LOCAL_TEST"]
        self.assertEqual(self.helper("start", "s1", str(self.clone), env=env), (0, "", ""))
        self.assertFalse(self.state.exists())

    def test_agent_never_mounts_local_state(self):
        src = (REPO_ROOT / "bin" / "nsight").read_text()
        body = src[src.index("_agent_volumes() {"):]
        body = body[:body.index("\n}\n")]
        self.assertNotRegex(body, r"-v\s+\"?\$\{?NSIGHT_HOME\}?/local")
        self.assertNotIn("local/sessions", body)


if __name__ == "__main__":
    unittest.main()
