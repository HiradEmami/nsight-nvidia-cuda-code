#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Building and sending the operator's mail (nsight_notify/smtp.py): the message, the connection
(none, STARTTLS or TLS), the login, and what each failure says. The server is a stand-in for
smtplib's client; one test talks to a real socket server for the unencrypted path.
"""
import smtplib
import ssl
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
from nsight_notify import smtp  # noqa: E402
from tests.fake_smtp import FakeSmtp  # noqa: E402

CFG = {"host": "smtp.example.com", "port": 587, "security": "starttls",
       "from": "nsight@example.com", "to": "me@example.com",
       "user": "me@example.com", "password": "s3cret-app-pass", "max_messages": 100}
OPEN = {"host": "mail.example.com", "port": 25, "security": "none",
        "from": "nsight@example.com", "to": "me@example.com", "max_messages": 100}


class FakeClient:
    def __init__(self, fail=None, log=None):
        self.calls = log if log is not None else []
        self.fail = fail or {}

    def _do(self, name, *args):
        self.calls.append((name,) + args)
        if name in self.fail:
            raise self.fail[name]

    def ehlo(self):
        self._do("ehlo")
        return (250, b"smtp.example.com ready")

    def starttls(self, context=None):
        self._do("starttls", isinstance(context, ssl.SSLContext))

    def login(self, user, password):
        self._do("login", user, password)

    def send_message(self, message):
        self._do("send", message)

    def noop(self):
        self._do("noop")
        return (250, b"OK")

    def quit(self):
        self.calls.append(("quit",))

    def close(self):
        self.calls.append(("close",))


class Build(unittest.TestCase):
    def test_the_message_has_the_configured_addresses_and_both_parts(self):
        m = smtp.build(CFG, "nsight: demo [local:h100] -- done", html="<p>hi</p>", text="hi",
                       session="demo")
        self.assertEqual((m["From"], m["To"]), ("nsight@example.com", "me@example.com"))
        self.assertEqual(m["Subject"], "nsight: demo [local:h100] -- done")
        self.assertEqual(m["X-Nsight-Session"], "demo")
        self.assertTrue(m.is_multipart())
        self.assertEqual([p.get_content_type() for p in m.iter_parts()],
                         ["text/plain", "text/html"])

    def test_a_sender_name_is_shown_beside_the_sender_address(self):
        m = smtp.build(dict(CFG, from_name="Nsight AI Agent"), "nsight: demo", text="hi")
        self.assertEqual(m["From"], "Nsight AI Agent <nsight@example.com>")
        self.assertEqual(smtp.build(CFG, "nsight: demo", text="hi")["From"], "nsight@example.com")

    def test_html_alone_still_has_a_plain_part(self):
        m = smtp.build(CFG, "s", html="<p>hello <b>there</b></p>")
        parts = {p.get_content_type(): p.get_content() for p in m.iter_parts()}
        self.assertIn("hello", parts["text/plain"])
        self.assertIn("<b>there</b>", parts["text/html"])

    def test_text_alone_is_a_plain_message(self):
        m = smtp.build(CFG, "s", text="just text")
        self.assertEqual(m.get_content_type(), "text/plain")

    def test_a_subject_cannot_carry_another_header(self):
        for subject in ("a\nBcc: evil@example.com", "a\rb", "x" * (smtp.MAX_SUBJECT + 1), ""):
            with self.assertRaises(smtp.MailError):
                smtp.build(CFG, subject, text="t")

    def test_a_message_needs_a_body_and_not_too_big_a_one(self):
        with self.assertRaises(smtp.MailError):
            smtp.build(CFG, "s")
        with self.assertRaises(smtp.MailError):
            smtp.build(CFG, "s", html="x" * (smtp.MAX_BODY + 1))

    def test_non_ascii_text_is_carried(self):
        m = smtp.build(CFG, "s", text="x × y")
        self.assertIn("×", m.get_content())


class Send(unittest.TestCase):
    def run_send(self, cfg=CFG, **fail):
        client = FakeClient(fail)
        with mock.patch.object(smtp, "_connect", return_value=client):
            smtp.send(cfg, smtp.build(cfg, "s", text="t"))
        return client.calls

    def test_a_server_that_drops_the_connection_at_quit_still_sent_the_message(self):
        class DropsAtQuit(FakeClient):
            def quit(self):
                self.calls.append(("quit",))
                raise smtplib.SMTPServerDisconnected("closed")
        client = DropsAtQuit()
        with mock.patch.object(smtp, "_connect", return_value=client):
            smtp.send(CFG, smtp.build(CFG, "s", text="t"))  # no MailError
        self.assertIn("send", [c[0] for c in client.calls])
        self.assertIn(("close",), client.calls)

    def test_starttls_then_login_then_send(self):
        calls = self.run_send()
        self.assertEqual([c[0] for c in calls],
                         ["ehlo", "starttls", "ehlo", "login", "send", "quit"])
        self.assertEqual(calls[1], ("starttls", True))  # a verifying context
        self.assertEqual(calls[3], ("login", "me@example.com", "s3cret-app-pass"))

    def test_no_login_when_the_server_wants_none(self):
        calls = self.run_send(OPEN)
        self.assertEqual([c[0] for c in calls], ["ehlo", "send", "quit"])

    def test_ssl_skips_starttls(self):
        calls = self.run_send(dict(CFG, security="ssl", port=465))
        self.assertEqual([c[0] for c in calls], ["ehlo", "login", "send", "quit"])

    def test_each_failure_says_what_happened_and_never_the_password(self):
        cases = [
            ({"login": smtplib.SMTPAuthenticationError(535, b"5.7.8 bad credentials s3cret-app-pass")},
             "rejected the login"),
            ({"send": smtplib.SMTPRecipientsRefused({"me@example.com": (550, b"no such user")})},
             "refused the recipient"),
            ({"send": smtplib.SMTPSenderRefused(553, b"not allowed", "nsight@example.com")},
             "refused the sender"),
            ({"starttls": smtplib.SMTPNotSupportedError("no STARTTLS")}, "STARTTLS"),
            ({"send": smtplib.SMTPDataError(554, b"spam s3cret-app-pass")}, "554"),
            ({"starttls": ssl.SSLError("certificate verify failed")}, "TLS"),
        ]
        for fail, expected in cases:
            with self.subTest(fail=list(fail)):
                with self.assertRaises(smtp.MailError) as caught:
                    self.run_send(**fail)
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("s3cret-app-pass", str(caught.exception))

    def test_an_unreachable_server_is_reported_with_its_address(self):
        for error in (OSError("Connection refused"), TimeoutError("timed out"),
                      smtplib.SMTPConnectError(421, b"busy")):
            with mock.patch.object(smtp, "_connect", side_effect=error):
                with self.assertRaises(smtp.MailError) as caught:
                    smtp.send(CFG, smtp.build(CFG, "s", text="t"))
            self.assertIn("smtp.example.com:587", str(caught.exception))

    def test_the_connection_is_closed_when_a_step_fails(self):
        client = FakeClient({"send": smtplib.SMTPDataError(554, b"no")})
        with mock.patch.object(smtp, "_connect", return_value=client):
            with self.assertRaises(smtp.MailError):
                smtp.send(CFG, smtp.build(CFG, "s", text="t"))
        self.assertIn(("close",), client.calls)


class Check(unittest.TestCase):
    def test_a_check_connects_and_logs_in_but_sends_nothing(self):
        client = FakeClient()
        with mock.patch.object(smtp, "_connect", return_value=client):
            banner = smtp.check(CFG)
        self.assertEqual([c[0] for c in client.calls],
                         ["ehlo", "starttls", "ehlo", "login", "noop", "quit"])
        self.assertIn("smtp.example.com", banner)

    def test_a_check_reports_a_rejected_login(self):
        client = FakeClient({"login": smtplib.SMTPAuthenticationError(535, b"bad")})
        with mock.patch.object(smtp, "_connect", return_value=client):
            with self.assertRaises(smtp.MailError) as caught:
                smtp.check(CFG)
        self.assertIn("rejected the login", str(caught.exception))


class Wire(unittest.TestCase):
    """One real conversation with a socket server that speaks just enough SMTP."""

    def test_an_unencrypted_message_reaches_the_server_as_written(self):
        server = FakeSmtp()
        self.addCleanup(server.close)
        cfg = dict(OPEN, host="127.0.0.1", port=server.port)
        smtp.send(cfg, smtp.build(cfg, "nsight: wire", text="over the wire"), timeout=10)
        (got,) = server.messages
        self.assertIn("nsight@example.com", got["from"])
        self.assertIn("me@example.com", got["rcpt"])
        self.assertIn("Subject: nsight: wire", got["data"])
        self.assertIn("over the wire", got["data"])


if __name__ == "__main__":
    unittest.main()
