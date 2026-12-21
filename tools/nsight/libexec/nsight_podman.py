#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The podman Nsight AI Agent needs: version 4.9 or newer; and agent_flags, what libexec/nsight-agent-flags
prints for the agent container's confinement and Nsight AI Agent's image names.

4.9 is the oldest podman Nsight AI Agent is tested on (Ubuntu 24.04 packages 4.9.3). An older one cannot
start a session: the pod and the agent use options it does not have (`--userns=keep-id:uid=,gid=`,
CDI devices), and it says so only as a raw error from the first
`podman run`. Ubuntu 22.04 packages 3.4.4.

  problem(line)   None, or the one line that says what is wrong, from `podman --version` output
  agent_flags(*args)  the lines `nsight-agent-flags ARGS...` prints (pod, container, image agent,
                  image proxy); CalledProcessError when it refuses them
  main(argv)      `nsight_podman.py check [PODMAN]`: run PODMAN (default podman) --version; print
                  that line on stderr and exit 1 when the version is too old. Not installed, or
                  a version it cannot read: exit 0 (other checks say so).

Stdlib only.
"""
import re
import subprocess
import sys
from pathlib import Path

MIN_VERSION = (4, 9)


def parse_version(line):
    """(major, minor, patch) from `podman --version` output ("podman version 4.9.3",
    "podman version 5.0.0-dev"), or None."""
    m = re.match(r"\s*podman version\s+(\d+)\.(\d+)(?:\.(\d+))?", line or "")
    return tuple(int(g or 0) for g in m.groups()) if m else None


def problem(line):
    """None when podman is new enough or its version cannot be read; else one line naming the
    version found, the version needed and how to get it."""
    found = parse_version(line)
    if not found or found[:2] >= MIN_VERSION:
        return None
    return ("podman %s is older than the %d.%d Nsight AI Agent needs: install podman %d.%d or newer "
            "(Ubuntu 24.04 packages 4.9.3; upstream packages: https://podman.io/docs/installation)"
            % (".".join(map(str, found)), *MIN_VERSION, *MIN_VERSION))


def agent_flags(*args):
    """The lines libexec/nsight-agent-flags (beside this module) prints for `args`."""
    return subprocess.run([str(Path(__file__).resolve().parent / "nsight-agent-flags"), *args],
                          capture_output=True, text=True, check=True).stdout.splitlines()


def main(argv):
    if not argv or argv[0] != "check" or len(argv) > 2:
        print(__doc__.split("  main(argv)")[1].split("Stdlib")[0].strip(), file=sys.stderr)
        return 2
    try:
        out = subprocess.run([argv[1] if len(argv) == 2 else "podman", "--version"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    said = problem(out)
    if said:
        print("nsight: " + said, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
