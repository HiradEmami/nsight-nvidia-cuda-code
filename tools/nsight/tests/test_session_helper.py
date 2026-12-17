#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsightbrokers.lifecycle.SessionHelper, the session helper every integration's host/session is,
run in-process on a fake broker launcher: start (one broker per session, a stale pid or socket,
a broker that exits or never binds), stop (SIGTERM, then SIGKILL), remove (with forget, the
broker launcher's --forget first; the state removed without following a link), status, the
configuration gate, session names and the usage. What an integration's host/session adds (its
gate, its interpreter, its wait constants, its stop_extra) is tested by its own tests/.

Run: uv run python -m unittest tests.test_session_helper
"""
import io
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from tests.limits import track

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_proc  # noqa: E402
import nsight_safefs  # noqa: E402
from nsightbrokers import lifecycle, wire  # noqa: E402
from nsightbrokers.lifecycle import SessionHelper  # noqa: E402

# MODE: serve (bind x.sock in the clone's .nsight, by name, and remove it on SIGTERM), stubborn
# (serve, ignoring SIGTERM), exit1, hang (never bind); forget-fails for --forget.
FAKE_BROKER = """import os, signal, socket, sys, time
MODE, LOG = %r, %r
args = sys.argv[1:]
if "--forget" in args:
    with open(LOG + ".forget", "a") as f:
        f.write(" ".join(args) + "\\n")
    if MODE == "forget-fails":
        print("nsight-x-broker: not removed from the substrate: the image img-1", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
with open(LOG, "a") as f:
    f.write("%%d %%s\\n" %% (os.getpid(), " ".join(args)))
null, st = os.stat(os.devnull), os.fstat(0)
print("fake broker", MODE, "own-session", os.getsid(0) == os.getpid(),
      "stdin-null", (st.st_dev, st.st_ino) == (null.st_dev, null.st_ino), flush=True)
print("to-stderr", file=sys.stderr, flush=True)
if MODE == "exit1":
    sys.exit(1)
if MODE == "hang":
    time.sleep(120)
os.chdir(os.path.join(args[args.index("--clone") + 1], ".nsight"))
s = socket.socket(socket.AF_UNIX)
s.bind("x.sock")
s.listen()
if MODE == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
else:
    def bye(*_):
        os.unlink("x.sock")
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
while True:
    time.sleep(1)
"""

# One start from its own process (racing starts take the session's lock from each).
RACER = """import sys
sys.path.insert(0, %r)
from nsightbrokers.lifecycle import SessionHelper
sys.exit(SessionHelper("x", "X", "X jobs", sessions=%r, broker=%r).start("s1", %r))
"""

USAGE_DOC = """X's session helper.

Usage:
  nsight-x-session start  NAME CLONE
  nsight-x-session stop   NAME
  nsight-x-session remove NAME
  nsight-x-session status NAME

More.
"""


def dead(pid):
    """Whether pid has exited (a zombie of this process is reaped)."""
    try:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return True
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def until_dead(pid, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if dead(pid):
            return True
        time.sleep(0.05)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.sessions = self.base / "sessions"
        self.state = self.sessions / "s1"
        self.clone = self.base / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        self.sock = self.clone / ".nsight" / "x.sock"
        self.log = self.base / "fake.log"
        self.forgets = Path(str(self.log) + ".forget")
        self.broker = self.base / "broker"
        self.mode("serve")
        self.gate = None
        self.extra = []
        self.helper = SessionHelper(
            "x", "X", "X jobs", sessions=self.sessions, broker=self.broker,
            configured=lambda: self.gate, stop_extra=self.extra.append, forget=True)
        self.helper.START_WAIT_S, self.helper.STOP_WAIT_S = 10, 10
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(wire.BIND_DIR_ENV, None)
        self.addCleanup(self.kill_fakes)

    def mode(self, mode):
        self.broker.write_text(FAKE_BROKER % (mode, str(self.log)))

    def kill_fakes(self):
        for pid in self.launched():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            until_dead(pid, timeout=5)

    def launches(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def launched(self):
        return [int(line.split()[0]) for line in self.launches()]

    def call(self, method, *args):
        """(rc, stdout, stderr) of one helper method. A started broker outlives its Popen,
        as it outlives the helper's process."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), \
                warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            rc = getattr(self.helper, method)(*args)
        return rc, out.getvalue(), err.getvalue()

    def start(self):
        return self.call("start", "s1", str(self.clone))

    def status(self):
        return self.call("status", "s1")[1]

    def pid(self):
        return int((self.state / "broker.pid").read_text())

    def did_not_start(self):
        return (1, "", "nsight-x-session: the X broker did not start; see %s\n"
                % (self.state / "broker.log"))


class Start(Base):
    def test_start_spawns_the_broker_and_waits_for_its_socket(self):
        self.assertEqual(self.status(), "stopped\n")
        self.assertEqual(self.start(), (0, "", ""))
        self.assertTrue(self.sock.is_socket())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)  # the operator's only
        pid = self.pid()
        self.assertEqual((self.state / "broker.pid").read_text(), "%d\n" % pid)
        self.assertEqual(self.launches(), ["%d --session s1 --clone %s" % (pid, self.clone)])
        # its own session, stdin from /dev/null, stdout and stderr appended to the log
        self.assertEqual((self.state / "broker.log").read_text(),
                         "fake broker serve own-session True stdin-null True\nto-stderr\n")
        self.assertEqual(self.status(), "running\n")
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ["broker.log", "broker.pid", "start.lock"])

    def test_start_twice_runs_one_broker(self):
        self.start()
        pid = self.pid()
        self.assertEqual(self.start(), (0, "", ""))
        self.assertEqual((self.pid(), self.launched()), (pid, [pid]))

    def test_racing_starts_leave_exactly_one_broker(self):
        racer = RACER % (str(REPO / "libexec"), str(self.sessions), str(self.broker),
                         str(self.clone))
        procs = [track(subprocess.Popen([sys.executable, "-c", racer])) for _ in range(4)]
        self.assertEqual([p.wait(timeout=60) for p in procs], [0] * 4)
        self.assertEqual(self.launched(), [self.pid()])

    def test_the_log_is_appended(self):
        self.state.mkdir(parents=True)
        (self.state / "broker.log").write_text("earlier\n")
        self.start()
        self.assertTrue((self.state / "broker.log").read_text().startswith(
            "earlier\nfake broker serve"))

    def test_a_stale_pid_file_is_replaced(self):
        for stale in ("junk", "%d\n" % os.getpid()):
            with self.subTest(stale=stale):
                self.state.mkdir(parents=True, exist_ok=True)
                (self.state / "broker.pid").write_text(stale)
                self.assertEqual(self.status(), "stopped\n")
                self.assertEqual(self.start(), (0, "", ""))
                self.assertNotEqual(self.pid(), os.getpid())
                self.assertEqual(self.status(), "running\n")
                self.call("stop", "s1")

    def test_a_stale_socket_is_removed_before_the_broker_starts(self):
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.sock))
        stale.close()  # a bound-and-abandoned socket file, as a crashed broker leaves
        self.mode("exit1")
        self.assertEqual(self.start(), self.did_not_start())
        self.assertFalse(os.path.lexists(self.sock))

    def test_a_broker_that_exits_fails_the_start_at_once_and_forgets_its_pid(self):
        self.mode("exit1")
        t0 = time.monotonic()
        self.assertEqual(self.start(), self.did_not_start())
        self.assertLess(time.monotonic() - t0, 5)
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertTrue((self.state / "broker.log").read_text().startswith("fake broker exit1"))
        self.assertEqual(self.status(), "stopped\n")

    def test_a_missing_broker_fails_the_start(self):
        self.broker.unlink()
        self.assertEqual(self.start(), self.did_not_start())
        self.assertIn(str(self.broker), (self.state / "broker.log").read_text())

    def test_a_broker_that_never_binds_fails_the_start_and_is_stopped(self):
        self.mode("hang")
        self.helper.START_WAIT_S = 0.5
        t0 = time.monotonic()
        self.assertEqual(self.start(), self.did_not_start())
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(until_dead(self.launched()[0]),
                        "the broker the helper gave up on still runs")
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertEqual(self.status(), "stopped\n")

    def test_liveness_without_proc_goes_through_ps(self):
        with mock.patch.object(nsight_proc, "PROC", "/nonexistent-proc"):
            self.assertEqual(self.start(), (0, "", ""))
            pid = self.pid()
            self.assertEqual(self.status(), "running\n")
            self.assertEqual(self.start(), (0, "", ""))
            self.assertEqual(self.launched(), [pid])
            self.assertEqual(self.call("stop", "s1"), (0, "", ""))
            self.assertTrue(until_dead(pid))
            self.assertEqual(self.status(), "stopped\n")


