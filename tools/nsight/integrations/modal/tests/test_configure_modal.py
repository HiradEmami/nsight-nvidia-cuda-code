#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""`nsight configure modal`: make the integration's Python environment, store the Modal token pair
for the host's Modal broker, and check the token against Modal.

The environment is a fake: a `bin/python` that answers the import probe and otherwise runs the
real interpreter, with a stub `modal` on its path that answers as STUB_ANSWER says. Where the
environment has to be made, a fake `uv` makes it.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
CONFIGURE = REPO / "integrations" / "modal" / "host" / "configure"  # the handler: `nsight configure` refuses root, which CI runs as
LIBEXEC = REPO / "libexec"
REQUIREMENTS = REPO / "integrations" / "modal" / "host" / "requirements.txt"
TOKEN_ID = "ak-0123456789abcdefghij"
TOKEN_SECRET = "as-0123456789abcdefghijklmnop"

FAKE_PYTHON = """#!/bin/sh
if [ "$1" = "-c" ]; then exit 0; fi
exec %s "$@"
""" % sys.executable
FAKE_UV = """#!/bin/sh
echo "$@" >> "$FAKE_UV_LOG"
if [ -n "$FAKE_UV_FAIL" ]; then echo "ERROR: no route to the package index" >&2; exit 1; fi
if [ "$1" = "venv" ]; then
    for last; do :; done
    mkdir -p "$last/bin" && cp "$FAKE_PYTHON_FILE" "$last/bin/python" && chmod +x "$last/bin/python"
fi
exit 0
"""
STUB_MODAL = """import os


class AuthError(Exception):
    pass


class _Client:
    def hello(self):
        answer = os.environ.get("STUB_ANSWER", "ok")
        if answer == "refuse":
            raise AuthError("Token missing or invalid")
        if answer == "down":
            raise ConnectionError("no route to Modal")


class Client:
    @staticmethod
    def from_credentials(token_id, token_secret):
        return _Client()
"""


