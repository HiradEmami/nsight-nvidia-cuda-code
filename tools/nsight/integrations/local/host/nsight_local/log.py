# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local broker's log: one line per message to stderr, which nsight-local-session sends to
the session's broker.log."""
import sys

import nsight_jobs


def log(message):
    """One line to the broker log; the agent's text in it (file and job names) escaped."""
    print("nsight-local-broker: %s" % nsight_jobs.one_line(message), file=sys.stderr, flush=True)
