#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The agent image installs the hooks' Python packages at the versions uv.lock pins for the
tests, so the hooks run in a session on what the tests ran them on.

Run:  uv run python -m unittest tests.test_python_env -v
"""
import re
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class ImageMatchesLock(unittest.TestCase):
    def test_the_image_installs_the_locked_pydantic(self):
        lock = tomllib.loads((REPO / "uv.lock").read_text())
        [locked] = [p["version"] for p in lock["package"] if p["name"] == "pydantic"]
        dockerfile = (REPO / "harness" / "images" / "agent" / "Dockerfile").read_text()
        self.assertEqual(re.search(r"^ARG PYDANTIC_VERSION=(\S+)$", dockerfile, re.M).group(1),
                         locked)


if __name__ == "__main__":
    unittest.main()
