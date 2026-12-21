#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local integration's descriptor and its broker agree: the broker's state is where the
session helper keeps it, and the kind is what a session spec says.
"""
import os
import sys
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import load_script

LOCAL = Path(__file__).resolve().parent.parent
HOST = LOCAL / "host"
sys.path[:0] = [str(HOST), str(LOCAL.parents[1] / "libexec")]
import nsight_integrations  # noqa: E402


class Descriptor(unittest.TestCase):
    def setUp(self):
        self.data = tomllib.loads((LOCAL / "integration.toml").read_text())

    def test_the_session_helper_keeps_the_state_the_descriptor_names(self):
        with mock.patch.dict(os.environ, {"NSIGHT_HOME": "/nsight-home"}):
            session = load_script(HOST / "session", "nsight_local_session_d")
        self.assertEqual(session.HELPER.sessions, Path("/nsight-home") / self.data["broker"]["state"])

    def test_it_is_the_substrate_local_and_finds_its_own_gpu(self):
        found = nsight_integrations.discover([LOCAL.parent], side="host")
        self.assertEqual(found.problems, [])
        item = found.substrate_for("local")
        self.assertTrue(item.detects_gpu)
        self.assertIn("no network", item.hint)


if __name__ == "__main__":
    unittest.main()
