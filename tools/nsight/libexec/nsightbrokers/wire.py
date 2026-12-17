# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a request to a broker is, apart from what a broker does with it: the error a bad request
raises (and the one a job over the cost budget raises), the size a request line may have, and the
variable naming where the sockets are bound. A leaf of the package (the standard library only).
"""

MAX_REQUEST_BYTES = 1 << 16
# The host-only directory the brokers bind their sockets in, when they are forwarded from there
# (macOS); unset, a socket is in the clone's .nsight.
BIND_DIR_ENV = "NSIGHT_BROKER_BIND_DIR"


class BadRequest(Exception):
    pass


class OverBudget(BadRequest):
    """A job declined because what was spent has reached the cost budget. The server answers it
    with code "over_budget", so the agent tells it from any other refusal."""

    def __init__(self, spent_usd, cap_usd):
        self.spent_usd, self.cap_usd = spent_usd, cap_usd
        super().__init__(
            "the substrate's cost budget is reached: $%.2f of $%.2f spent. Do not run this again "
            "unless the operator raises the budget." % (spent_usd, cap_usd))
