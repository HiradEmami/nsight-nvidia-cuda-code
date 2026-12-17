# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local substrate's podman CLI: one call, a container's name, and stopping a container and
checking that it is gone (bounded removal tries).
"""
import os
import signal
import subprocess
import time

from nsight_local.log import log

PODMAN_TIMEOUT_S = 120
# Tries at removing a container before it is reported as still there.
RM_TRIES = 3
# Removing a job's container kills it at once: its PID 1 is the bash wrapper, which ignores
# the SIGTERM of a graceful stop, so a stop timeout only lets the job write for that long
# past a breach or its time limit.
RM = ("rm", "-f", "-t", "0")


class Podman:
    def __init__(self, binary, session):
        self.binary, self.session = binary, session

    def name(self, job_id):
        """The container of a job (or of a pin's probe: job_id "probe", "home", "limits")."""
        return "nsight-local-%s-%s" % (self.session, job_id)

    def __call__(self, *args, timeout=PODMAN_TIMEOUT_S):
        """One podman call; an OSError or a timeout is a CompletedProcess with exit -1."""
        try:
            return subprocess.run([self.binary, *args], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return subprocess.CompletedProcess(args, -1, "", str(e))

    def kill(self, proc, name):
        """Remove the container (it outlives its podman client), reap the client, and check
        the container is gone. Returns True when it is."""
        self(*RM, name)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        return self.verify_gone(name)

    def verify_gone(self, name):
        """True once `podman container exists` says no (exit 1); else it is removed."""
        if self("container", "exists", name).returncode == 1:
            return True
        return self.remove(name)

    def remove(self, name):
        """`podman rm -f` until `podman container exists` says it is gone (exit 1, nothing
        else: an error is not an answer). Bounded tries; True when gone."""
        for attempt in range(RM_TRIES):
            self(*RM, name)
            if self("container", "exists", name).returncode == 1:
                return True
            time.sleep(0.2 * attempt)
        log("the container %s could not be removed" % name)
        return False
