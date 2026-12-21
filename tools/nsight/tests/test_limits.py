#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""tests/limits.py itself: nothing run under it survives the test, a killed test runner,
a command that starts its own session, or a memory runaway.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tests.limits import run_limited  # noqa: E402

# A runner: runs `sh -c CMD` under run_limited and waits.
RUNNER = """import sys; sys.path.insert(0, %r)
from tests.limits import run_limited
run_limited(["/bin/sh", "-c", sys.argv[1]], timeout=60)
""" % str(REPO)

# A runner caught between starting the guard and registering it: the main thread holds the
# registry lock when the signal's handler runs.
RUNNER_HOLDING_LOCK = """import sys, threading, time; sys.path.insert(0, %r)
import tests.limits as limits
threading.Thread(target=limits.run_limited, args=(["/bin/sh", "-c", sys.argv[1]],),
                 kwargs={"timeout": 60}, daemon=True).start()
with limits._LOCK:
    time.sleep(60)
""" % str(REPO)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                         text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


class Limits(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pidfile = Path(self._tmp.name) / "pid"

    def start_runner(self, cmd, runner=RUNNER):
        runner = subprocess.Popen([sys.executable, "-c", runner, cmd], start_new_session=True)
        self.addCleanup(self.reap, runner)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (self.pidfile.exists()
                                                   and self.pidfile.read_text().strip()):
            time.sleep(0.05)
        self.assertTrue(self.pidfile.exists(), "the command never started")
        return runner, int(self.pidfile.read_text().split()[0])

    @staticmethod
    def reap(runner):
        try:
            os.killpg(runner.pid, signal.SIGKILL)
        except OSError:
            pass
        runner.wait(timeout=10)

    def gone_within(self, pid, seconds=15):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not alive(pid):
                return True
            time.sleep(0.05)
        try:
            os.kill(pid, signal.SIGKILL)  # never leave it behind, even when the test fails
        except OSError:
            pass
        return False

    def test_a_runner_killed_with_sigterm_leaves_nothing(self):
        runner, child = self.start_runner("echo $$ > %s; exec sleep 77" % self.pidfile)
        os.kill(runner.pid, signal.SIGTERM)
        self.assertTrue(self.gone_within(child))

    def test_a_sigterm_while_the_runner_holds_the_registry_lock_leaves_nothing(self):
        runner, child = self.start_runner("echo $$ > %s; exec sleep 77" % self.pidfile,
                                          runner=RUNNER_HOLDING_LOCK)
        os.kill(runner.pid, signal.SIGTERM)
        self.assertTrue(self.gone_within(child))
        self.assertEqual(runner.wait(timeout=15), -signal.SIGTERM)

    @unittest.skipUnless(os.path.isdir("/proc/self/task"), "reads thread masks from /proc")
    def test_only_the_main_thread_can_take_the_runners_sigterm_and_sighup(self):
        # A thread of run_limited's that took one would leave the main thread asleep in its
        # wait for the command, the handler not run. The command reads each thread's mask
        # once the watcher thread exists.
        me = os.getpid()
        script = ('while [ "$(ls /proc/%d/task | wc -l)" -lt 2 ]; do sleep 0.01; done; '
                  'for t in /proc/%d/task/*; do [ "${t##*/}" = %d ] || '
                  'echo "${t##*/} $(grep SigBlk "$t/status")"; done') % (me, me, me)
        r = run_limited(["/bin/sh", "-c", script], timeout=30)
        threads = r.stdout.splitlines()
        self.assertTrue(threads, r.stderr)
        for line in threads:
            blocked = int(line.split()[-1], 16)
            for sig in (signal.SIGTERM, signal.SIGHUP):
                self.assertTrue(blocked & 1 << (sig - 1), "%s unblocked: %s" % (sig.name, line))

    def test_a_runner_killed_with_sigkill_leaves_nothing(self):
        runner, child = self.start_runner("echo $$ > %s; exec sleep 77" % self.pidfile)
        os.kill(runner.pid, signal.SIGKILL)
        self.assertTrue(self.gone_within(child))

    def test_a_command_that_starts_its_own_session_is_killed_too(self):
        script = Path(self._tmp.name) / "setsid.py"
        script.write_text("import os, sys, time\nos.setsid()\n"
                          "open(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(77)\n")
        cmd = "%s %s %s & wait" % (sys.executable, script, self.pidfile)
        runner, child = self.start_runner(cmd)
        os.kill(runner.pid, signal.SIGKILL)
        self.assertTrue(self.gone_within(child))

    def double_fork(self, keep_stdout):
        """A daemon: sh forks a subshell that forks sleep and exits, so sleep ends up with
        ppid 1, in a tree and a group of its own (the guard's tree no longer holds it)."""
        redirect = "" if keep_stdout else " >/dev/null 2>&1"
        return ["/bin/sh", "-c", "( sleep 77%s & echo $! > %s ) &" % (redirect, self.pidfile)]

    def test_a_double_forked_daemon_does_not_survive_the_command(self):
        started = time.monotonic()
        r = run_limited(self.double_fork(keep_stdout=False), timeout=30)
        self.assertLess(time.monotonic() - started, 20)
        self.assertTrue(self.pidfile.exists(), r.stderr)
        self.assertTrue(self.gone_within(int(self.pidfile.read_text())))

    def test_a_daemon_holding_stdout_does_not_outlast_the_timeout(self):
        started = time.monotonic()
        r = run_limited(self.double_fork(keep_stdout=True), timeout=3)
        self.assertLess(time.monotonic() - started, 12)
        self.assertTrue(self.gone_within(int(self.pidfile.read_text())))

    def test_a_daemon_in_its_own_session_holding_the_pipes_does_not_hang_it(self):
        # It leaves the tree and the group; run_limited still returns soon after the
        # timeout. (Killing it needs Linux's subreaper or a visible environment tag: on
        # macOS a Python daemon's environment is not readable by ps, so it is killed here.)
        script = Path(self._tmp.name) / "df.py"
        script.write_text("import os, sys, time\nif os.fork(): os._exit(0)\nos.setsid()\n"
                          "if os.fork(): os._exit(0)\n"
                          "open(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(40)\n")
        started = time.monotonic()
        r = run_limited([sys.executable, str(script), str(self.pidfile)], timeout=3)
        self.assertLess(time.monotonic() - started, 15)
        deadline = time.monotonic() + 10
        while not self.pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if self.pidfile.exists():
            self.gone_within(int(self.pidfile.read_text()), seconds=0.1)  # killed either way

    def test_timeout_and_memory(self):
        r = run_limited(["sleep", "77"], timeout=1)
        self.assertEqual(r.stopped, "timeout")
        r = run_limited([sys.executable, "-c",
                         "b = bytearray()\nwhile True: b += bytes(20 << 20)"], timeout=30)
        if sys.platform == "darwin":  # no memory rlimit: the RSS watchdog stops it
            self.assertEqual(r.stopped, "memory")
        else:  # RLIMIT_AS refuses the allocation before the watchdog's next look
            self.assertIn(r.stopped, (None, "memory"))
            self.assertIn("MemoryError", r.stderr)


if __name__ == "__main__":
    unittest.main()
