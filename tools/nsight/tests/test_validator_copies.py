#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""nsight-summary reads the meters' files under the hooks' size limits, and a meter is named after an
integration, so nsight_pricing's meter pattern is nsight_integrations' name pattern.
"""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "libexec"), str(REPO / "agent" / "hooks")]
import _nsight_limits  # noqa: E402
import nsight_pricing  # noqa: E402
import nsight_integrations  # noqa: E402
from tests.helpers import load_script  # noqa: E402


class Copies(unittest.TestCase):
    def test_a_meter_is_named_as_an_integration(self):
        self.assertEqual(nsight_pricing.METER_RE.pattern, nsight_integrations.NAME_RE.pattern)

    def test_meter_reading_limits_agree(self):
        s = load_script(REPO / "libexec" / "nsight-summary", "nsight_summary")
        self.assertEqual(
            (s._METER_MAX, s._METER_FILES_MAX, s._INFERENCE_MAX, s._HOST_RECORD_MAX),
            (_nsight_limits.METER_READING_MAX, _nsight_limits.MAX_METERS,
             _nsight_limits.INFERENCE_FILE_MAX, _nsight_limits.HOST_RECORD_MAX))


if __name__ == "__main__":
    unittest.main()
