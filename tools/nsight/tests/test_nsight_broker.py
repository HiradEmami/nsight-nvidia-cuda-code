#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the plumbing the brokers share: a request's check (libexec/nsightbrokers/request.py,
with check_out under it), the socket server (nsightbrokers/server.py) and
lifecycle.discard.
"""
import errno
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import git

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "libexec"))
import nsight_clonegit  # noqa: E402
import nsight_jobs  # noqa: E402
import nsightbrokers.server  # noqa: E402
from nsightbrokers import lifecycle, request  # noqa: E402
from nsightbrokers.request import check_request  # noqa: E402
from nsightbrokers.wire import BadRequest  # noqa: E402


class CheckRequest(unittest.TestCase):
    """A broker's check_request, with check_out under it, and check_out alone."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = cls.root = Path(cls._tmp.name).resolve() / "clone"
        root.mkdir()
        git(root, "init", "-q")
        (root / "many").mkdir()
        for i in range(6):
            (root / "many" / ("f%d" % i)).write_text("x\n")
        (root / "three").mkdir()
        for i in range(3):
            (root / "three" / ("t%d" % i)).write_text("x\n")
        (root / "src").mkdir()
        (root / "src" / "k.cu").write_text("k\n")
        (root / "ws").mkdir()
        (root / "ws" / "a").write_text("a\n")
        git(root, "add", ".")
        git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        cls.head = git(root, "rev-parse", "HEAD").strip()
        (root / "staged").mkdir()  # tracked once added, before any commit
        (root / "staged" / "s").write_text("s\n")
        git(root, "add", "staged")
        (root / "build").mkdir()
        (root / "notdir").write_text("f\n")
        os.symlink("ws", root / "wslink")
        os.symlink("build", root / "outlink")
        os.symlink("../build", root / "ws" / "lnk")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def broker(self, request):
        return check_request(dict({"trees": [{}], "run": {"argv": ["x"]}}, **request), self.root)

    def refused(self, request):
        with self.assertRaises(BadRequest) as cm:
            self.broker(request)
        return str(cm.exception)

    def check_out_refused(self, *args):
        with self.assertRaises(ValueError) as cm:
            request.check_out(self.root, *args)
        return str(cm.exception)

    OUT_MSG = ("--out must be a directory of the session, outside .git and outside .nsight but "
               "for an artifact directory (.nsight/artifacts/<dir>)")
    WS_MSG = ("a workspace is a directory of the session, outside .git and outside .nsight but "
              "for an artifact directory (.nsight/artifacts/<dir>): %s")

    def test_the_broker_defaults(self):
        self.assertEqual(check_request({"trees": [{}], "run": {"argv": ["x"]}}, self.root),
                         {"trees": [{}], "inputs": [], "build": None, "argv": ["x"],
                          "rounds": 1, "out": "out", "time_min": None})

    def test_run_argv_must_be_a_non_empty_list_of_strings(self):
        for argv in ([], "ls", None, ["ls", 1]):
            with self.subTest(argv=argv):
                self.assertIn("run.argv must be a non-empty list of strings",
                              self.refused({"run": {"argv": argv}}))

    def test_run_is_argv_or_shell(self):
        for run in ({}, "ls", ["ls"], {"argv": ["ls"], "shell": "ls"}, {"cmd": "ls"}):
            with self.subTest(run=run):
                self.assertIn('run is {"argv": [...]} or {"shell": TEXT}',
                              self.refused({"run": run}))

    def test_a_job_without_build_or_run_is_refused(self):
        self.assertIn("a job builds, runs or both", self.refused({"run": None}))
        with self.assertRaises(BadRequest):
            check_request({"trees": [{}]}, self.root)

    def test_both_refuse_git_nsight_dotdot_and_bad_names(self):
        for out in (".git", ".git/x", ".nsight", ".nsight/y", "a/../b", "..", "../x", "a b", "/abs",
                    ""):
            with self.subTest(out=out):
                self.assertEqual(self.refused({"out": out}), self.OUT_MSG)
                self.assertEqual(self.check_out_refused(out), self.OUT_MSG)

    def test_an_artifact_directory_is_an_out(self):
        self.assertEqual(self.broker({"out": ".nsight/artifacts/a"})["out"], ".nsight/artifacts/a")
        for out in (".nsight/artifacts", ".nsight/artifacts/"):
            with self.subTest(out=out):
                self.assertEqual(self.refused({"out": out}), self.OUT_MSG)

    def test_a_non_string_out_is_refused_by_the_broker(self):
        for out in (5, None, ["out"]):
            with self.subTest(out=out):
                self.assertEqual(self.refused({"out": out}), self.OUT_MSG)

    def test_tracked_files_under_out(self):
        self.assertEqual(self.refused({"out": "many"}), (
            "--out many holds files git tracks (many/f0, many/f1, many/f2, ...), and "
            "the output directory is never sent to the job; use a directory of its "
            "own, such as out/ or build/"))
        self.assertEqual(self.refused({"out": "three"}), (
            "--out three holds files git tracks (three/t0, three/t1, three/t2), and "
            "the output directory is never sent to the job; use a directory of its "
            "own, such as out/ or build/"))
        self.assertEqual(self.refused({"out": "src"}), (
            "--out src holds files git tracks (src/k.cu), and the output directory is "
            "never sent to the job; use a directory of its own, such as out/ or "
            "build/"))
        self.assertTrue(self.refused({"out": "staged"}).startswith(
            "--out staged holds files git tracks (staged/s)"))
        # whatever the tree: out is a directory of the session
        for tree in ({"workspace": "ws"}, {"commit": self.head}):
            with self.subTest(tree=tree):
                self.assertTrue(self.refused({"trees": [tree], "out": "src"}).startswith(
                    "--out src holds files git tracks"))
        self.assertTrue(self.check_out_refused("src").startswith(
            "--out src holds files git tracks"))

    def test_at_most_four_tracked_names_are_read(self):
        with mock.patch.object(nsight_clonegit, "git_names", return_value=[]) as names:
            self.broker({"out": "out"})
            self.assertEqual(names.call_args[0][2], 3)

    def test_inputs_are_a_list_of_paths(self):
        # a falsy non-list is refused too: only a missing "inputs" means none
        for inputs in (None, "", 0, {}, False, "a", [1]):
            with self.subTest(inputs=inputs):
                self.assertEqual(self.refused({"inputs": inputs}),
                                 "inputs must be a list of paths")
        self.assertEqual(self.broker({"inputs": []})["inputs"], [])
        self.assertEqual(self.broker({"out": "build/x", "inputs": ["src"]})["inputs"], ["src"])

    def test_the_order_of_the_checks(self):
        # the inputs' type, then the trees, then out
        self.assertEqual(self.refused({"out": "outlink/x", "inputs": "a"}),
                         "inputs must be a list of paths")
        self.assertEqual(self.refused({"inputs": "a", "trees": [{"workspace": "nope"}]}),
                         "inputs must be a list of paths")
        self.assertEqual(self.refused({"inputs": ["src"], "trees": [{"workspace": "nope"}]}),
                         self.WS_MSG % "nope")
        self.assertEqual(self.refused({"out": ".git", "trees": [{"workspace": "nope"}]}),
                         self.WS_MSG % "nope")
        self.assertEqual(self.refused({"inputs": ["src"], "trees": [{"workspace": "ws"}]}),
                         "inputs go with the working tree only")
        self.assertEqual(self.refused({"out": "outlink/x"}),
                         "path goes through a symlinked directory: outlink/x/x")
        self.assertEqual(self.check_out_refused("outlink/x"),
                         "path goes through a symlinked directory: outlink/x/x")

    def test_the_workspace(self):
        self.assertEqual(self.broker({"trees": [{"workspace": "./ws/"}]})["trees"],
                         [{"workspace": "ws"}])
        self.assertEqual(self.broker({})["trees"], [{}])
        for ws in ("nope", "notdir", ".git", ".nsight/x"):
            with self.subTest(workspace=ws):
                self.assertEqual(self.refused({"trees": [{"workspace": ws}]}),
                                 self.WS_MSG % ws)
        self.assertEqual(self.refused({"trees": [{"workspace": "wslink"}]}),
                         "workspace: path goes through a symlinked directory: wslink/x")
        self.assertEqual(self.refused({"trees": [{"workspace": "../x"}]}),
                         "workspace: not a relative path inside the workspace: '../x'")
        # out is a directory of the session, not of the workspace
        self.assertEqual(self.refused({"out": "ws/lnk/y", "trees": [{"workspace": "ws"}]}),
                         "path goes through a symlinked directory: ws/lnk/y/x")

    def test_a_falsy_workspace_is_refused(self):
        # the working tree ({}) is the tree without a workspace
        for ws in (False, 0, None):
            with self.subTest(workspace=ws):
                self.assertEqual(self.refused({"trees": [{"workspace": ws}]}), (
                    "workspace: argument should be a str or an os.PathLike object where "
                    "__fspath__ returns a str, not %r" % type(ws).__name__))
        self.assertEqual(self.refused({"trees": [{"workspace": ""}]}),
                         "workspace: not a relative path inside the workspace: ''")


