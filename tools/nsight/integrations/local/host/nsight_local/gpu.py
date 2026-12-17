# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-selected compatibility settings for local GPU workloads only."""

import os
import shutil

from nsightbrokers.wire import BadRequest
from nsight_local import podman


class GpuSetupError(BadRequest):
    pass


def is_tegra():
    return os.path.isfile("/etc/nv_tegra_release")


def phase_command(**kwargs):
    if kwargs.get("device") and is_tegra():
        runtime = shutil.which("crun")
        if not runtime:
            raise GpuSetupError(
                "Tegra GPU jobs need crun to preserve device-access groups; "
                "install crun (for example: sudo apt-get install crun). "
                "Nsight AI Agent selects it per GPU job, not as the host default."
            )
        kwargs["tegra_runtime"] = os.path.abspath(runtime)
    return podman.phase_command(**kwargs)
