#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""libexec/nsight_substrate.py: the call to a session broker's socket, the one `BrokerClient` every
substrate uses, and `kinds`/`client_for`, which find the installed kinds and make a kind's client
from its integration's descriptor.

The end-to-end tests (test_nsight_run.py, an integration's broker tests) run nsight-run against
brokers; these pin what they cannot see from outside: the exact request the client sends, in
which key order (the client frames requests unsorted), with which socket timeout, and how it
reports a broker that cannot be reached. call() itself runs against a scripted socket server.
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import nsight_substrate as cs  # noqa: E402
import fake_substrate  # noqa: E402

HINT = ("the session's fake broker is not answering (it may have stopped); the operator "
        "can check the broker's log, $NSIGHT_HOME/fake/sessions/%s/broker.log.%s (%s)")
KEPT = (" A job's result is kept: once it runs again, `nsight-run wait %s` reports it (a restarted "
        "broker finishes an unfinished job as an infrastructure failure, it never leaves one "
        "hanging).")


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        (self.root / ".nsight").mkdir()


class Transport(unittest.TestCase):
    """nsight-run's call() over a socket: one request line out, one line back."""

    def serve(self, *replies):
        tmp = tempfile.mkdtemp(prefix="bc-")  # short: AF_UNIX paths are limited
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "b.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.addCleanup(srv.close)
        got = []

        def run():
            for reply in replies:
                conn, _ = srv.accept()
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                got.append(data)
                for part in reply:
                    conn.sendall(part)
                conn.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        return path, got

    def test_the_request_line_and_a_chunked_reply(self):
        path, got = self.serve([b'{"ok": true,', b' "id": "j0001"}\n'])
        self.assertEqual(cs.call(path, {"op": "submit", "argv": ["a"]}, 5),
                         {"ok": True, "id": "j0001"})
        self.assertEqual(got, [b'{"op": "submit", "argv": ["a"]}\n'])

    def test_replies_that_are_refusals_or_unreadable(self):
        path, _ = self.serve([b'{"ok": false, "error": "busy"}\n'], [b'{"ok": false}\n'],
                             [b"garbage\n"], [b""], [b'{"ok": tr'])
        with self.assertRaises(cs.Refused) as cm:
            cs.call(path, {"op": "describe"}, 5)
        self.assertEqual((type(cm.exception), str(cm.exception)), (cs.Refused, "busy"))
        with self.assertRaises(cs.Refused) as cm:
            cs.call(path, {"op": "describe"}, 5)
        self.assertEqual((type(cm.exception), str(cm.exception)),
                         (cs.Refused, "request refused"))
        for _ in range(3):
            with self.assertRaises(cs.Unreachable) as cm:
                cs.call(path, {"op": "describe"}, 5)
            self.assertEqual(str(cm.exception), "the broker sent an unreadable response")

    def test_no_listener(self):
        tmp = tempfile.TemporaryDirectory(prefix="bc-")
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "none.sock")
        with self.assertRaises(cs.Unreachable) as cm:
            cs.call(path, {"op": "describe"}, 5)
        self.assertTrue(str(cm.exception).startswith(
            "cannot reach the broker at %s: " % path), str(cm.exception))

    def test_unreachable_is_a_refusal_too(self):
        self.assertTrue(issubclass(cs.Unreachable, cs.Refused))


