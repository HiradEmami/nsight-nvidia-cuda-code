# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal integration's host code: the broker, its substrate, its transport, and the
operator's credential."""
from pathlib import Path

import nsight_hostenv

# Its Python environment, $NSIGHT_HOME/modal/venv, made by `nsight configure modal`; the broker runs
# under its interpreter, everything else under the host's python3.
HOSTENV = nsight_hostenv.HostEnv("modal", "modal",
                              Path(__file__).resolve().parent.parent / "requirements.txt",
                              "`modal` package")