class DiscardIgnoresAnyOSError(unittest.TestCase):
    """lifecycle.discard, which both session helpers use for broker.pid, ignores any OSError,
    not only a missing file, so `stop` stays quiet with exit 0."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_a_directory(self):
        pid = self.base / "broker.pid"
        pid.mkdir()
        lifecycle.discard(pid)
        self.assertTrue(pid.is_dir())

    @unittest.skipIf(os.geteuid() == 0, "root may unlink in a read-only directory")
    def test_a_file_it_may_not_remove(self):
        locked = self.base / "locked"
        locked.mkdir()
        pid = locked / "broker.pid"
        pid.write_text("1\n")
        locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(locked.chmod, 0o700)
        lifecycle.discard(pid)
        self.assertTrue(pid.exists())

    def test_a_missing_file(self):
        lifecycle.discard(self.base / "nope")


class Stub:
    def handle(self, request):
        return {"ok": True, "echo": request}


class Bind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # short path: unix socket paths are limited to ~104 bytes
        self.dir = Path(tempfile.mkdtemp(prefix="cb"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.path = self.dir / "s.sock"

    def test_bind_refuses_a_non_socket_path(self):
        self.path.write_text("x")
        with self.assertRaises(SystemExit) as ctx:
            nsightbrokers.server.bind(self.path, Stub(), "nsight-x-broker")
        self.assertEqual(str(ctx.exception), "nsight-x-broker: %s exists and is not a socket"
                         % self.path)
        self.path.unlink()
        os.symlink(self.dir, self.path)
        with self.assertRaises(SystemExit):
            nsightbrokers.server.bind(self.path, Stub(), "nsight-x-broker")

    def test_bind_refuses_a_symlinked_parent(self):
        # The socket lives in the agent's .nsight/: a symlinked .nsight would put it, and the
        # unlink of a stale one, in a directory the agent names.
        victim = self.dir / "victim"
        victim.mkdir()
        nsight = self.dir / "nsight"
        nsight.symlink_to(victim)
        with self.assertRaises(SystemExit):
            nsightbrokers.server.bind(nsight / "s.sock", Stub(), "nsight-x-broker")
        self.assertEqual(list(victim.iterdir()), [])

    def test_shutdown_removes_the_socket_it_bound_not_one_a_link_names(self):
        nsight = self.dir / "nsight"
        nsight.mkdir()
        server = nsightbrokers.server.bind(nsight / "s.sock", Stub(), "p")
        server.server_close()
        nsight.rename(self.dir / "nsight.moved")  # the agent swaps .nsight for a link meanwhile
        victim = self.dir / "victim"
        victim.mkdir()
        (victim / "s.sock").write_text("operator file")
        nsight.symlink_to(victim)
        nsightbrokers.server.remove_socket(server)
        self.assertEqual((victim / "s.sock").read_text(), "operator file")
        self.assertFalse((self.dir / "nsight.moved" / "s.sock").exists())

    def test_bind_replaces_a_stale_socket(self):
        first = nsightbrokers.server.bind(self.path, Stub(), "p")
        first.server_close()  # the file stays, as after a crash
        self.assertTrue(self.path.exists())
        second = nsightbrokers.server.bind(self.path, Stub(), "p")
        self.addCleanup(second.server_close)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def exchange(self, payload):
        server = nsightbrokers.server.bind(self.path, Stub(), "p")
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(server.shutdown)
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            s.connect(str(self.path))
            s.sendall(payload)
            return json.loads(s.makefile("rb").readline())

    def serve(self):
        server = nsightbrokers.server.bind(self.path, Stub(), "p")
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(server.shutdown)
        return server

    def idle(self, n):
        """n connections that send nothing; closed at cleanup."""
        socks = []
        for _ in range(n):
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(10)
            s.connect(str(self.path))
            socks.append(s)
            self.addCleanup(s.close)
        return socks

    def request(self, payload=b'{"op": "x"}\n'):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(10)
            s.connect(str(self.path))
            try:
                s.sendall(payload)
            except OSError:  # EPIPE, or ENOTCONN on macOS
                pass  # refused before it was read; the answer is still there to read
            return json.loads(s.makefile("rb").readline())

    def test_a_connection_has_a_timeout(self):
        self.assertEqual(nsightbrokers.server.Handler.timeout, 30)

    def test_the_backlog_holds_as_many_connections_as_are_served(self):
        # a full unix-socket backlog fails a client's connect at once (EAGAIN) on Linux
        self.assertEqual(nsightbrokers.server.Server.request_queue_size,
                         nsightbrokers.server.MAX_HANDLERS)

    def test_idle_connections_do_not_block_a_request_and_are_reaped(self):
        with mock.patch.object(nsightbrokers.server.Handler, "timeout", 0.5), \
                mock.patch.object(nsightbrokers.server, "MAX_HANDLERS", 200), \
                mock.patch.object(nsightbrokers.server.Server, "request_queue_size", 200), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.serve()
            socks = self.idle(100)
            self.assertEqual(self.request(), {"ok": True, "echo": {"op": "x"}})
            for s in socks:  # each gets an error line, then the end of the connection
                answer = json.loads(s.makefile("rb").readline())
                self.assertFalse(answer["ok"])
                self.assertIn("no request", answer["error"])
                self.assertEqual(s.recv(10), b"")
        self.assertNotIn("Traceback", err.getvalue())

    def test_connections_past_the_cap_are_refused_at_once(self):
        with mock.patch.object(nsightbrokers.server, "MAX_HANDLERS", 4), \
                mock.patch.object(nsightbrokers.server.Handler, "timeout", 1):
            self.serve()
            self.idle(4)
            answer = self.request()
            self.assertFalse(answer["ok"])
            self.assertIn("busy", answer["error"])
            deadline = time.monotonic() + 20  # the idle ones time out and free their slots
            while not self.request().get("ok"):
                self.assertLess(time.monotonic(), deadline, "the slots were never freed")
                time.sleep(0.05)

    def test_an_accept_failure_does_not_spin(self):
        server = self.serve()
        calls = []

        class Exhausted:  # accept() fails as when the broker is out of file descriptors
            def __init__(self, real):
                self.real = real

            def fileno(self):
                return self.real.fileno()

            def accept(self):
                calls.append(time.monotonic())
                raise OSError(errno.EMFILE, "Too many open files")

            def __getattr__(self, name):
                return getattr(self.real, name)
        real = server.socket
        server.socket = Exhausted(real)
        self.addCleanup(setattr, server, "socket", real)
        pending = socket.socket(socket.AF_UNIX)  # keeps the listening socket readable
        self.addCleanup(pending.close)
        pending.connect(str(self.path))
        deadline = time.monotonic() + 20
        while len(calls) < 5:
            self.assertLess(time.monotonic(), deadline, "accept was never retried")
            time.sleep(0.05)
        server.socket = real
        # A lower bound on the time between retries: a loaded host only lengthens it.
        backoff = nsightbrokers.server.ACCEPT_BACKOFF_S
        self.assertGreaterEqual(calls[4] - calls[0], 4 * backoff * 0.9,
                                "accept was retried 5 times in %.3f s" % (calls[4] - calls[0]))

    def test_a_request_is_answered(self):
        self.assertEqual(self.exchange(b'{"op": "x"}\n'), {"ok": True, "echo": {"op": "x"}})

    def test_a_request_over_the_size_limit_is_answered_with_an_error(self):
        big = b'{"op": "' + b"a" * nsightbrokers.server.MAX_REQUEST_BYTES + b'"}\n'
        response = self.exchange(big)
        self.assertFalse(response["ok"])
        self.assertIn("under %d bytes" % nsightbrokers.server.MAX_REQUEST_BYTES, response["error"])


if __name__ == "__main__":
    unittest.main()
