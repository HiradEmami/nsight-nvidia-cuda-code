#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal broker's launch glue (integrations/modal/host/broker, nsight_modal/broker.py): where
it reads the token, how it builds the broker, and the socket it serves, with the stub `modal`
(modal_fakes.py).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import load_script

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(HERE.parent / "host"), str(REPO / "libexec")]
import modal_fakes  # noqa: E402
from modal_fakes import TOKEN_ID, TOKEN_SECRET  # noqa: E402

REFERENCE = "nvidia/cuda:12.8.1-devel-ubuntu24.04"


class Base(unittest.TestCase):
    credential = (TOKEN_ID, TOKEN_SECRET)

    def setUp(self):
        self.modal = modal_fakes.install_fake_modal(self)
        from nsight_modal import broker, credential
        self.broker_module, self.cred = broker, credential
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home, self.clone, self.state = root / "home", root / "clone", root / "state"
        for d in (self.home / "sessions" / "s1", self.clone, self.state):
            d.mkdir(parents=True)
        (self.home / "sessions" / "s1" / "environment.json").write_text(
            json.dumps({"reference": REFERENCE}))
        if self.credential is not None:
            credential.save(self.home, *self.credential)
        # The caller's own Modal variables, which the broker must not consult.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MODAL_", "NSIGHT_"))}
        env.update(NSIGHT_HOME=str(self.home), MODAL_TOKEN_ID="ak-from-the-environment",
                   MODAL_TOKEN_SECRET="as-from-the-environment")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connect(self):
        transport = self.broker_module.connect(self.home)
        self.addCleanup(transport.close)
        return transport


class Launcher(Base):
    def test_the_launcher_runs_the_modules_main(self):
        launcher = load_script(REPO / "integrations" / "modal" / "host" / "broker",
                               "nsight_modal_launcher")
        self.assertIs(launcher.main, self.broker_module.main)


class Token(Base):
    def test_the_pair_is_read_from_the_credential_file(self):
        self.connect()._connection()
        (call,) = self.modal.names("Client.from_credentials")
        self.assertEqual((call["token_id"], call["token_secret"]), (TOKEN_ID, TOKEN_SECRET))

    def test_the_process_environment_is_never_consulted(self):
        self.connect()._connection()
        for _, kwargs in self.modal.calls:
            self.assertNotIn("from-the-environment", json.dumps(kwargs, default=str))

    def test_the_broker_serves_describe_over_the_fake_with_the_host_records_of_nsight_home(self):
        broker = self.broker_module.modal_broker("s1", self.clone, self.connect(), self.state,
                                                 nsight_home=self.home)
        r = broker.handle({"op": "describe"})
        self.assertEqual((r["ok"], r["kind"], r["environment"]), (True, "modal", REFERENCE))
        self.assertEqual(broker.substrate.tools_root, self.home / "tools")
        self.assertEqual(broker.substrate.host_json, self.home / "sessions" / "s1" / "host.json")

    def test_connecting_asks_nothing_of_modal(self):
        self.connect()
        self.assertEqual(self.modal.names("Client.from_credentials"), [])


class NoToken(Base):
    credential = None

    def test_without_a_credential_the_launcher_says_how_to_make_one(self):
        with self.assertRaises(SystemExit) as e:
            self.broker_module.connect(self.home)
        self.assertIn("nsight configure modal", str(e.exception))
        self.assertEqual(self.modal.names("Client.from_credentials"), [])

    def test_a_broken_credential_file_is_reported_without_its_content(self):
        d = self.home / "credentials" / "modal"
        d.mkdir(parents=True, mode=0o700)
        (d / "modal.json").write_text('{"token_id": "x", "token_secret": "%s"}' % TOKEN_SECRET)
        (d / "modal.json").chmod(0o600)
        with self.assertRaises(SystemExit) as e:
            self.broker_module.connect(self.home)
        self.assertIn("nsight configure modal", str(e.exception))
        self.assertNotIn(TOKEN_SECRET, str(e.exception))


if __name__ == "__main__":
    unittest.main()
