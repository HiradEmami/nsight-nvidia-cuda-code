# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local substrate's image preparation for a pin: the image pulled and its digest frozen,
rootless podman checked, a job's limits checked to apply, and the image's /root measured (it
sizes every job's $HOME tmpfs). Each takes the substrate's podman_cli.Podman.
"""
import json

from nsight_local.podman_cli import RM
from nsight_local.podman import (HOME_MAX_KIB, home_size_command, host_platform,
                              limits_probe_command, memory_bytes)
from nsightbrokers.validate import REFERENCE_RE
from nsightbrokers.wire import BadRequest

PULL_TIMEOUT_S = 3600


# What podman says when the registry's image index has no build for this machine.
NO_PLATFORM = ("no image found in image index for architecture",
               "no image found in manifest list for architecture")
AUTH = ("unauthorized", "authentication required", "denied", "401", "403")


def pull_fix(said):
    """What the operator does about a pull that failed with podman's message `said`."""
    if any(m in said for m in NO_PLATFORM):
        return ("the image has no build for this machine (%s): the operator builds and pushes "
                "one for it (a multi-platform image), or sets an environment that has one"
                % host_platform())
    if any(m in said.lower() for m in AUTH):
        return "the registry refused the login: the operator runs `podman login` for it"
    return "the operator checks the reference, and for a private registry `podman login`"


def pull(podman, ref):
    """(the reference jobs run, its digest): pulled as the registry serves it now, then
    inspected."""
    proc = podman("pull", ref, timeout=PULL_TIMEOUT_S)
    if proc.returncode != 0:
        said = (proc.stderr or "").strip()[-400:] or "no message"
        raise BadRequest("cannot pull %s for local jobs (%s); %s" % (ref, said, pull_fix(said)))
    proc = podman("image", "inspect", ref)
    try:
        info = json.loads(proc.stdout)[0]
        image_id = info["Id"].split(":")[-1]
    except (ValueError, LookupError, TypeError, AttributeError):
        raise BadRequest("podman cannot inspect the image %s" % ref)
    digests = [d for d in info.get("RepoDigests") or [] if isinstance(d, str)]
    # The repository of ref: drop a digest, then a tag (a ':' after the last '/').
    repo = ref.split("@")[0]
    if ":" in repo.split("/")[-1]:
        repo = repo.rsplit(":", 1)[0]
    mine = [d for d in digests if d.split("@")[0] == repo]
    image = (mine or digests or [image_id])[0]
    if not REFERENCE_RE.fullmatch(image):
        raise BadRequest("podman reports an unusable reference for %s: %r" % (ref, image))
    digest = image.split("@", 1)[1] if "@" in image else "sha256:" + image_id
    return image, digest


def check_rootless(podman):
    """Refuse a rootful podman: the job's root must map to the operator's uid, not root."""
    proc = podman("info", "--format", "{{.Host.Security.Rootless}}")
    answer = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise BadRequest("cannot ask podman whether it runs rootless (%s)"
                         % ((proc.stderr or "").strip()[-300:] or "exit %s" % proc.returncode))
    if answer != "true":
        raise BadRequest("podman is running rootful; local jobs need rootless podman so "
                         "container root maps to your uid, not root")


def check_limits(podman, image, *, memory, pids_limit, cpus):
    """Refuse a podman that does not apply a job's --memory, --pids-limit and --cpus:
    rootless podman without the cgroup v2 memory, pids and cpu controllers delegated to the
    user drops them without an error. A container of `image` reads its own limits."""
    name = podman.name("limits")
    podman(*RM, name)
    proc = podman(*limits_probe_command(podman=podman.binary, name=name, image=image,
                                        pids_limit=pids_limit, memory=memory, cpus=cpus)[1:])
    got = (proc.stdout or "").split()
    want = 4 if cpus else 2  # cpu.max is two numbers
    mem, pids, *cpu = got if len(got) == want else ["?"] * want
    # The kernel rounds memory.max down to a page.
    mem_ok = memory is None or (
        mem.isdigit() and 0 <= memory_bytes(memory) - int(mem) < 1 << 20)
    cpu_ok = not cpus or (all(c.isdigit() for c in cpu) and int(cpu[1]) > 0
                          and abs(int(cpu[0]) / int(cpu[1]) - cpus) < 0.01)
    if proc.returncode != 0:
        podman(*RM, name)  # a client timed out leaves its container
        raise BadRequest("podman cannot start a container of %s to check a job's limits "
                         "(podman: %s)" % (image, (proc.stderr or "").strip()[-300:]
                                            or "exit %s" % proc.returncode))
    if not mem_ok or pids != str(pids_limit) or not cpu_ok:
        raise BadRequest(
            "podman does not apply a local job's limits (asked for --memory %s, "
            "--pids-limit %d%s, the container got memory.max %s, pids.max %s%s); rootless "
            "podman needs the cgroup v2 memory and pids controllers (and cpu, for a cpus "
            "setting) delegated to the operator's user (a systemd user session), and local "
            "jobs are refused until it has them"
            % (memory or "(none)", pids_limit, " and --cpus %s" % cpus if cpus else "", mem,
               pids, " and cpu.max %s" % " ".join(cpu) if cpus else ""))


def home_usage(podman, image):
    """The image's /root usage in KiB, which sizes every job's $HOME tmpfs."""
    name = podman.name("home")
    podman(*RM, name)
    proc = podman(*home_size_command(podman=podman.binary, name=name, image=image)[1:])
    # du's total stands even when it exits 1 over an unreadable entry; an undercount
    # shows as the probe failing to create its container (ENOSPC), with its log.
    first = ((proc.stdout or "").split() or [""])[0]
    if not first.isdigit():
        podman(*RM, name)  # a client timed out leaves its container
        raise BadRequest("cannot measure /root in %s (%s); nothing is pinned"
                         % (image, (proc.stderr or "").strip()[-300:]
                            or "exit %s" % proc.returncode))
    kib = int(first)
    if kib > HOME_MAX_KIB:
        raise BadRequest("the image's /root holds %.1f GiB (at most %d GiB); a job's /root "
                         "tmpfs would need that much RAM at every start — remove it from "
                         "the image or keep tools out of /root; nothing is pinned"
                         % (kib / (1 << 20), HOME_MAX_KIB >> 20))
    return kib
