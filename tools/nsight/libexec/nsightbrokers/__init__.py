# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-side broker code (the framework every substrate builds on), installed as one directory beside
the launchers in libexec/. Nothing here is carried into the agent image.

Layering (checked by tests/test_layering.py):
  * the agent side (libexec/nsight-run, libexec/nsight_jobs.py) never imports this package;
  * inside it, wire and validate are leaves, core sits below the substrates (each integration's),
    and a substrate imports server only from its launch glue (a function named *main);
  * the flat leaves (nsight_safefs, nsight_jobs) are called module-qualified, never
    `from nsight_safefs import x`, so a test's patch of `nsight_safefs.x` reaches the call.

Wire contract: tests/test_wire_contract.py pins the keys and error strings of every op.
"""