class Recorder:
    """Stands in for nsight_substrate.call(path, request, timeout): records each call, answers
    from a script (a dict is returned, an exception raised)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, path, request, timeout):
        self.calls.append((path, list(request.items()), timeout))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ClientCase(Tmp):
    def setUp(self):
        super().setUp()
        roots = fake_substrate.install(self.root)
        patcher = mock.patch.dict(os.environ, {"NSIGHT_INTEGRATIONS": str(roots)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def env(self, **fields):
        (self.root / ".nsight" / "environment.json").write_text(json.dumps(fields))

    def calls(self, *answers):
        rec = Recorder(*answers)
        patcher = mock.patch.object(cs, "call", rec)
        patcher.start()
        self.addCleanup(patcher.stop)
        return rec

    def client(self, name=None):
        (self.root / ".nsight" / "fake.sock").write_text("")  # the client checks it exists
        if name:
            (self.root / ".nsight" / "host.json").write_text(json.dumps({"name": name}))
        return cs.client_for(self.root, "fake")


class SubstrateClient(ClientCase):
    def test_the_socket_is_the_descriptors(self):
        client = cs.client_for(self.root, "fake")
        self.assertEqual(client.path, str(self.root / ".nsight" / "fake.sock"))
        self.assertEqual((client.kind, client.state), ("fake", "fake/sessions"))

    def test_describe_pin_submit_requests(self):
        self.env(tools="tools-1")  # never sent: the broker has the host's record
        rec = self.calls({"ok": True}, {"ok": True, "state": "pinned"}, {"ok": True},
                         {"ok": True, "id": "j0002"})
        client = self.client()
        self.assertEqual(client.describe(), {"ok": True})
        self.assertEqual(client.pin("gb10"), {"ok": True, "state": "pinned"})
        client.pin("gb10")
        self.assertEqual(client.submit({"argv": ["x"], "out": "o"}), "j0002")
        path = str(self.root / ".nsight" / "fake.sock")
        self.assertEqual(rec.calls, [
            (path, [("op", "describe")], 100),
            (path, [("op", "pin"), ("gpu", "gb10")], 100),
            (path, [("op", "pin"), ("gpu", "gb10")], 100),
            (path, [("argv", ["x"]), ("out", "o"), ("op", "submit")], 100)])

    def test_poll(self):
        rec = self.calls({"ok": True, "state": "submitted", "submitted": 3},
                         {"ok": True, "state": "finished", "summary": {"exit_code": 0},
                          "detail": "why"})
        client = self.client()
        self.assertEqual(client.poll("j0003", 60), ("submitted", None, 3, None))
        self.assertEqual(client.poll("j0003", 1), ("finished", {"exit_code": 0}, None, "why"))
        self.assertEqual([c[1:] for c in rec.calls], [
            ([("op", "wait"), ("id", "j0003"), ("timeout_s", 60)], 90),
            ([("op", "wait"), ("id", "j0003"), ("timeout_s", 1)], 31)])

    def test_no_socket_is_refused_before_any_call(self):
        rec = self.calls()
        (self.root / ".nsight" / "host.json").write_text(json.dumps({"name": "s9"}))
        with self.assertRaises(cs.Refused) as cm:
            cs.client_for(self.root, "fake").describe()
        self.assertNotIsInstance(cm.exception, cs.Unreachable)
        self.assertEqual(str(cm.exception), (
            "no fake broker for this session: fake is not available on this host, or the broker "
            "is not running; the operator can check the broker's log, "
            "$NSIGHT_HOME/fake/sessions/s9/broker.log"))
        self.assertEqual(rec.calls, [])

    def test_an_unreachable_broker_gets_the_operator_hint(self):
        self.calls(cs.Unreachable("u1"), cs.Unreachable("u2"), cs.Unreachable("u3"))
        client = self.client("s7")
        # Only a call about a job says the job's result is kept.
        for call, kept, err in ((lambda: client.poll("j0012", 5), KEPT % "j0012", "u1"),
                                (client.describe, "", "u2"),
                                (lambda: client.submit({"argv": ["x"]}), "", "u3")):
            with self.subTest(err=err), self.assertRaises(cs.Refused) as cm:
                call()
            self.assertNotIsInstance(cm.exception, cs.Unreachable)
            self.assertEqual(str(cm.exception), HINT % ("s7", kept, err))

    def test_the_hint_without_a_session_name(self):
        self.calls(cs.Unreachable("u"))
        with self.assertRaises(cs.Refused) as cm:
            self.client().describe()
        self.assertEqual(str(cm.exception), HINT % ("<name>", "", "u"))

    def test_a_refusal_is_not_rewrapped(self):
        self.calls(cs.Refused("no job 'j0001'"))
        with self.assertRaises(cs.Refused) as cm:
            self.client("s7").poll("j0001", 5)
        self.assertEqual(str(cm.exception), "no job 'j0001'")

    def test_a_clients_own_absent_reason_and_a_stopped_broker(self):
        client = cs.BrokerClient(self.root, "demo", ".nsight/demo.sock", "demo/sessions",
                                 absent="demo is not set up on this host (the operator runs "
                                        "`nsight configure demo`)")
        with self.assertRaises(cs.Refused) as cm:
            client.describe()
        self.assertIn("no demo broker for this session: demo is not set up on this host",
                      str(cm.exception))
        self.assertIn("$NSIGHT_HOME/demo/sessions/", str(cm.exception))
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.root / ".nsight" / "demo.sock"))
        stale.close()  # a socket file with nobody listening
        with self.assertRaises(cs.Refused) as cm:
            client.call({"op": "describe"}, job_id="j0009")
        self.assertIn("is not answering", str(cm.exception))
        self.assertIn("nsight-run wait j0009", str(cm.exception))


class SocketDir(Tmp):
    """Where podman runs in a VM the broker sockets are forwarded into a directory that is mounted
    into the agent's container (NSIGHT_BROKER_SOCKET_DIR); the client connects there."""

    def test_the_socket_is_in_the_clone_by_default(self):
        client = cs.BrokerClient(self.root, "demo", ".nsight/demo.sock", "demo/sessions")
        self.assertEqual(client.path, str(self.root / ".nsight" / "demo.sock"))

    def test_the_socket_is_in_the_forwarded_directory_when_there_is_one(self):
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_SOCKET_DIR": "/run/nsight-sockets"}):
            client = cs.BrokerClient(self.root, "demo", ".nsight/demo.sock", "demo/sessions")
        self.assertEqual(client.path, "/run/nsight-sockets/demo.sock")

    def test_an_empty_setting_is_not_a_directory(self):
        with mock.patch.dict(os.environ, {"NSIGHT_BROKER_SOCKET_DIR": ""}):
            client = cs.BrokerClient(self.root, "demo", ".nsight/demo.sock", "demo/sessions")
        self.assertEqual(client.path, str(self.root / ".nsight" / "demo.sock"))