class ConfigureModal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "nsight"
        self.file = self.home / "credentials" / "modal" / "modal.json"
        self.venv = self.home / "modal" / "venv"
        self.fake_python = self.root / "fake-python"
        self.fake_python.write_text(FAKE_PYTHON)
        self.uv_log = self.root / "uv.log"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "stub" / "modal").mkdir(parents=True)
        (self.root / "stub" / "modal" / "__init__.py").write_text(STUB_MODAL)

    def make_venv(self):
        python = self.venv / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text(FAKE_PYTHON)
        python.chmod(0o755)

    def fake_uv(self):
        uv = self.bin / "uv"
        uv.write_text(FAKE_UV)
        uv.chmod(0o755)

    def run_modal(self, *args, stdin="", venv=True, answer="ok", uv_fails=False):
        if venv:
            self.make_venv()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NSIGHT_", "MODAL_"))}
        env.update(NSIGHT_HOME=str(self.home),
                   PYTHONPATH=os.pathsep.join((str(LIBEXEC), str(self.root / "stub"))),
                   STUB_ANSWER=answer, FAKE_UV_LOG=str(self.uv_log),
                   FAKE_PYTHON_FILE=str(self.fake_python),
                   PATH=str(self.bin) + os.pathsep + env.get("PATH", ""))
        if uv_fails:
            env["FAKE_UV_FAIL"] = "1"
        return subprocess.run([sys.executable, str(CONFIGURE), *args], input=stdin,
                              capture_output=True, text=True, env=env, timeout=120)

    def pair(self):
        return "%s\n%s\n" % (TOKEN_ID, TOKEN_SECRET)

    def test_the_pair_is_stored_privately_and_never_echoed(self):
        r = self.run_modal("--secret-stdin", "--no-check", stdin=self.pair())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text()),
                         {"token_id": TOKEN_ID, "token_secret": TOKEN_SECRET})
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)
        self.assertNotIn(TOKEN_SECRET, r.stdout + r.stderr)

    def test_success_recommends_a_workspace_spend_limit(self):
        r = self.run_modal("--secret-stdin", "--no-check", stdin=self.pair())
        self.assertIn("spend limit", r.stdout)

    def test_the_token_is_checked_against_modal_in_the_integrations_environment(self):
        r = self.run_modal("--secret-stdin", stdin=self.pair())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Modal accepts the token", r.stdout)
        self.assertEqual(json.loads(self.file.read_text())["token_id"], TOKEN_ID)

    def test_a_token_modal_refuses_is_not_saved(self):
        r = self.run_modal("--secret-stdin", stdin=self.pair(), answer="refuse")
        self.assertEqual(r.returncode, 1)
        self.assertIn("refused", r.stderr)
        self.assertNotIn(TOKEN_SECRET, r.stdout + r.stderr)
        self.assertFalse(self.file.exists())

    def test_modal_not_answering_saves_the_token_with_a_warning(self):
        r = self.run_modal("--secret-stdin", stdin=self.pair(), answer="down")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Saving the token anyway", r.stdout)
        self.assertEqual(json.loads(self.file.read_text())["token_id"], TOKEN_ID)

    def test_no_check_asks_modal_nothing(self):
        r = self.run_modal("--secret-stdin", "--no-check", stdin=self.pair(), answer="refuse")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.file.exists())

    def test_without_the_environment_it_is_made_from_the_requirements_first(self):
        self.fake_uv()
        r = self.run_modal("--secret-stdin", stdin=self.pair(), venv=False)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("Python environment", r.stdout)
        self.assertIn(str(self.venv), r.stdout)
        log = self.uv_log.read_text()
        self.assertIn(str(self.venv), log)
        self.assertIn(str(REQUIREMENTS), log)
        self.assertTrue((self.venv / "bin" / "python").is_file())
        self.assertIn("Modal accepts the token", r.stdout)  # checked after it, in it
        self.assertTrue(self.file.exists())

    def test_an_environment_already_there_is_not_made_again(self):
        self.fake_uv()
        r = self.run_modal("--secret-stdin", "--no-check", stdin=self.pair())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.uv_log.exists())
        self.assertNotIn("Python environment", r.stdout)

    def test_an_environment_that_cannot_be_made_says_why_and_saves_nothing(self):
        self.fake_uv()
        r = self.run_modal("--secret-stdin", stdin=self.pair(), venv=False, uv_fails=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no route to the package index", r.stderr)
        self.assertNotIn(TOKEN_SECRET, r.stdout + r.stderr)
        self.assertFalse(self.file.exists())

    def test_an_unusable_secret_is_refused_naming_the_fix_and_nothing_is_written(self):
        bad = "has a space"
        r = self.run_modal("--secret-stdin", "--no-check", stdin="%s\n%s\n" % (TOKEN_ID, bad))
        self.assertEqual(r.returncode, 1)
        self.assertIn("nsight configure modal", r.stderr)
        self.assertNotIn(bad, r.stdout + r.stderr)
        self.assertFalse(self.file.exists())

    def test_a_missing_second_line_is_refused(self):
        r = self.run_modal("--secret-stdin", "--no-check", stdin=TOKEN_ID + "\n")
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.file.exists())

    def test_an_unknown_flag_is_refused_before_anything_is_made(self):
        self.fake_uv()
        r = self.run_modal("--host", "https://example.com", venv=False)
        self.assertEqual(r.returncode, 2)  # a usage error, as every configure handler answers it
        self.assertFalse(self.file.exists())
        self.assertFalse(self.uv_log.exists())

    def test_help_makes_nothing(self):
        self.fake_uv()
        r = self.run_modal("--help", venv=False)
        self.assertEqual(r.returncode, 0)
        self.assertIn("usage: nsight configure modal", r.stdout)
        self.assertFalse(self.uv_log.exists())


if __name__ == "__main__":
    unittest.main()
