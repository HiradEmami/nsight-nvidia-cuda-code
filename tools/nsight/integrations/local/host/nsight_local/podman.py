# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the local broker says to podman, apart from what it does with the answer: the argv of a
job phase's container and of the pin's /root measure, the constants those argvs are built from, and the
two small host-fact helpers (platform, GPU name). All of it is pure: no process is started
and no file is read. A substrate-side leaf of the package.
"""
import os
import re

from nsightbrokers import jobspec

# The job's root filesystem is its container's own writable layer: the GPU's CDI hooks write
# it as the container starts (ldconfig's cache, the driver's soname links), which a read-only
# root refuses. The layer goes with the container; it is not measured, so a job writing
# outside its mounts and these tmpfs (/opt, /usr) uses the host's disk until it ends; so does
# a run's overlay of its kept build. These sized tmpfs are its scratch outside the mounts
# (path, size, mode); the cache bind mount sits under the /tmp tmpfs. Sizes are a guess at what
# nvcc temp files need; tmpfs pages also count against --memory.
JOB_TMPFS = (("/tmp", "1g", "1777"), ("/var/tmp", "1g", "1777"), ("/run", "64m", "755"))
# The job runs as container root (--user 0:0, whatever the image's USER), which rootless
# podman maps to the operator's uid: the bind mounts are its own and writable. Its $HOME,
# /root, is a tmpfs that podman fills with the image's /root (tmpfs copy-up), so tools kept
# there (pip --user, conda) still work; it is sized at pin as the image's /root usage
# (home_kib, measured by home_size_command) plus HOME_FREE_MIB, so the copy never fills it.
HOME = "/root"
HOME_FREE_MIB = 256
# The most the image's /root may hold (KiB): every job copies it into RAM at start.
HOME_MAX_KIB = 4 << 20
# Bounds of the pin's /root measure (home_size_command).
HOME_MEASURE_TIMEOUT_S = 60
HOME_MEASURE_MEMORY = "256m"


def mount_path(path):
    path = str(path)
    if not path.startswith("/") or ":" in path or "," in path:
        raise ValueError("a mount path must be absolute, without ':' or ',': %r" % path)
    return path


# The cgroup v2 files the limits probe reads, in its container's own cgroup; cpu.max ("<quota>
# <period>") only for a job given --cpus.
LIMIT_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/pids.max")
CPU_LIMIT_FILE = "/sys/fs/cgroup/cpu.max"
LIMITS_PROBE_TIMEOUT_S = 60


def memory_bytes(memory):
    """A podman size the broker takes (digits and b, k, m or g) in bytes."""
    return int(memory[:-1]) << {"b": 0, "k": 10, "m": 20, "g": 30}[memory[-1]]


def home_tmpfs_mib(home_kib):
    """The size of the job's $HOME tmpfs: the image's /root (KiB, rounded up) plus room."""
    if not isinstance(home_kib, int) or isinstance(home_kib, bool) or home_kib < 0:
        raise ValueError("home_kib must be a non-negative int: %r" % (home_kib,))
    return -(-home_kib // 1024) + HOME_FREE_MIB


def limits_probe_command(*, podman, name, image, pids_limit, memory, cpus=None):
    """The podman argv that prints the memory.max and pids.max (and with cpus, cpu.max) of a
    container given a job's --memory, --pids-limit and --cpus (rootless podman without cgroup
    delegation drops them without an error), locked down as a job is and bounded in time."""
    return ([podman, "run", "--rm", "--name", name,
             "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--http-proxy=false", "--log-driver=none", "--read-only", "--image-volume=ignore",
             "--user", "0:0", "--pids-limit", str(pids_limit),
             "--timeout", str(LIMITS_PROBE_TIMEOUT_S)]
            + (["--memory", memory] if memory else [])
            + (["--cpus", str(cpus)] if cpus else [])
            + ["--entrypoint", "cat", image] + list(LIMIT_FILES)
            + ([CPU_LIMIT_FILE] if cpus else []))


def home_size_command(*, podman, name, image):
    """The podman argv that prints the image's /root usage (`du -sxk /root`) at pin, in a
    container as locked down as a job's, with the image's own /root (no tmpfs there), and
    bounded in time and memory."""
    return [podman, "run", "--rm", "--name", name,
            "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--http-proxy=false", "--log-driver=none", "--read-only", "--image-volume=ignore",
            "--user", "0:0", "--pids-limit", "64", "--timeout", str(HOME_MEASURE_TIMEOUT_S),
            "--memory", HOME_MEASURE_MEMORY, "--entrypoint", "du", image, "-sxk", HOME]


MOUNT_MODES = ("ro", "rw", "O")


def runtime_mounts(res, spec, tools, cache):
    """The mounts of every phase: the results, the spec, the runtime, the tools bundle and the
    compiler cache."""
    return [(str(res), jobspec.OUT, "rw"), (str(spec), jobspec.SPEC, "ro"),
            (str(jobspec.RUNTIME_DIR), jobspec.RUNTIME, "ro"), (tools, jobspec.TOOLS, "ro"),
            (cache, jobspec.CACHE, "rw")]


def phase_command(*, podman, name, image, device, mounts, pids_limit, memory, timeout_s,
                  home_kib, entry, cpus=None, tegra_runtime=None):
    """The podman argv of one phase of a local job: the container runs the runtime's `entry`
    (build, run or probe, jobspec.RUNTIME). mounts: (host path, container path, mode) with
    mode ro, rw or O (an overlay: the container writes its own copy, the host's stays as it
    is). home_kib: the image's /root usage, measured at pin (see HOME_FREE_MIB). cpus: the
    container's CPU limit (podman --cpus), none when unset. timeout_s
    is podman's own limit on the container's run, so a job is bounded even when the broker
    that started it is gone. Every mount path must be absolute and free of ':' and ','
    (a ValueError otherwise), so none can change the meaning of its -v spec. tegra_runtime
    is the host-selected crun executable for a Tegra GPU phase, not a job-supplied option."""
    if entry not in ("build", "run", "probe"):
        raise ValueError("no runtime entry %r" % (entry,))
    if tegra_runtime is not None and not device:
        raise ValueError("Tegra runtime settings require a GPU device")
    vols = []
    for host, ctr, mode in mounts:
        if mode not in MOUNT_MODES:
            raise ValueError("a mount's mode is ro, rw or O: %r" % (mode,))
        vols += ["-v", "%s:%s:%s" % (mount_path(host), mount_path(ctr), mode)]
    cmd = [podman, "run", "--rm", "--name", name,
           "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           # podman copies its own proxy variables (credentials included) into a container
           # unless told not to; the job's environment is the runtime's only.
           "--http-proxy=false",
           # The attached `podman run` carries the output to the broker; no second,
           # unbounded copy in podman's log store.
           "--log-driver=none",
           # An image's VOLUME would otherwise be a writable anonymous volume on the host's
           # disk, outside the watchdog (measured, podman 5.8).
           "--image-volume=ignore", "--user", "0:0"]
    if tegra_runtime is not None:
        cmd[1:1] = ["--runtime", tegra_runtime]
        cmd += ["--group-add", "keep-groups", "--env",
                "NSIGHT_RT_TEGRA=1"]
    for path, size, mode in JOB_TMPFS:
        cmd += ["--tmpfs", f"{path}:rw,exec,nosuid,nodev,size={size},mode={mode}"]
    cmd += ["--tmpfs", f"{HOME}:rw,exec,nosuid,nodev,size={home_tmpfs_mib(home_kib)}m,mode=700"]
    cmd += ["--pids-limit", str(pids_limit), "--timeout", str(int(timeout_s))]
    if memory:
        cmd += ["--memory", memory]
    if cpus:
        cmd += ["--cpus", str(cpus)]
    if device:
        cmd += ["--device", device]
    cmd += vols
    cmd += ["--entrypoint", "/bin/bash", image, "%s/%s" % (jobspec.RUNTIME, entry)]
    return cmd

DEVICE = "nvidia.com/gpu=all"


def host_platform():
    machine = os.uname().machine
    return "linux/" + {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)


def gpu_name(line):
    """'GPU 0: NVIDIA H100 80GB HBM3 (UUID: ...)' -> 'h100-80gb-hbm3'."""
    model = re.sub(r"^GPU \d+:\s*", "", line)
    model = re.sub(r"\s*\(UUID:.*$", "", model)
    model = re.sub(r"^NVIDIA\s+", "", model, flags=re.I)
    return re.sub(r"\s+", "-", model.strip()).lower()
