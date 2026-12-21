#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local integration's `host/status`: what `nsight configure` shows for this machine's GPUs.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import load_script

STATUS = Path(__file__).resolve().parents[1] / "host" / "status"
LIBEXEC = Path(__file__).resolve().parents[3] / "libexec"
DRIVER = "580.142"


def load():
    sys.path[:0] = [str(STATUS.parent), str(LIBEXEC)]  # as nsight gives a host script its modules
    return load_script(STATUS, "local_status")


def spec_for(driver):
    return '{"hostPath": "/usr/lib/aarch64-linux-gnu/libcuda.so.%s"}' % driver


class Status(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.status = load()
        self.smi = self.script("nvidia-smi", 'case "$1" in\n'
                               "  -L) echo 'GPU 0: NVIDIA GB10 (UUID: x)' ;;\n"
                               "  --query-gpu=driver_version) echo %s ;;\nesac\n" % DRIVER)
        self.podman = self.script("podman", 'case "$1" in\n  info) echo true ;;\n'
                                  "  --version) echo 'podman version 4.9.3' ;;\nesac\n")
        self.ctk = self.script("nvidia-ctk", "echo 'NVIDIA Container Toolkit CLI version 1.19.0'\n")
        self.cdi = self.base / "nvidia.json"
        self.params = self.base / "params"
        self.params.write_text("RmProfilingAdminOnly: 0\n")
        self.units = self.base / "units"
        self.units.mkdir()

    def script(self, name, body):
        path = self.base / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path

    def answer(self, system="Linux"):
        return self.status.answer(self.base, nvidia_smi=str(self.smi),
                                  cdi_specs=(str(self.cdi),), system=system,
                                  podman=str(self.podman), nvidia_ctk=str(self.ctk),
                                  params=str(self.params), unit_dirs=(str(self.units),))

    def test_a_gpu_and_a_spec_for_its_driver_is_ok(self):
        self.cdi.write_text(spec_for(DRIVER))
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("ok", ""))
        self.assertEqual(a["summary"], "1 GPU: NVIDIA GB10")

    def test_counters_only_admins_may_read_is_ok_and_says_so(self):
        self.cdi.write_text(spec_for(DRIVER))
        self.params.write_text("RmProfilingAdminOnly: 1\n")
        a = self.answer()
        self.assertEqual(a["state"], "ok")
        self.assertIn("no GPU counters", a["summary"])
        self.assertIn("nsight configure local", a["summary"])

    def test_a_gpu_without_a_cdi_spec_is_unset_and_says_configure_local(self):
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("unset", "nsight configure local"))
        self.assertIn("no CDI spec", a["summary"])

    def test_a_spec_for_another_driver_is_broken(self):
        self.cdi.write_text(spec_for("575.57.08"))
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("broken", "nsight configure local"))
        self.assertIn("575.57.08", a["summary"])

    def test_no_container_toolkit_is_unset(self):
        self.cdi.write_text(spec_for(DRIVER))
        self.ctk = self.base / "missing-ctk"
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("unset", "nsight configure local"))
        self.assertIn("nvidia-ctk", a["summary"])

    def test_rootful_podman_is_broken(self):
        self.cdi.write_text(spec_for(DRIVER))
        self.podman = self.script("podman", "echo false\n")
        a = self.answer()
        self.assertEqual(a["state"], "broken")
        self.assertIn("rootful", a["summary"])

    def test_an_old_podman_is_broken_and_names_the_version_needed(self):
        self.cdi.write_text(spec_for(DRIVER))
        self.podman = self.script("podman", 'case "$1" in\n  info) echo true ;;\n'
                                  "  --version) echo 'podman version 3.4.4' ;;\nesac\n")
        a = self.answer()
        self.assertEqual(a["state"], "broken")
        self.assertIn("podman 3.4.4 is older than the 4.9", a["summary"])

    def test_no_gpu_is_unavailable(self):
        self.smi.write_text("#!/bin/sh\nexit 1\n")
        a = self.answer()
        self.assertEqual((a["state"], a["next"]), ("unavailable", ""))

    def test_a_host_that_is_not_linux_is_unavailable(self):
        self.cdi.write_text(spec_for(DRIVER))
        a = self.answer(system="Darwin")
        self.assertEqual((a["state"], a["next"]), ("unavailable", ""))
        self.assertIn("Linux", a["summary"])


if __name__ == "__main__":
    unittest.main()
