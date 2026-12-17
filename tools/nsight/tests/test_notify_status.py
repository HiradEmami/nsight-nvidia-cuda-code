#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operator email's row in `nsight configure`: nsight_notify.config.status and set_up.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

LIBEXEC = Path(__file__).resolve().parents[1] / "libexec"
sys.path.insert(0, str(LIBEXEC))
from nsight_notify import config  # noqa: E402

CFG = {"host": "smtp.example.com", "port": 587, "security": "starttls", "from": "nsight@example.com",
       "to": "me@example.com", "user": "me", "password": "hunter2-hunter2"}


class Status(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)

    def save(self):
        config.save(self.home, dict(CFG))

    def test_nothing_saved_is_unset(self):
        a = config.status(self.home)
        self.assertEqual((a["state"], a["next"]), ("unset", "nsight configure notify"))
        self.assertFalse(config.set_up(self.home))

    def test_saved_settings_are_ok_and_show_no_password(self):
        self.save()
        a = config.status(self.home)
        self.assertEqual(a["state"], "ok")
        self.assertIn("smtp.example.com", a["summary"])
        self.assertIn("me@example.com", a["summary"])
        self.assertNotIn("hunter2", json.dumps(a))
        self.assertTrue(config.set_up(self.home))

    def test_settings_others_can_read_are_broken(self):
        self.save()
        (self.home / "credentials" / "notify" / "notify.json").chmod(0o644)
        a = config.status(self.home)
        self.assertEqual((a["state"], a["next"]), ("broken", "nsight configure notify"))


if __name__ == "__main__":
    unittest.main()
