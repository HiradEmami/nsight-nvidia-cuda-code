#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal credential: the host's side. Kept private, read only by the host's broker.
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "integrations" / "modal" / "host"))
sys.path.insert(0, str(REPO / "libexec"))
from nsight_modal import credential, sdk  # noqa: E402

TOKEN_ID = "ak-0123456789abcdefghij"
TOKEN_SECRET = "as-0123456789abcdefghijklmnop"


class Credential(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.file = self.home / "credentials" / "modal" / credential.FILE

    def test_a_missing_file_is_no_credential(self):
        self.assertIsNone(credential.load(self.home))

    def test_save_writes_the_pair_privately_and_load_returns_it(self):
        credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        self.assertEqual(json.loads(self.file.read_text()),
                         {"token_id": TOKEN_ID, "token_secret": TOKEN_SECRET})
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        self.assertEqual(credential.load(self.home),
                         {"token_id": TOKEN_ID, "token_secret": TOKEN_SECRET})

    def test_a_file_readable_by_group_or_others_is_refused_naming_the_fix(self):
        credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        os.chmod(self.file, 0o640)
        with self.assertRaises(credential.ModalConfigError) as e:
            credential.load(self.home)
        self.assertIn("chmod 600", str(e.exception))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))

    def test_a_symlinked_directory_is_refused(self):
        real = self.home / "elsewhere"
        real.mkdir()
        (self.home / "credentials").mkdir()
        (self.home / "credentials" / "modal").symlink_to(real)
        with self.assertRaises(credential.ModalConfigError):
            credential.load(self.home)

    def test_unknown_keys_and_unusable_values_are_refused_without_echoing_them(self):
        credential.save(self.home, TOKEN_ID, TOKEN_SECRET)
        for bad in ({"token_id": TOKEN_ID, "token_secret": TOKEN_SECRET, "extra": "x"},
                    {"token_id": TOKEN_ID},
                    {"token_id": "short", "token_secret": TOKEN_SECRET},
                    {"token_id": TOKEN_ID, "token_secret": "has a space in it!"}):
            self.file.write_text(json.dumps(bad))
            os.chmod(self.file, 0o600)
            with self.assertRaises(credential.ModalConfigError) as e:
                credential.load(self.home)
            self.assertNotIn(TOKEN_SECRET, str(e.exception))
            self.assertIn(credential.FIX, str(e.exception))

    def test_save_refuses_a_pair_that_is_not_usable_and_writes_nothing(self):
        for token_id, secret in (("short", TOKEN_SECRET), (TOKEN_ID, "x" * 300),
                                 (TOKEN_ID, "has space inside")):
            with self.assertRaises(credential.ModalConfigError):
                credential.save(self.home, token_id, secret)
        self.assertFalse(self.file.exists())


class Check(unittest.TestCase):
    """check() asks Modal in this process, which runs where `modal` imports (the integration's
    own venv: `nsight configure modal` and `status --check` continue under it)."""

    def verify(self, **kw):
        patch = mock.patch.object(sdk, "verify", **kw)
        self.addCleanup(patch.stop)
        return patch.start()

    def test_the_workspace_is_what_modal_answers(self):
        verify = self.verify(return_value="my-workspace")
        self.assertEqual(credential.check(TOKEN_ID, TOKEN_SECRET), "my-workspace")
        verify.assert_called_once_with(TOKEN_ID, TOKEN_SECRET)

    def test_modal_refusing_the_pair_is_a_config_error_without_the_secret(self):
        self.verify(side_effect=sdk.ModalError("AuthError: bad token %s" % TOKEN_SECRET, 401))
        with self.assertRaises(credential.ModalConfigError) as e:
            credential.check(TOKEN_ID, TOKEN_SECRET)
        self.assertNotIn(TOKEN_SECRET, str(e.exception))
        self.assertIn("refused", str(e.exception))
        self.assertIn(credential.FIX, str(e.exception))

    def test_modal_not_answering_is_unreachable(self):
        self.verify(side_effect=sdk.ModalError("Modal did not accept the token: ConnectionError"))
        with self.assertRaises(credential.ModalUnreachable) as e:
            credential.check(TOKEN_ID, TOKEN_SECRET)
        self.assertIn("ConnectionError", str(e.exception))

    def test_modal_not_answering_in_time_is_unreachable_not_a_hang(self):
        import time
        self.verify(side_effect=lambda *a: time.sleep(5))
        with self.assertRaises(credential.ModalUnreachable) as e:
            credential.check(TOKEN_ID, TOKEN_SECRET, wait_s=0.3)
        self.assertIn("no answer", str(e.exception))
        self.assertGreaterEqual(credential.CHECK_WAIT_S, 10)

    def test_modal_missing_from_this_interpreter_is_unreachable(self):
        self.verify(side_effect=sdk.ModalError("the `modal` package is not installed"))
        with self.assertRaises(credential.ModalUnreachable):
            credential.check(TOKEN_ID, TOKEN_SECRET)

    def test_no_modal_variable_of_the_callers_stands_in_for_the_pair(self):
        seen = {}

        def verify(token_id, token_secret):
            seen.update({k: v for k, v in os.environ.items() if k.startswith("MODAL_")})
            return ""

        self.verify(side_effect=verify)
        with mock.patch.dict(os.environ, {"MODAL_TOKEN_ID": "x", "MODAL_SERVER_URL": "y",
                                          "KEEP_ME": "z"}):
            credential.check(TOKEN_ID, TOKEN_SECRET)
            self.assertEqual(seen, {})
            self.assertEqual(os.environ["MODAL_TOKEN_ID"], "x")  # put back afterwards
            self.assertEqual(os.environ["KEEP_ME"], "z")


if __name__ == "__main__":
    unittest.main()
