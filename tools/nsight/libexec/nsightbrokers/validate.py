# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The patterns every broker checks the names an agent sends against. A leaf of the package
(nsight_jobs and the standard library). Every pattern is applied with fullmatch
(tests/test_fullmatch.py).
"""
import re

import nsight_jobs

# The wire patterns are defined in nsight_jobs, which the agent side shares.
JOB_ID_RE = nsight_jobs.JOB_ID_RE
TOOLS_KEY_RE = nsight_jobs.TOOLS_KEY_RE
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
GPU_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MEMORY_RE = re.compile(r"^[1-9][0-9]*[bkmg]$")
DIGEST_RE = re.compile(r"@sha256:[0-9a-f]{64}\Z")  # a suffix: used with .search
