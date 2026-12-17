#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The notify broker (nsight_notify/broker.py): what the agent may ask (describe, send), where the mail
goes (the operator's configuration, never the request), how many a session may send, and what is
and is not recorded.
"""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
from nsightbrokers.wire import BadRequest  # noqa: E402
from nsight_notify import config, smtp  # noqa: E402
from nsight_notify.broker import NotifyBroker  # noqa: E402

CFG = {"host": "smtp.example.com", "port": 587, "security": "starttls",
       "from": "nsight@example.com", "to": "me@example.com",
       "user": "me@example.com", "password": "s3cret-app-pass", "max_messages": 3}


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "state"
        self.sent = []
        self.cfg = dict(CFG)
        self.fail = None

    def load(self):
        if isinstance(self.cfg, Exception):
            raise self.cfg
        return self.cfg

    def send(self, cfg, message):
        if self.fail:
            raise self.fail
        self.sent.append((cfg, message))

    def broker(self):
        return NotifyBroker("s1", self.state, self.load, self.send)

    def audit(self):
        path = self.state / "audit.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


class Ping(Case):
    def test_describe_says_what_a_session_may_send(self):
        r = self.broker().handle({"op": "describe"})
        self.assertEqual((r["ok"], r["kind"], r["configured"], r["sent"], r["max_messages"]),
                         (True, "notify", True, 0, 3))
        self.assertNotIn("password", json.dumps(r))
        self.assertNotIn("me@example.com", json.dumps(r))

    def test_describe_without_a_configuration_says_so(self):
        self.cfg = None
        self.assertFalse(self.broker().handle({"op": "describe"})["configured"])
        self.cfg = config.NotifyConfigError("x is not a usable mail configuration; run 'nsight configure notify'")
        self.assertFalse(self.broker().handle({"op": "describe"})["configured"])


class Send(Case):
    def test_a_message_goes_to_the_configured_recipient_through_the_configured_server(self):
        b = self.broker()
        r = b.handle({"op": "send", "subject": "nsight: demo -- done", "html": "<p>hi</p>"})
        self.assertEqual((r["ok"], r["sent"]), (True, 1))
        [(cfg, message)] = self.sent
        self.assertEqual(cfg["host"], "smtp.example.com")
        self.assertEqual((message["To"], message["From"]), ("me@example.com", "nsight@example.com"))
        self.assertEqual(message["X-Nsight-Session"], "s1")

    def test_the_request_cannot_name_a_recipient_a_server_or_anything_else(self):
        b = self.broker()
        for extra in ({"to": "evil@example.com"}, {"host": "evil.example.com"},
                      {"from": "ceo@example.com"}, {"cc": "x@example.com"},
                      {"headers": {"Bcc": "x@example.com"}}):
            with self.subTest(extra=extra):
                with self.assertRaises(BadRequest):
                    b.handle(dict({"op": "send", "subject": "s", "text": "t"}, **extra))
        self.assertEqual(self.sent, [])

    def test_a_bad_request_is_refused_before_anything_is_sent(self):
        b = self.broker()
        bad = [{"subject": ""}, {"subject": 5, "text": "t"}, {"subject": "s"},
               {"subject": "s", "text": 7}, {"subject": "a\nBcc: x@example.com", "text": "t"},
               {"subject": "s", "html": "x" * (smtp.MAX_BODY + 1)}]
        for request in bad:
            with self.subTest(request=request):
                with self.assertRaises(BadRequest):
                    b.handle(dict(request, op="send"))
        self.assertEqual(self.sent, [])

    def test_no_configuration_is_refused_naming_the_operators_command(self):
        for cfg in (None, config.NotifyConfigError("broken; run 'nsight configure notify'")):
            self.cfg = cfg
            with self.assertRaises(BadRequest) as caught:
                self.broker().handle({"op": "send", "subject": "s", "text": "t"})
            self.assertIn("nsight configure notify", str(caught.exception))
        self.assertEqual(self.sent, [])

    def test_the_configuration_is_read_at_each_send(self):
        b = self.broker()
        self.cfg = dict(CFG, to="first@example.com")
        b.handle({"op": "send", "subject": "s", "text": "t"})
        self.cfg = dict(CFG, to="second@example.com")
        b.handle({"op": "send", "subject": "s", "text": "t"})
        self.assertEqual([m["To"] for _, m in self.sent], ["first@example.com", "second@example.com"])

    def test_a_session_sends_at_most_its_limit_and_a_restart_does_not_reset_it(self):
        b = self.broker()
        for _ in range(3):
            b.handle({"op": "send", "subject": "s", "text": "t"})
        with self.assertRaises(BadRequest) as caught:
            b.handle({"op": "send", "subject": "s", "text": "t"})
        self.assertIn("3", str(caught.exception))
        again = self.broker()  # a restarted broker
        with self.assertRaises(BadRequest):
            again.handle({"op": "send", "subject": "s", "text": "t"})
        self.assertEqual(again.handle({"op": "describe"})["sent"], 3)
        self.assertEqual(len(self.sent), 3)

    def test_a_failed_send_is_reported_and_does_not_use_up_the_limit(self):
        b = self.broker()
        self.fail = smtp.MailError("the mail server smtp.example.com:587 rejected the login (535)")
        r = b.handle({"op": "send", "subject": "s", "text": "t"})
        self.assertEqual(r["ok"], False)
        self.assertIn("rejected the login", r["error"])
        self.assertEqual(b.handle({"op": "describe"})["sent"], 0)

    def test_an_unknown_op_is_refused(self):
        with self.assertRaises(BadRequest):
            self.broker().handle({"op": "pin"})

    def test_sends_at_once_are_counted_exactly(self):
        b = self.broker()
        self.cfg = dict(CFG, max_messages=5)
        results = []

        def go():
            try:
                results.append(b.handle({"op": "send", "subject": "s", "text": "t"})["ok"])
            except BadRequest:
                results.append("limit")
        threads = [threading.Thread(target=go) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((results.count(True), results.count("limit")), (5, 7))


class Record(Case):
    def test_the_audit_log_has_the_subject_and_size_and_never_the_body_or_the_password(self):
        b = self.broker()
        b.handle({"op": "send", "subject": "nsight: demo -- done", "html": "<p>secret body text</p>"})
        self.fail = smtp.MailError("could not reach smtp.example.com:587: refused")
        b.handle({"op": "send", "subject": "nsight: demo -- again", "text": "more"})
        entries = self.audit()
        self.assertEqual([(e["event"], e["ok"]) for e in entries], [("send", True), ("send", False)])
        self.assertEqual(entries[0]["subject"], "nsight: demo -- done")
        self.assertEqual(entries[0]["bytes"], len("<p>secret body text</p>"))
        self.assertIn("could not reach", entries[1]["error"])
        text = (self.state / "audit.jsonl").read_text()
        for secret in ("secret body text", "s3cret-app-pass", "me@example.com"):
            self.assertNotIn(secret, text)

    def test_nothing_on_disk_has_the_password(self):
        b = self.broker()
        b.handle({"op": "send", "subject": "s", "text": "t"})
        for p in self.state.rglob("*"):
            if p.is_file():
                self.assertNotIn("s3cret-app-pass", p.read_text())


if __name__ == "__main__":
    unittest.main()
