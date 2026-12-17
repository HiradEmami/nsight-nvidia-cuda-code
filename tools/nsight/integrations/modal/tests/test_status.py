#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal integration's `host/status` and the check of its Python environment.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import load_script

REPO = Path(__file__).resolve().parents[3]
STATUS = REPO / "integrations" / "modal" / "host" / "status"
sys.path.insert(0, str(REPO / "integrations" / "modal" / "host"))
sys.path.insert(0, str(REPO / "libexec"))
from nsight_modal import HOSTENV  # noqa: E402

TOKEN_ID = "ak-0123456789abcdefghij"
TOKEN_SECRET = "as-0123456789abcdefghijklmnop"


class Status(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.status = load_script(STATUS, "modal_status")

    def answer(self, sdk=True):
        with mock.patch.object(self.status.HOSTENV, "venv_python",
                               return_value=Path("/venv/bin/python") if sdk else None):
            return self.status.answer(self.home)

    def test_no_credential_is_unset_and_names_the_command(self):
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("unset", "nsight configure modal"))

    def test_a_missing_host_venv_is_not_set_up_rather_than_broken(self):
        self.status.credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        a = self.answer(sdk=False)
        self.assertEqual((a["state"], a["next"]), ("unset", "nsight configure modal"))

    def test_a_credential_and_the_sdk_is_ok(self):
        self.status.credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        a = self.answer()
        self.assertEqual(a["state"], "ok")
        self.assertNotIn(TOKEN_SECRET, json.dumps(a))

    def test_it_never_asks_modal(self):
        self.status.credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        with mock.patch.object(self.status.credential, "check", side_effect=AssertionError("asked Modal")):
            self.assertEqual(self.answer()["state"], "ok")

    def test_a_broken_credential_file_is_reported(self):
        d = self.home / "credentials" / "modal"
        d.mkdir(parents=True, mode=0o700)
        (d / "modal.json").write_text("{not json")
        (d / "modal.json").chmod(0o600)
        self.assertEqual(self.answer()["state"], "broken")


class VenvPython(unittest.TestCase):
    """HOSTENV finds $NSIGHT_HOME/modal/venv's interpreter when `modal` imports there."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)

    def fake_venv(self, status):
        python = self.home / "modal" / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\nexit %d\n" % status)
        python.chmod(0o755)
        return python

    def test_no_venv_is_none(self):
        self.assertIsNone(HOSTENV.venv_python(self.home))

    def test_a_venv_where_modal_does_not_import_is_none(self):
        self.fake_venv(1)
        self.assertIsNone(HOSTENV.venv_python(self.home))

    def test_a_venv_where_modal_imports_is_its_interpreter(self):
        python = self.fake_venv(0)
        self.assertEqual(HOSTENV.venv_python(self.home), python)
        self.assertEqual(HOSTENV.module, "modal")

    def test_the_venv_is_the_integrations_own(self):
        self.assertEqual(HOSTENV.venv_path(self.home), self.home / "modal" / "venv")


if __name__ == "__main__":
    unittest.main()
