# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Process liveness that works on Linux and macOS (no /proc needed)."""
import os
import subprocess
from pathlib import Path

PROC = "/proc"


def _cmdline(pid):
    """The pid's command line as a list of arguments, or None if it is not running."""
    try:
        return Path("%s/%d/cmdline" % (PROC, pid)).read_bytes().decode(
            errors="replace").split("\0")
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.split() if out.returncode == 0 and out.stdout.strip() else None


def broker_pid(state_dir, name, script_name):
    """The pid of session `name`'s running broker (state_dir/broker.pid), or None: the pid
    is alive and its command line names `script_name` and `--session name`."""
    try:
        pid = int(Path(state_dir, "broker.pid").read_text())
        os.kill(pid, 0)
    except PermissionError:
        pass  # alive, owned by another user; the command line decides
    except (OSError, ValueError):
        return None
    args = _cmdline(pid)
    if not args or not any(script_name in a for a in args):
        return None
    for i, a in enumerate(args[:-1]):
        if a == "--session" and args[i + 1] == name:
            return pid
    return None
