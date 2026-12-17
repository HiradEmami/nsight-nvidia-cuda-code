#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight configure notify`: choose a server (a preset or the pieces), check it, save the settings
privately, and say plainly what happened without ever printing the password.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.fake_smtp import FakeSmtp

REPO = Path(__file__).resolve().parents[1]

CONFIGURE = REPO / "libexec" / "nsight-notify-configure"  # the handler: `nsight configure` refuses root, which CI runs as
PASSWORD = "app-pass-0123456789"


class Configure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "nsight"
        self.file = self.home / "credentials" / "notify" / "notify.json"
        self.smtp = FakeSmtp()
        self.addCleanup(self.smtp.close)

    def run_notify(self, *args, stdin="", extra_roots=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NSIGHT_", "NOTIFY_"))}
        env["NSIGHT_HOME"] = str(self.home)
        if extra_roots:
            env["NSIGHT_INTEGRATIONS"] = str(extra_roots)
        return subprocess.run([sys.executable, str(CONFIGURE), *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=60)

    def local(self, *args):
        return ("--host", "127.0.0.1", "--port", str(self.smtp.port), "--security", "none",
                "--to", "me@example.com") + args

    def saved(self):
        return json.loads(self.file.read_text())

    def test_the_pieces_are_checked_saved_privately_and_a_from_defaults_to_the_recipient(self):
        r = self.run_notify(*self.local())
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = self.saved()
        self.assertEqual((cfg["host"], cfg["port"], cfg["security"], cfg["to"], cfg["from"]),
                         ("127.0.0.1", self.smtp.port, "none", "me@example.com", "me@example.com"))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        self.assertIn("saved", r.stdout)

    def test_a_preset_fills_in_the_server_and_flags_override_it(self):
        r = self.run_notify("--preset", "gmail", "--to", "me@gmail.com", "--user", "me@gmail.com",
                            "--secret-stdin", "--no-check", stdin=PASSWORD + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = self.saved()
        self.assertEqual((cfg["host"], cfg["port"], cfg["security"]), ("smtp.gmail.com", 587, "starttls"))
        self.assertEqual((cfg["user"], cfg["password"], cfg["from"]),
                         ("me@gmail.com", PASSWORD, "me@gmail.com"))
        r = self.run_notify("--preset", "gmail", "--port", "465", "--security", "ssl", "--to",
                            "me@gmail.com", "--user", "me@gmail.com", "--secret-stdin",
                            "--no-check", stdin=PASSWORD + "\n")
        self.assertEqual((self.saved()["port"], self.saved()["security"]), (465, "ssl"))

    def test_a_preset_from_another_integration_is_offered(self):
        roots = Path(self._tmp.name) / "roots"
        presets = roots / "corp" / "host" / "presets"
        presets.mkdir(parents=True)
        (presets / "corp-mail.toml").write_text(
            'description = "the corporate relay"\nhost = "relay.corp.example"\nport = 25\n'
            'security = "none"\n')
        (roots / "corp" / "integration.toml").write_text(
            'name = "corp"\ndescription = "x"\n[contributes]\n"notify.presets" = "host/presets"\n')
        r = self.run_notify("--preset", "corp-mail", "--to", "me@corp.example", "--no-check",
                            extra_roots=roots)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.saved()["host"], self.saved()["port"]), ("relay.corp.example", 25))

    def test_an_unknown_preset_names_the_ones_there_are(self):
        r = self.run_notify("--preset", "nowhere", "--to", "me@example.com", "--no-check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("gmail", r.stderr)
        self.assertFalse(self.file.exists())

    def test_the_password_is_never_printed(self):
        r = self.run_notify("--preset", "gmail", "--to", "me@gmail.com", "--user", "me@gmail.com",
                            "--secret-stdin", "--no-check", stdin=PASSWORD + "\n")
        self.assertNotIn(PASSWORD, r.stdout + r.stderr)
        shown = self.run_notify("--show")
        self.assertEqual(shown.returncode, 0)
        self.assertNotIn(PASSWORD, shown.stdout + shown.stderr)
        self.assertIn("(set)", shown.stdout)

    def test_a_sender_name_is_saved_and_a_later_run_keeps_it(self):
        r = self.run_notify(*self.local("--from-name", "Nsight AI Agent", "--no-check"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["from_name"], "Nsight AI Agent")
        r = self.run_notify(*self.local("--no-check"))
        self.assertEqual(self.saved()["from_name"], "Nsight AI Agent")
        shown = self.run_notify("--show")
        self.assertIn("Nsight AI Agent", shown.stdout)

    def test_a_bad_sender_name_is_refused(self):
        r = self.run_notify(*self.local("--from-name", "Evil <a@b.com>", "--no-check"))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.file.exists())

    def login(self):
        """Settings with a saved login, as a Gmail setup leaves them."""
        r = self.run_notify("--host", "127.0.0.1", "--port", "1", "--security", "starttls",
                            "--to", "me@example.com", "--user", "me@example.com", "--secret-stdin",
                            "--no-check", stdin=PASSWORD + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved()["user"], "me@example.com")

    def test_no_login_drops_the_saved_login_to_move_to_a_server_that_wants_none(self):
        self.login()
        r = self.run_notify(*self.local("--no-login", "--no-check"))
        self.assertEqual(r.returncode, 0, r.stderr)
        saved = self.saved()
        self.assertNotIn("user", saved)
        self.assertNotIn("password", saved)
        self.assertEqual((saved["host"], saved["security"]), ("127.0.0.1", "none"))

    def test_a_saved_login_on_a_server_with_no_encryption_says_how_to_drop_it(self):
        self.login()
        r = self.run_notify(*self.local("--no-check"))  # security none, the saved login kept
        self.assertEqual(r.returncode, 1)
        self.assertIn("--no-login", r.stderr)
        self.assertNotIn("Password", r.stderr)  # it does not ask for a password it will refuse
        self.assertEqual(self.saved()["security"], "starttls")  # nothing was changed

    def test_no_login_and_a_user_together_are_refused(self):
        r = self.run_notify(*self.local("--no-login", "--user", "me@example.com"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("--no-login", r.stderr)

    def test_it_says_when_a_session_uses_the_settings(self):
        r = self.run_notify(*self.local())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("A running session uses these settings for its next message", r.stdout)
        self.assertIn("resume", r.stdout)

    def test_a_login_needs_the_password_from_stdin_when_there_is_no_terminal(self):
        r = self.run_notify("--preset", "gmail", "--to", "me@gmail.com", "--user", "me@gmail.com",
                            "--no-check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--secret-stdin", r.stderr)
        self.assertFalse(self.file.exists())

    def test_a_port_typed_at_the_terminal_that_is_not_a_number_is_refused(self):
        main, term = os.openpty()
        self.addCleanup(os.close, main)
        self.addCleanup(os.close, term)
        os.write(main, b"\nsmtp.example.com\nabc\n")  # no preset, the server, the port
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NSIGHT_", "NOTIFY_"))}
        env["NSIGHT_HOME"] = str(self.home)
        r = subprocess.run([sys.executable, str(CONFIGURE), "--to", "me@example.com"], stdin=term,
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the port must be a number, got 'abc'", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse(self.file.exists())

    def test_without_a_terminal_a_recipient_is_required(self):
        r = self.run_notify("--host", "127.0.0.1", "--security", "none", "--no-check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--to", r.stderr)

    def test_a_server_that_cannot_be_reached_saves_with_a_warning(self):
        self.smtp.close()
        r = self.run_notify(*self.local())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("could not reach", r.stdout + r.stderr)
        self.assertTrue(self.file.exists())

    def test_bad_values_are_refused_before_the_server_is_asked(self):
        for args in (("--to", "nobody"), ("--port", "0"), ("--security", "tls")):
            r = self.run_notify(*self.local(*args))
            self.assertEqual(r.returncode, 1, args)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.smtp.messages, [])

    def test_a_test_message_is_sent_to_the_recipient(self):
        r = self.run_notify(*self.local("--test"))
        self.assertEqual(r.returncode, 0, r.stderr)
        [message] = self.smtp.messages
        self.assertIn("me@example.com", message["rcpt"])
        self.assertIn("nsight", message["data"])
        self.assertIn("test", r.stdout)

    def test_a_test_message_the_server_refuses_fails_and_keeps_the_settings(self):
        self.smtp.close()
        refusing = FakeSmtp(reject_rcpt=True)
        self.addCleanup(refusing.close)
        r = self.run_notify("--host", "127.0.0.1", "--port", str(refusing.port), "--security",
                            "none", "--to", "me@example.com", "--test")
        self.assertEqual(r.returncode, 1)
        self.assertIn("refused the recipient", r.stderr)
        self.assertTrue(self.file.exists())

    def test_show_without_a_configuration_says_so(self):
        r = self.run_notify("--show")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not configured", r.stdout)

    def test_a_later_run_keeps_what_it_is_not_told_to_change(self):
        self.run_notify(*self.local())
        r = self.run_notify("--to", "other@example.com", "--no-check")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = self.saved()
        self.assertEqual((cfg["to"], cfg["host"], cfg["port"]),
                         ("other@example.com", "127.0.0.1", self.smtp.port))

    def test_an_unknown_flag_prints_the_usage(self):
        r = self.run_notify("--nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: nsight configure notify", r.stderr)
        self.assertIn("'--nope'", r.stderr)

    def test_help_prints_the_usage_once_and_succeeds(self):
        r = self.run_notify("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("usage: nsight configure notify"), 1)
        self.assertEqual(r.stdout.count("[--show]"), 1)


if __name__ == "__main__":
    unittest.main()
