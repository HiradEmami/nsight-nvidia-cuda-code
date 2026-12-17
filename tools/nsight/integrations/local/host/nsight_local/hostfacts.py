# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local substrate's host facts: what this machine offers and what the operator recorded for
the session, read fresh on every request and never taken from the clone: whether a GPU and a
CDI spec for its driver are there (hostcheck), the GPUs, and the operator's read-only host
mounts.
"""
from nsight_local.hostcheck import local_gpus
from nsight_local.hostcheck import unavailable_reason
from nsight_local.podman import gpu_name, mount_path
from nsightbrokers.request import host_mounts
from nsightbrokers.wire import BadRequest


def check_host(nvidia_smi, cdi_specs):
    reason = unavailable_reason(nvidia_smi, cdi_specs)
    if reason:
        raise BadRequest(reason)


def gpu_names(nvidia_smi):
    return sorted({gpu_name(g) for g in local_gpus(nvidia_smi)})


def data_mounts(host_json, session, clone, nsight_home):
    """The operator's read-only host mounts, [(host path, container path)] (request.host_mounts);
    refuses one podman cannot take."""
    pairs = []
    for host, container in host_mounts(host_json, session, clone, nsight_home):
        try:
            pairs.append((mount_path(host), mount_path(container)))
        except ValueError:
            raise BadRequest("the session's host mount %s -> %s is not usable (both paths must "
                             "be absolute, without ':' or ','); the operator fixes it in %s"
                             % (host, container, host_json))
    return pairs
