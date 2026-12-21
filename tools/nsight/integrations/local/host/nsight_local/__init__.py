# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local integration's host side: this machine's GPUs, through a per-session broker that
runs each job in a container of the job environment (broker.py, entry ../broker; its parts:
podman.py the container command, image.py the job environment image, podman_cli.py the podman
calls and the container's life, cache.py the build cache, hostfacts.py what this host offers,
log.py the broker's log). ../session starts and stops the broker with the session.
"""