class StaleSocket(unittest.TestCase):
    """lifecycle.remove_stale_socket: only the session's socket name, only a socket, and
    without following a link."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.clone = self.base / "clone"
        self.nsight = self.clone / ".nsight"
        self.nsight.mkdir(parents=True)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(wire.BIND_DIR_ENV, None)

    def stale(self, path):
        s = socket.socket(socket.AF_UNIX)
        s.bind(str(path))
        s.close()

    def remove(self):
        lifecycle.remove_stale_socket(self.clone, "x.sock")

    def test_only_its_own_socket_name_and_only_a_socket(self):
        self.stale(self.nsight / "x.sock")
        self.stale(self.nsight / "other.sock")
        self.remove()
        self.assertFalse(os.path.lexists(self.nsight / "x.sock"))
        self.assertTrue((self.nsight / "other.sock").is_socket())
        (self.nsight / "x.sock").write_text("a file, not a socket")
        self.remove()
        self.assertEqual((self.nsight / "x.sock").read_text(), "a file, not a socket")

    def test_a_linked_nsight_dir_is_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        self.stale(outside / "x.sock")
        self.nsight.rmdir()
        self.nsight.symlink_to(outside)
        self.remove()
        self.assertTrue((outside / "x.sock").is_socket())

    def test_a_linked_socket_is_not_followed(self):
        self.stale(self.base / "s")
        (self.nsight / "x.sock").symlink_to(self.base / "s")
        self.remove()
        self.assertTrue((self.nsight / "x.sock").is_symlink())  # a link is not a socket
        self.assertTrue((self.base / "s").is_socket())


class Stop(Base):
    def test_stop_terminates_the_broker_and_removes_its_pid_file(self):
        self.start()
        pid = self.pid()
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertTrue(until_dead(pid))
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertFalse(self.sock.exists())
        self.assertTrue((self.state / "broker.log").exists())
        self.assertEqual(self.status(), "stopped\n")
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertEqual(self.extra, ["s1", "s1"])

    def test_stop_without_state_creates_nothing(self):
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.extra, ["s1"])

    def test_a_pid_file_that_is_not_the_brokers(self):
        self.state.mkdir(parents=True)
        (self.state / "broker.pid").write_text("%d\n" % os.getpid())
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertFalse(dead(os.getpid()))

    def test_a_pid_path_that_is_a_directory(self):
        (self.state / "broker.pid").mkdir(parents=True)
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertTrue((self.state / "broker.pid").is_dir())

    @unittest.skipIf(os.geteuid() == 0, "root may unlink in a read-only directory")
    def test_a_pid_file_it_may_not_remove(self):
        self.state.mkdir(parents=True)
        (self.state / "broker.pid").write_text("garbage\n")
        self.state.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(self.state.chmod, 0o700)
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertTrue((self.state / "broker.pid").exists())

    def kills(self, pids, kill=None):
        """The signals stop sends while broker_pid answers `pids` in turn (the last for good)."""
        answers, calls = list(pids), []

        def broker_pid(name):
            return answers.pop(0) if len(answers) > 1 else answers[0]

        def record(pid, sig):
            calls.append((pid, sig))
            if kill:
                raise kill
        self.helper.STOP_WAIT_S = 0.3
        with mock.patch.object(self.helper, "broker_pid", side_effect=broker_pid), \
                mock.patch("os.kill", side_effect=record):
            self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        return calls

    def test_term_then_kill_then_the_pid_file_is_removed(self):
        self.state.mkdir(parents=True)
        (self.state / "broker.pid").write_text("12345\n")
        self.assertEqual(self.kills([12345]), [(12345, signal.SIGTERM), (12345, signal.SIGKILL)])
        self.assertFalse((self.state / "broker.pid").exists())

    def test_no_kill_when_it_dies_on_term(self):
        self.assertEqual(self.kills([12345, None]), [(12345, signal.SIGTERM)])

    def test_a_broker_gone_before_the_kill_is_no_error(self):
        self.assertEqual(self.kills([12345], kill=ProcessLookupError(3, "No such process")),
                         [(12345, signal.SIGTERM), (12345, signal.SIGKILL)])

    def test_stop_kills_a_broker_that_ignores_sigterm(self):
        self.mode("stubborn")
        self.start()
        pid = self.pid()
        self.helper.STOP_WAIT_S = 0.3
        t0 = time.monotonic()
        self.assertEqual(self.call("stop", "s1"), (0, "", ""))
        self.assertGreaterEqual(time.monotonic() - t0, 0.3)
        self.assertTrue(until_dead(pid))
        self.assertFalse((self.state / "broker.pid").exists())
        self.assertTrue(self.sock.exists())  # SIGKILL: nothing cleaned up


class Remove(Base):
    def test_remove_stops_the_broker_forgets_and_deletes_its_state(self):
        self.start()
        pid = self.pid()
        (self.state / "jobs").mkdir()
        (self.state / "jobs" / "j0001.json").write_text("{}")
        self.assertEqual(self.call("remove", "s1"), (0, "", ""))
        self.assertTrue(until_dead(pid))
        self.assertFalse(self.state.exists())
        self.assertTrue(self.sessions.is_dir())
        self.assertEqual(self.extra, ["s1"])
        self.assertEqual(self.forgets.read_text(),
                         "--forget --session s1 --state-dir %s\n" % self.state)

    def test_what_is_left_is_named_and_the_state_goes_all_the_same(self):
        self.state.mkdir(parents=True)
        self.mode("forget-fails")
        rc, out, err = self.call("remove", "s1")
        self.assertEqual(rc, 0)
        self.assertIn("what the session keeps on X was not all removed (exit 1)", err)
        self.assertFalse(self.state.exists())

    def test_nothing_is_forgotten_without_state_or_configuration_or_forget(self):
        self.assertEqual(self.call("remove", "s1"), (0, "", ""))  # no state
        self.state.mkdir(parents=True)
        self.gate = ("not-configured", None)
        self.call("remove", "s1")
        self.state.mkdir(parents=True)
        self.gate, self.helper.forget = None, False
        self.call("remove", "s1")
        self.assertFalse(self.forgets.exists())

    def test_remove_deletes_mode_000_trees_a_job_left(self):
        for sub in ("cache", "scratch"):
            d = self.state / sub / "x" / "d"
            (d / "e").mkdir(parents=True)
            (d / "e" / "f").write_text("f")
            os.chmod(d / "e", 0)
            os.chmod(d, 0)
            self.addCleanup(lambda d=d: os.path.isdir(d.parent) and (
                os.chmod(d, 0o700), os.chmod(d / "e", 0o700)))
        self.assertEqual(self.call("remove", "s1"), (0, "", ""))
        self.assertFalse(self.state.exists())

    def test_remove_says_what_it_left_and_fails(self):
        self.state.mkdir(parents=True)
        with mock.patch.object(nsight_safefs, "remove_tree",
                               return_value=["cannot remove x: Permission denied"]):
            rc, out, err = self.call("remove", "s1")
        self.assertEqual(rc, 1)
        self.assertIn("could not remove all of %s (cannot remove x: Permission denied)"
                      % self.state, err)


class Gate(Base):
    def test_not_configured_starts_nothing(self):
        self.gate = ("not-configured", None)
        self.assertEqual(self.start(), (0, "", ""))
        self.assertEqual(self.status(), "not-configured\n")
        self.assertFalse(self.sessions.exists())
        self.gate = ("not-configured", "no key; run `nsight configure x`")
        self.assertEqual(self.start(), (0, "", "nsight-x-session: X jobs are unavailable for "
                                               "this session: no key; run `nsight configure x`\n"))
        self.assertEqual(self.launches(), [])

    def test_unavailable_starts_nothing_and_status_says_why(self):
        self.gate = ("unavailable", "no GPU")
        self.assertEqual(self.start(), (0, "", ""))
        self.assertEqual(self.call("status", "s1"), (0, "unavailable\n", "no GPU\n"))
        self.assertEqual(self.launches(), [])

    def test_start_of_a_running_broker_does_not_ask_whether_it_is_configured(self):
        """A reattach starts the helpers again: a running broker is not worth a configured()
        check, which can launch an interpreter and import the SDK."""
        def never():
            raise AssertionError("configured() ran for a running broker")
        self.helper.configured = never
        with mock.patch.object(SessionHelper, "broker_pid", return_value=4242):
            self.assertEqual(self.start()[0], 0)

    def test_stop_and_remove_still_stop_a_broker_once_unconfigured(self):
        for method in ("stop", "remove"):
            with self.subTest(method=method):
                self.gate = None
                self.start()
                pid = self.pid()
                self.gate = ("not-configured", None)
                self.assertEqual(self.status(), "not-configured\n")
                self.assertEqual(self.call(method, "s1"), (0, "", ""))
                self.assertTrue(until_dead(pid))
                self.assertFalse((self.state / "broker.pid").exists())
        self.assertFalse(self.state.exists())


class Names(Base):
    def test_bad_names_are_refused(self):
        for bad in ("../x", "a/b", "", ".x", "-x", "a b", "s1\n"):
            for args in (("start", bad, str(self.clone)), ("stop", bad), ("remove", bad),
                         ("status", bad)):
                with self.subTest(args=args), self.assertRaises(SystemExit) as cm:
                    self.call(*args)
                self.assertEqual(str(cm.exception), "nsight-x-session: bad session name: %r" % bad)
        self.assertEqual(self.launches(), [])

    def test_the_config_gate_comes_before_the_name_check(self):
        self.gate = ("not-configured", None)
        self.assertEqual(self.call("start", "../x", str(self.clone)), (0, "", ""))
        self.assertEqual(self.call("status", "../x"), (0, "not-configured\n", ""))


class Main(Base):
    def test_a_wrong_command_prints_the_usage(self):
        usage = USAGE_DOC.split("\n\n")[1] + "\n"
        for args in ((), ("bogus", "s1"), ("start", "s1"), ("stop",), ("stop", "s1", "x"),
                     ("status",), ("remove", "a", "b"), ("start", "s1", "c", "d")):
            with self.subTest(args=args):
                self.assertEqual(self.call("main", list(args), USAGE_DOC), (2, "", usage))

    def test_main_runs_the_command(self):
        self.assertEqual(self.call("main", ["start", "s1", str(self.clone)], USAGE_DOC),
                         (0, "", ""))
        self.assertEqual(self.call("main", ["status", "s1"], USAGE_DOC), (0, "running\n", ""))
        self.assertEqual(self.call("main", ["remove", "s1"], USAGE_DOC), (0, "", ""))
        self.assertFalse(self.state.exists())


class Accepting(unittest.TestCase):
    """lifecycle.accepting reaches the socket in the clone's .nsight by its bare name from inside
    the directory: whatever the clone's path length, on Linux and on macOS (which has no /proc)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Deeper than a unix socket path may be (104 bytes on macOS, 108 on Linux).
        self.nsight = Path(tmp.name).joinpath(*["deep" * 5] * 6, "clone", ".nsight")
        self.nsight.mkdir(parents=True)
        self.clone = self.nsight.parent
        self.assertGreater(len(str(self.nsight / "x.sock")), 110)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(wire.BIND_DIR_ENV, None)

    def bind(self, listen=True, where=None):
        """The socket as the brokers bind it: by name, from inside the directory."""
        here = os.open(".", os.O_RDONLY)
        s = socket.socket(socket.AF_UNIX)
        self.addCleanup(s.close)
        try:
            os.chdir(where or self.nsight)
            s.bind("x.sock")
        finally:
            os.fchdir(here)
            os.close(here)
        if listen:
            s.listen()
        return s

    def test_a_listening_socket_accepts(self):
        self.bind()
        self.assertTrue(lifecycle.accepting(str(self.clone), "x.sock"))

    def test_a_stale_socket_file_does_not_accept(self):
        self.bind(listen=False)
        self.assertFalse(lifecycle.accepting(str(self.clone), "x.sock"))

    def test_no_socket_does_not_accept_and_the_working_directory_stays(self):
        before = os.getcwd()
        self.assertFalse(lifecycle.accepting(str(self.clone), "x.sock"))
        self.bind()
        self.assertTrue(lifecycle.accepting(str(self.clone), "x.sock"))
        self.assertEqual(os.getcwd(), before)

    def test_a_symlinked_nsight_is_not_followed(self):
        """A live socket where the symlink points is not the session's."""
        elsewhere = self.clone / "elsewhere"
        elsewhere.mkdir()
        self.bind(where=elsewhere)
        self.nsight.rename(self.clone / "real")
        self.nsight.symlink_to(elsewhere)
        self.assertFalse(lifecycle.accepting(str(self.clone), "x.sock"))


if __name__ == "__main__":
    unittest.main()
