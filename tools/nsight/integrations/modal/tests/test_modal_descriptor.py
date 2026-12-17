#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal integration's descriptor: what the core finds when it scans integrations/.
"""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "libexec"))
sys.path.insert(0, str(REPO / "integrations" / "modal" / "host"))
import nsight_integrations  # noqa: E402
from nsight_modal import HOSTENV  # noqa: E402


class Descriptor(unittest.TestCase):
    def setUp(self):
        found = nsight_integrations.discover([REPO / "integrations"], side="host")
        self.problems = [p for p in found.problems if "modal" in str(p)]
        self.item = next((i for i in found.integrations if i.name == "modal"), None)

    def test_the_core_finds_it_with_no_problems(self):
        self.assertEqual(self.problems, [])
        self.assertIsNotNone(self.item)

    def test_it_is_the_modal_substrate_on_its_own_state(self):
        sub, broker = self.item.substrate, self.item.broker
        self.assertEqual((sub.kind, broker.state), ("modal", "modal/sessions"))
        self.assertTrue(sub.hint)

    def test_nsight_configure_modal_names_a_handler_and_the_credential_file(self):
        conf = self.item.configure
        self.assertEqual(conf.command, "modal")
        self.assertEqual(conf.configured, "credentials/modal/modal.json")
        self.assertEqual(set(conf.flags), {"--secret-stdin", "--no-check"})
        self.assertTrue(conf.handler.is_file())

    def test_the_environment_gets_the_package_the_broker_imports_in_a_bounded_range(self):
        self.assertEqual(HOSTENV.requirements, REPO / "integrations" / "modal" / "host" /
                         "requirements.txt")
        (req,) = [line for line in HOSTENV.requirements.read_text().splitlines()
                  if line.strip() and not line.startswith("#")]
        self.assertRegex(req, r"^%s>=[\d.]+,<[\d.]+$" % HOSTENV.module)

    def test_the_hint_the_agent_reads_says_it_is_billed_and_sees_no_host_directories(self):
        hint = self.item.substrate.hint
        self.assertIn("billed", hint)
        self.assertIn("no host directories", hint)
        # the core's startup text for a session without mounts must not mention mounts
        self.assertNotIn("mount", hint)
        self.assertLessEqual(len(hint), nsight_integrations.HINT_MAX)

    def test_status_and_session_helper_are_declared(self):
        self.assertEqual(self.item.status.name, "status")
        self.assertEqual(self.item.session.name, "session")


if __name__ == "__main__":
    unittest.main()
