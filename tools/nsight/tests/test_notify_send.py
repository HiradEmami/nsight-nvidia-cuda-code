#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight-notify-send`, the agent's side of operator email: it reads a message (headers, a blank
line, an HTML body) on stdin, asks the session's notify broker to send it, and prints SENT or
NOT SENT with the reason. With the real broker and a stand-in SMTP server it is checked end to end.
"""
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
from nsight_notify import config  # noqa: E402
from nsight_notify.broker import NotifyBroker  # noqa: E402
from nsightbrokers import server  # noqa: E402
from tests.fake_smtp import FakeSmtp  # noqa: E402

SEND = REPO / "libexec" / "nsight-notify-send"
MESSAGE = ("MIME-Version: 1.0\nContent-Type: text/html; charset=utf-8\n"
           "Subject: nsight: demo [local:h100] -- all done\n\n"
           "<!DOCTYPE html><html><body><p>The goal is met.</p></body></html>\n")


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clone = self.root / "clone"
        (self.clone / ".nsight").mkdir(parents=True)
        (self.clone / "sub" / "dir").mkdir(parents=True)
        self.home = self.root / "nsight"
        self.smtp = FakeSmtp()
        self.addCleanup(self.smtp.close)
        config.save(self.home, {"host": "127.0.0.1", "port": self.smtp.port, "security": "none",
                                "from": "nsight@example.com", "to": "me@example.com",
                                "max_messages": 2})

    def serve(self):
        broker = NotifyBroker("s1", self.root / "state", lambda: config.load(self.home))
        srv = server.bind(self.clone / ".nsight" / "notify.sock", broker, "test")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return broker

    def send(self, stdin=MESSAGE, *args, cwd=None):
        return subprocess.run([sys.executable, str(SEND), *args], input=stdin, capture_output=True,
                              text=True, cwd=cwd or self.clone, timeout=60)


class EndToEnd(Case):
    def test_a_message_arrives_with_its_subject_and_body(self):
        self.serve()
        r = self.send()
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "SENT"), r.stderr)
        [message] = self.smtp.messages
        self.assertIn("me@example.com", message["rcpt"])
        self.assertIn("Subject: nsight: demo [local:h100] -- all done", message["data"])
        self.assertIn("The goal is met.", message["data"])

    def test_it_finds_the_socket_from_a_directory_below_the_clone(self):
        self.serve()
        r = self.send(cwd=self.clone / "sub" / "dir")
        self.assertEqual(r.stdout.strip(), "SENT")

    def test_it_uses_the_forwarded_socket_directory_when_there_is_one(self):
        """Where podman runs in a VM the broker's socket is forwarded into a mounted directory
        (NSIGHT_BROKER_SOCKET_DIR) and the clone's own socket is not reachable."""
        forwarded = self.root / "forwarded"
        forwarded.mkdir()
        broker = NotifyBroker("s1", self.root / "state", lambda: config.load(self.home))
        srv = server.bind(forwarded / "notify.sock", broker, "test")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        (self.clone / ".nsight" / "notify.sock").write_text("not a socket: the clone's is unreachable")
        r = subprocess.run([sys.executable, str(SEND)], input=MESSAGE, capture_output=True, text=True,
                           cwd=self.clone, timeout=60,
                           env=dict(os.environ, NSIGHT_BROKER_SOCKET_DIR=str(forwarded)))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "SENT"), r.stderr)

    def test_the_limit_is_reported_as_not_sent(self):
        self.serve()
        for _ in range(2):
            self.assertEqual(self.send().stdout.strip(), "SENT")
        r = self.send()
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("NOT SENT: "), r.stdout)
        self.assertIn("2 notifications", r.stdout)

    def test_a_server_that_refuses_is_reported_as_not_sent(self):
        self.smtp.close()
        self.smtp = FakeSmtp(reject_rcpt=True)
        self.addCleanup(self.smtp.close)
        config.save(self.home, dict(config.load(self.home), port=self.smtp.port))
        self.serve()
        r = self.send()
        self.assertEqual(r.returncode, 1)
        self.assertIn("NOT SENT: ", r.stdout)
        self.assertIn("refused the recipient", r.stdout)

    def test_a_first_paragraph_with_a_colon_is_the_body_not_headers(self):
        self.serve()
        r = self.send("<p>Cycle 3: speedup 1.8x</p>\n\n<p>details</p>\n", "--subject", "nsight: cycle")
        self.assertEqual(r.stdout.strip(), "SENT", r.stderr)
        data = self.smtp.messages[0]["data"]
        self.assertIn("Cycle 3: speedup 1.8x", data)
        self.assertIn("details", data)

    def test_a_subject_and_text_may_be_given_as_flags(self):
        self.serve()
        r = self.send("plain words\n", "--subject", "nsight: flagged", "--text")
        self.assertEqual(r.stdout.strip(), "SENT", r.stderr)
        self.assertIn("Subject: nsight: flagged", self.smtp.messages[0]["data"])
        self.assertIn("plain words", self.smtp.messages[0]["data"])


class Refusals(Case):
    def test_no_broker_says_email_is_not_set_up(self):
        r = self.send()
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("NOT SENT: "))
        self.assertIn("not set up", r.stdout)

    def test_a_message_without_a_subject_is_not_sent(self):
        self.serve()
        r = self.send("<html><body>no headers</body></html>\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Subject", r.stdout)
        self.assertEqual(self.smtp.messages, [])

    def test_a_message_over_the_wire_limit_is_not_sent_and_says_so(self):
        self.serve()
        r = self.send(MESSAGE.replace("The goal is met.", "x" * 70000))
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("NOT SENT: "))
        self.assertEqual(self.smtp.messages, [])

    def test_headers_in_the_message_other_than_the_subject_change_nothing(self):
        self.serve()
        r = self.send(MESSAGE.replace("MIME-Version: 1.0\n",
                                      "To: evil@example.com\nBcc: evil@example.com\n"))
        self.assertEqual(r.stdout.strip(), "SENT")
        data = self.smtp.messages[0]["data"]
        self.assertNotIn("evil@example.com", data)
        self.assertIn("me@example.com", self.smtp.messages[0]["rcpt"])


if __name__ == "__main__":
    unittest.main()
