#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local integration's `host/configure`: how `nsight configure local` shows each step and
what to run to fix one.
"""
import sys
import unittest
from pathlib import Path

from tests.helpers import load_script

CONFIGURE = Path(__file__).resolve().parents[1] / "host" / "configure"
LIBEXEC = Path(__file__).resolve().parents[3] / "libexec"
sys.path[:0] = [str(CONFIGURE.parent), str(LIBEXEC)]  # as nsight gives a host script its modules
configure = load_script(CONFIGURE, "local_configure")
from nsight_local.hostcheck import CMD, Check  # noqa: E402

READY = [Check("GPU", "ok", "driver 595.112.07, 1 GPU: X"), Check("podman", "ok", "rootless"),
         Check("container toolkit", "ok", "version 1.20.3")]


class Render(unittest.TestCase):
    def test_a_broken_step_is_followed_by_its_numbered_commands(self):
        spec = Check("GPU spec", "fail", "the spec is too new",
                     (CMD + "echo X | sudo tee -a /etc/f", CMD + "sudo systemctl restart s",
                      "Or install podman 5.2 or newer."))
        out = configure.render(READY + [spec]).splitlines()
        tail = out[out.index("  To fix GPU spec, run these in order:"):]
        self.assertEqual(tail, ["  To fix GPU spec, run these in order:",
                                "    1. echo X | sudo tee -a /etc/f",
                                "    2. sudo systemctl restart s",
                                "    Or install podman 5.2 or newer."])
        self.assertIn("  GPU counters       -            not checked until GPU spec is fixed", out)
        self.assertFalse([line for line in out if CMD in line])

    def test_a_step_without_commands_says_what_to_do(self):
        out = configure.render(READY[:2] + [Check("container toolkit", "unset", "not installed",
                                                  ("Install it: https://example.com/a-b-c",))])
        self.assertIn("  To fix container toolkit:\n    Install it: https://example.com/a-b-c", out)

    def test_ready_steps_print_no_fix(self):
        out = configure.render(READY + [Check("GPU spec", "ok", "x", (CMD + "never shown",))])
        self.assertNotIn("To fix", out)

    def test_a_long_summary_wraps_under_itself(self):
        out = configure.render(READY + [Check("GPU spec", "fail", "word " * 40)]).splitlines()
        rows = out[out.index(next(line for line in out if "GPU spec" in line)):]
        self.assertTrue(all(len(line) <= configure.WRAP for line in out))
        self.assertTrue(rows[1].startswith(" " * 34 + "word"))


if __name__ == "__main__":
    unittest.main()
