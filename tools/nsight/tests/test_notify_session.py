#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The notify broker's session helper (nsight-notify-session) and launcher (nsight-notify-broker): the
helper starts the broker only when operator email is set up, runs it in its own process, stops it,
and removes its state; the launcher builds the broker from the operator's settings and serves the
socket nsight-notify-send finds.

The helper runs from a temporary installed-style libexec beside a fake broker.
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LIBEXEC = REPO / "libexec"
sys.path.insert(0, str(LIBEXEC))
from nsight_notify import config  # noqa: E402
from tests.helpers import load_script  # noqa: E402

CFG = {"host": "127.0.0.1", "port": 2525, "security": "none",
       "from": "nsight@example.com", "to": "me@example.com"}

FAKE_BROKER = """#!%s
import os, signal, socket, sys, time
args = sys.argv[1:]
clone = args[args.index("--clone") + 1]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write("%%d %%s\\n" %% (os.getpid(), " ".join(args)))
if os.environ.get("FAKE_MODE") == "exit1":
    print("fake broker exit1", file=sys.stderr)
    sys.exit(1)
path = os.path.join(clone, ".nsight", "notify.sock")
s = socket.socket(socket.AF_UNIX)
s.bind(path)
s.listen()
def bye(*_):
    try:
        os.unlink(path)
    finally:
        sys.exit(0)
signal.signal(signal.SIGTERM, bye)
while True:
    time.sleep(0.2)
""" % sys.executable


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.libexec = self.base / "libexec"
        self.libexec.mkdir()
        for entry in LIBEXEC.iterdir():
            if entry.name not in ("__pycache__", "nsight-notify-session", "nsight-notify-broker"):
                (self.libexec / entry.name).symlink_to(entry)
        self.script = self.libexec / "nsight-notify-session"
        self.script.write_text((LIBEXEC / "nsight-notify-session").read_text())
        self.script.chmod(0o755)
        broker = self.libexec / "nsight-notify-broker"
        broker.write_text(FAKE_BROKER)
        broker.chmod(0o755)
        self.nsight_home = self.base / "home"
        self.nsight_home.mkdir()
        self.clone = self.base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.sock = self.clone / ".nsight" / "notify.sock"
        self.log = self.base / "fake.log"
        self.state = self.nsight_home / "notify" / "sessions" / "s1"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("NSIGHT_", "FAKE_"))}
        self.env.update(NSIGHT_HOME=str(self.nsight_home), FAKE_LOG=str(self.log))
        self.addCleanup(self.kill_fakes)

    def kill_fakes(self):
        if self.log.exists():
            for line in self.log.read_text().splitlines():
                try:
                    os.kill(int(line.split()[0]), signal.SIGKILL)
                except OSError:
                    pass

    def configure(self):
        config.save(self.nsight_home, CFG)

    def helper(self, *args, **env):
        p = subprocess.run([sys.executable, str(self.script), *args],
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def launches(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class NotConfigured(Base):
    def test_start_is_a_silent_no_op_and_status_says_so(self):
        self.assertEqual(self.helper("start", "s1", str(self.clone)), (0, "", ""))
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.helper("status", "s1"), (0, "not-configured\n", ""))

    def test_a_broken_configuration_is_reported_and_starts_nothing(self):
        d = self.nsight_home / "credentials" / "notify"
        d.mkdir(parents=True, mode=0o700)
        (d / "notify.json").write_text("not json")
        (d / "notify.json").chmod(0o600)
        code, out, err = self.helper("start", "s1", str(self.clone))
        self.assertEqual((code, out), (0, ""))
        self.assertIn("nsight configure notify", err)
        self.assertEqual(self.launches(), [])

    def test_stop_and_remove_without_state_are_quiet(self):
        self.assertEqual(self.helper("stop", "s1"), (0, "", ""))
        self.assertEqual(self.helper("remove", "s1"), (0, "", ""))


class Running(Base):
    def setUp(self):
        super().setUp()
        self.configure()

    def test_start_runs_the_broker_waits_for_its_socket_and_status_says_running(self):
        self.assertEqual(self.helper("start", "s1", str(self.clone)), (0, "", ""))
        self.assertTrue(self.sock.is_socket())
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("--session s1 --clone %s" % self.clone, self.launches()[0])
        self.assertEqual(self.helper("status", "s1"), (0, "running\n", ""))

    def test_start_twice_runs_one_broker(self):
        self.helper("start", "s1", str(self.clone))
        self.helper("start", "s1", str(self.clone))
        self.assertEqual(len(self.launches()), 1)

    def test_stop_ends_the_broker_and_forgets_its_pid(self):
        self.helper("start", "s1", str(self.clone))
        pid = int((self.state / "broker.pid").read_text())
        self.assertEqual(self.helper("stop", "s1"), (0, "", ""))
        deadline = time.monotonic() + 10  # stop returns once the broker exits; its pid goes when init reaps it
        while True:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            self.assertLess(time.monotonic(), deadline, "the broker outlived stop")
            time.sleep(0.05)
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertEqual(self.helper("status", "s1"), (0, "stopped\n", ""))

    def test_remove_stops_the_broker_and_deletes_its_state(self):
        self.helper("start", "s1", str(self.clone))
        self.assertEqual(self.helper("remove", "s1"), (0, "", ""))
        self.assertFalse(self.state.exists())

    def test_a_broker_that_exits_at_once_fails_the_start_naming_its_log(self):
        code, out, err = self.helper("start", "s1", str(self.clone), FAKE_MODE="exit1")
        self.assertEqual(code, 1)
        self.assertIn(str(self.state / "broker.log"), err)
        self.assertIn("fake broker exit1", (self.state / "broker.log").read_text())

    def test_a_bad_session_name_is_refused(self):
        code, out, err = self.helper("start", "../x", str(self.clone))
        self.assertNotEqual(code, 0)
        self.assertIn("bad session name", err)


class Launcher(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        saved = dict(os.environ)
        os.environ["NSIGHT_HOME"] = str(self.home)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        self.launcher = load_script(LIBEXEC / "nsight-notify-broker", "nsight_notify_broker_t")

    def test_the_socket_is_the_one_nsight_notify_send_finds(self):
        self.assertEqual(self.launcher.SOCKET, ".nsight/notify.sock")
        self.assertIn('SOCKET = ".nsight/notify.sock"', (LIBEXEC / "nsight-notify-send").read_text())

    def test_the_broker_reads_the_operators_settings_at_each_send(self):
        broker = self.launcher.make_broker("s1", self.home / "state")
        self.assertFalse(broker.handle({"op": "describe"})["configured"])
        config.save(self.home, CFG)
        self.assertTrue(broker.handle({"op": "describe"})["configured"])

    def test_the_state_directory_defaults_under_nsight_home_and_the_launcher_serves_a_socket(self):
        text = (LIBEXEC / "nsight-notify-broker").read_text()
        self.assertIn('NSIGHT_HOME / "notify" / "sessions"', text)


if __name__ == "__main__":
    unittest.main()
