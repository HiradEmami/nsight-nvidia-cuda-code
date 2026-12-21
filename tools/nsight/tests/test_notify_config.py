#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The notify integration's configuration: the operator's SMTP server, credentials and address, in
~/.nsight/credentials/notify/notify.json (private), and the presets that fill in a known server.
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "libexec"))
from nsight_notify import config  # noqa: E402
from nsight_notify.config import NotifyConfigError  # noqa: E402

GOOD = {"host": "smtp.example.com", "port": 587, "security": "starttls",
        "from": "nsight@example.com", "to": "me@example.com",
        "user": "me@example.com", "password": "app-pass-word-123"}


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.file = self.home / "credentials" / "notify" / "notify.json"

    def write(self, text, mode=0o600):
        self.file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.file.write_text(text)
        os.chmod(self.file, mode)


class Credential(Tmp):
    def test_nothing_is_configured_by_default(self):
        self.assertIsNone(config.load(self.home))

    def test_a_saved_configuration_loads_and_is_private(self):
        config.save(self.home, GOOD)
        self.assertEqual(config.load(self.home), dict(GOOD, max_messages=config.DEFAULT_MAX_MESSAGES))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)

    def test_a_server_without_a_login_is_allowed_on_any_security(self):
        for security in ("none", "starttls", "ssl"):
            cfg = {"host": "mail.example.com", "port": 25, "security": security,
                   "from": "nsight@example.com", "to": "me@example.com"}
            config.save(self.home, cfg)
            self.assertNotIn("password", config.load(self.home))

    def test_a_sender_name_is_kept_and_only_a_plain_one_is_allowed(self):
        config.save(self.home, dict(GOOD, from_name="Nsight AI Agent"))
        self.assertEqual(config.load(self.home)["from_name"], "Nsight AI Agent")
        for bad in ("", " ", "A" * 65, "Evil <a@b.com>", 'Say "hi"', "line\nbreak", "tab\there", 5):
            with self.subTest(name=bad), self.assertRaises(NotifyConfigError):
                config.save(self.home, dict(GOOD, from_name=bad))

    def test_bad_values_are_refused_and_nothing_is_written(self):
        bad = [dict(GOOD, host="not a host"), dict(GOOD, host=""), dict(GOOD, port=0),
               dict(GOOD, port=70000), dict(GOOD, port="587"), dict(GOOD, security="tls"),
               dict(GOOD, to="nobody"), dict(GOOD, to="a@b@c.com"), dict(GOOD, to="a b@c.com"),
               dict(GOOD, to="x@example.com\nBcc: y@example.com"),
               dict(GOOD, **{"from": "<a@b.com>"}), dict(GOOD, max_messages=0),
               dict(GOOD, max_messages=100001), dict(GOOD, extra=1),
               {k: v for k, v in GOOD.items() if k != "to"}]
        for cfg in bad:
            with self.subTest(cfg=cfg):
                with self.assertRaises(NotifyConfigError):
                    config.save(self.home, cfg)
        self.assertFalse(self.file.exists())

    def test_a_login_needs_both_halves_and_never_goes_in_the_clear(self):
        for cfg in (dict(GOOD, password=None), dict(GOOD, user=None),
                    dict(GOOD, security="none")):
            cfg = {k: v for k, v in cfg.items() if v is not None}
            with self.subTest(cfg=cfg):
                with self.assertRaises(NotifyConfigError):
                    config.save(self.home, cfg)

    def test_a_file_readable_by_others_is_refused_naming_the_fix(self):
        self.write(json.dumps(GOOD), mode=0o644)
        with self.assertRaises(NotifyConfigError) as caught:
            config.load(self.home)
        self.assertIn("chmod 600", str(caught.exception))
        self.assertNotIn(GOOD["password"], str(caught.exception))

    def test_a_broken_file_says_to_run_the_command_and_never_shows_the_password(self):
        for text in ("not json", "[]", json.dumps(dict(GOOD, port="x"))):
            self.write(text)
            with self.assertRaises(NotifyConfigError) as caught:
                config.load(self.home)
            self.assertIn("nsight configure notify", str(caught.exception))
            self.assertNotIn(GOOD["password"], str(caught.exception))

    def test_a_symlink_in_place_of_the_directory_or_the_file_is_refused(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "notify.json").write_text(json.dumps(GOOD))
        os.chmod(elsewhere / "notify.json", 0o600)
        (self.home / "credentials").mkdir()
        os.symlink(elsewhere, self.home / "credentials" / "notify")
        with self.assertRaises(NotifyConfigError):
            config.load(self.home)

    def test_saving_again_replaces_the_file_whole(self):
        config.save(self.home, GOOD)
        config.save(self.home, {"host": "m.example.com", "port": 25, "security": "none",
                                "from": "a@example.com", "to": "b@example.com"})
        self.assertNotIn("password", config.load(self.home))
        self.assertEqual([p.name for p in self.file.parent.iterdir()], ["notify.json"])

    def test_the_masked_view_never_has_the_password(self):
        shown = config.masked(GOOD)
        self.assertNotIn(GOOD["password"], json.dumps(shown))
        self.assertEqual(shown["password"], "(set)")


class Presets(Tmp):
    def preset_dir(self, name, **fields):
        d = self.home / name
        d.mkdir(exist_ok=True)
        body = {"description": "x", "host": "smtp.example.com", "port": 587,
                "security": "starttls"}
        body.update(fields)
        lines = []
        for k, v in body.items():
            lines.append("%s = %s" % (k, json.dumps(v)))
        (d / ("%s.toml" % fields.pop("name_", "demo"))).write_text("\n".join(lines) + "\n")
        return d

    def test_the_shipped_presets_are_valid(self):
        presets = config.load_presets([REPO / "libexec" / "nsight_notify" / "presets"])
        self.assertIn("gmail", presets)
        self.assertEqual((presets["gmail"]["host"], presets["gmail"]["port"],
                          presets["gmail"]["security"]), ("smtp.gmail.com", 587, "starttls"))

    def test_presets_from_every_directory_are_merged_and_the_first_wins_a_name(self):
        first = self.preset_dir("a", host="first.example.com")
        second = self.preset_dir("b", host="second.example.com")
        extra = self.home / "c"
        extra.mkdir()
        (extra / "other.toml").write_text('description = "o"\nhost = "o.example.com"\n'
                                          'port = 25\nsecurity = "none"\n')
        presets = config.load_presets([first, second, extra])
        self.assertEqual(presets["demo"]["host"], "first.example.com")
        self.assertEqual(presets["other"]["port"], 25)

    def test_a_bad_preset_is_reported_and_skipped(self):
        d = self.home / "bad"
        d.mkdir()
        (d / "broken.toml").write_text("not = = toml")
        (d / "worse.toml").write_text('description = "x"\nhost = "h"\nport = "no"\nsecurity = "none"\n')
        (d / "unknown.toml").write_text('description = "x"\nhost = "h.example.com"\nport = 25\n'
                                        'security = "none"\nsurprise = 1\n')
        problems = []
        self.assertEqual(config.load_presets([d], problems), {})
        self.assertEqual(len(problems), 3)

    def test_a_preset_name_is_a_plain_word(self):
        d = self.home / "names"
        d.mkdir()
        (d / "Bad Name.toml").write_text('description = "x"\nhost = "h.example.com"\nport = 25\n'
                                         'security = "none"\n')
        problems = []
        self.assertEqual(config.load_presets([d], problems), {})
        self.assertTrue(problems)


if __name__ == "__main__":
    unittest.main()