class Kinds(Tmp):
    def plugin(self, name, toml=None):
        d = self.root / "integrations" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "integration.toml").write_text(toml or (
            'name = "%s"\ndescription = "x"\n[configure]\ncommand = "%s"\nhandler = "host/configure"\n'
            '[broker]\nstate = "%s/sessions"\n[substrate]\nkind = "%s"\n'
            % (name, name, name, name)))

    def roots(self):
        return [self.root / "integrations"]

    def test_the_kinds_are_the_installed_substrates(self):
        self.plugin("demo")
        d = self.root / "integrations" / "plain"
        d.mkdir(parents=True)
        (d / "integration.toml").write_text('name = "plain"\ndescription = "x"\n')
        self.assertEqual(cs.kinds(roots=self.roots()), ["demo"])

    def test_a_substrates_client_is_made_from_its_descriptor_alone(self):
        self.plugin("demo")
        client = cs.client_for(self.root, "demo", roots=self.roots())
        self.assertEqual((client.kind, client.path, client.state),
                         ("demo", str(self.root / ".nsight" / "demo.sock"), "demo/sessions"))
        with self.assertRaises(cs.Refused) as cm:
            client.describe()
        self.assertIn("`nsight configure demo`", str(cm.exception))  # its own setup command

    def test_a_kind_that_is_not_installed_is_refused_with_the_installed_ones(self):
        self.plugin("demo")
        with self.assertRaises(cs.Refused) as cm:
            cs.client_for(self.root, "other", roots=self.roots())
        self.assertIn("installed kinds are: demo", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
