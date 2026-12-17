#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every integration under integrations/ keeps the contract the core relies on, whatever it does.

The core's own tests use fake integrations; this runs over the real ones present in the tree
(the internal tree has several, the public tree one), so a new integration is held to the same
rules without anyone listing it here. What an integration does is tested by its own tests/
(`tests/run` runs them, one run per integration).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "libexec"))
import nsight_integrations as ci  # noqa: E402

ROOT = REPO / "integrations"
PRESENT = sorted(d for d in ROOT.iterdir() if (d / "integration.toml").is_file()) if ROOT.is_dir() else []


class Contract(unittest.TestCase):
    def test_there_is_at_least_one_integration(self):
        self.assertTrue(PRESENT, "integrations/ holds none: the contract is checked over nothing")

    def each(self):
        for d in PRESENT:
            with self.subTest(integration=d.name):
                yield d

    def test_the_descriptor_is_valid_on_every_side(self):
        for d in self.each():
            for side in ("host", "agent", "names"):
                found = ci.discover([ROOT], side=side)
                self.assertEqual(found.problems, [], side)
                self.assertIn(d.name, [i.name for i in found.integrations], side)

    def test_the_name_is_the_directory(self):
        found = ci.discover([ROOT])
        self.assertEqual(sorted(i.name for i in found.integrations), [d.name for d in PRESENT])

    def test_it_has_tests_of_its_own(self):
        for d in self.each():
            self.assertTrue(list((d / "tests").glob("test_*.py")), "no tests/test_*.py")

    def test_the_status_with_nothing_configured_says_so_in_json(self):
        import nsight_status
        from unittest import mock
        # Nothing configured includes no GPU: a status that reads the host must not find this one's.
        nothing = mock.patch.dict(os.environ, {"NSIGHT_LOCAL_NVIDIA_SMI": shutil.which("false")})
        nothing.start()
        self.addCleanup(nothing.stop)
        for item in ci.discover([ROOT]).integrations:
            if item.status is None:
                continue
            with self.subTest(integration=item.name), tempfile.TemporaryDirectory() as home:
                answer = nsight_status.run_status(item.status, home)
                self.assertIn(answer["state"], ("unset", "unavailable"), answer)
                self.assertTrue(answer["summary"])

    def test_the_proxy_hook_with_nothing_configured_says_so_in_json(self):
        for item in ci.discover([ROOT]).integrations:
            if item.proxy is None:
                continue
            with self.subTest(integration=item.name), tempfile.TemporaryDirectory() as home:
                proc = subprocess.run([str(item.proxy), home], capture_output=True, text=True,
                                      timeout=30, env={"PATH": os.environ["PATH"],
                                                       "PYTHONPATH": str(REPO / "libexec")})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIsInstance(json.loads(proc.stdout or "{}"), dict)

    def test_a_configure_command_says_how_the_integration_is_set_up(self):
        """What a session records of the integration (host.json, shown to the agent): the
        `configured` file the command writes, or, for one that only checks the host, its status."""
        for item in ci.discover([ROOT]).integrations:
            if item.configure is None:
                continue
            with self.subTest(integration=item.name):
                self.assertTrue(item.configure.configured or item.status,
                                "no `configured` file under [configure] and no [status]")

    def test_a_configure_handler_answers_help(self):
        for item in ci.discover([ROOT]).integrations:
            if item.configure is None:
                continue
            with self.subTest(integration=item.name):
                proc = subprocess.run([str(item.configure.handler), "--help"], capture_output=True,
                                      text=True, timeout=30, stdin=subprocess.DEVNULL,
                                      env={"PATH": os.environ["PATH"], "HOME": tempfile.gettempdir(),
                                           "PYTHONPATH": str(REPO / "libexec")})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(proc.stdout.strip())


if __name__ == "__main__":
    unittest.main()
