# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Host-side broker for local GPU jobs: one per session, as the operator.

Usage:
  nsight-local-broker --session NAME --clone DIR [--state-dir DIR]
                   [--cache-cap SIZE] [--builds-cap SIZE] [--scratch-cap SIZE]
                   [--memory SIZE|0|none] [--cpus N]

A setting not given here is taken from $NSIGHT_HOME/local/config.json, the operator's for every
session on this host: {"cache_cap": "40g", "builds_cap": "100g", "scratch_cap": "8g",
"memory": "24g", "cpus": 8}. Sizes are bytes, or a number with k, m, g or t (powers of 1024).
cache_cap (default 10g) bounds the session's compiler cache; builds_cap (default 50g) its kept
builds, evicted least recently used first; scratch_cap (default 2g) a job's results while it
runs; memory each job's memory (default 75% of RAM); cpus each job's CPUs (default: no limit).

The broker is nsightbrokers.broker.Broker on the Local substrate (nsight_local.substrate), which
says how a job's phases run. The agent is untrusted: it writes the data this broker receives
and the clone the broker reads, and keeps running while a job runs. Everything else comes from
host-owned records, never the clone's copies: $NSIGHT_HOME/sessions/<session>/environment.json
(the image reference, the tools key) and .../host.json (the host mounts); tools from
$NSIGHT_HOME/tools/<key>/<arch>. State, job records, logs, kept builds, the compiler cache and the
audit log live in --state-dir (default $NSIGHT_HOME/local/sessions/<session>), outside the agent's
reach.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import nsight_hostrec
import nsight_integrations
from nsightbrokers.broker import Broker
from nsightbrokers.validate import MEMORY_RE
from nsight_local.hostcheck import CDI_SPECS
from nsight_local.log import log
from nsight_local.substrate import Local

NSIGHT_HOME = nsight_hostrec.nsight_home()
# A job's default memory cap: this share of the host's RAM (--memory overrides).
MEMORY_SHARE = 0.75
MEMINFO = "/proc/meminfo"


def mem_total_kib(path=MEMINFO):
    """The host's MemTotal in KiB from /proc/meminfo, or None (not Linux, unreadable)."""
    try:
        with open(path) as f:
            for line in f:
                fields = line.split()
                if fields[:1] == ["MemTotal:"] and len(fields) >= 2 and fields[1].isdigit():
                    return int(fields[1])
    except OSError:
        pass
    return None


def default_memory():
    """A job's default memory cap for podman (MiB, e.g. "12288m"): MEMORY_SHARE of the
    host's RAM, or None (no cap) when the host's RAM cannot be read."""
    total = mem_total_kib()
    if not total:
        return None
    return "%dm" % max(1, int(total * MEMORY_SHARE) // 1024)


def memory_option(value):
    """The broker's --memory or config.json's memory: None (not given) is the default cap; 0,
    "0" or "none" is no cap; else a podman size (digits and b, k, m or g). A ValueError for
    anything else."""
    if value is None:
        return default_memory()
    value = str(value).strip().lower()
    if value in ("0", "none"):
        return None
    if not MEMORY_RE.fullmatch(value):
        raise ValueError("--memory must be a size such as 24g or 512m, or 0/none: %r" % value)
    return value


def cpus_option(value):
    """The broker's --cpus: None (not given) is no limit; else a positive number of CPUs, at
    most the host's. A ValueError for anything else."""
    if value is None:
        return None
    try:
        cpus = float(value)
    except (TypeError, ValueError):
        cpus = 0
    if isinstance(value, bool) or not cpus > 0:
        raise ValueError("--cpus must be a positive number of CPUs: %r" % (value,))
    cpus = min(cpus, os.cpu_count() or cpus)
    return int(cpus) if cpus == int(cpus) else cpus


def local_broker(session, clone, state_dir, *, host_json=None, env_record=None,
                 tools_root=None, **options):
    """The session's Broker on a Local substrate, its records in state_dir; `options` are
    Local's (podman, nvidia_smi, cdi_specs, the caps, memory, cpus, no_gpu)."""
    sessions = NSIGHT_HOME / "sessions" / session
    local = Local(session, clone, state_dir, nsight_home=NSIGHT_HOME,
                  host_json=host_json or sessions / "host.json",
                  tools_root=tools_root or NSIGHT_HOME / "tools", **options)
    return Broker(local, session, clone, state_dir,
                  env_record or sessions / "environment.json", note=log)


SIZE_RE = re.compile(r"^([1-9][0-9]*)([kmgt]?)$")


def size_option(value):
    """Bytes from a size: an integer, or a number with k, m, g or t (powers of 1024)."""
    m = SIZE_RE.fullmatch(str(value).strip().lower())
    if not m:
        raise ValueError("a size is a number of bytes, or a number with k, m, g or t: %r"
                         % (value,))
    return int(m.group(1)) << {"": 0, "k": 10, "m": 20, "g": 30, "t": 40}[m.group(2)]


def host_config(path):
    """The operator's settings for this host's local brokers ({} when there is no file)."""
    try:
        config = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ValueError("%s is unreadable: %s" % (path, e))
    if not isinstance(config, dict):
        raise ValueError("%s must hold a JSON object" % path)
    unknown = set(config) - {"cache_cap", "builds_cap", "scratch_cap", "memory", "cpus"}
    if unknown:
        raise ValueError("%s has settings this broker does not know: %s"
                         % (path, ", ".join(sorted(unknown))))
    return config


def main(argv):
    import nsightbrokers.server  # only the launch glue binds a socket
    p = argparse.ArgumentParser(prog="nsight-local-broker")
    p.add_argument("--session", required=True)
    p.add_argument("--clone", required=True)
    p.add_argument("--state-dir")
    p.add_argument("--cache-cap",
                   help="the most the session's compiler cache may hold (default 10g)")
    p.add_argument("--builds-cap",
                   help="the most the session's kept builds may hold (default 50g)")
    p.add_argument("--scratch-cap",
                   help="the most a job's working directory may hold while it runs (default 2g)")
    p.add_argument("--memory", help="each job's memory cap, as podman takes it (e.g. 24g), or "
                                     "0/none for no cap (default: 75%% of the host's RAM)")
    p.add_argument("--cpus", help="each job's CPUs, as podman takes them (default: no limit)")
    p.add_argument("--no-gpu", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args(argv)
    try:
        host = host_config(NSIGHT_HOME / "local" / "config.json")
        memory = memory_option(a.memory or host.get("memory"))
        cpus = cpus_option(a.cpus if a.cpus is not None else host.get("cpus"))
        cache_cap = size_option(a.cache_cap or host.get("cache_cap") or "10g")
        builds_cap = size_option(a.builds_cap or host.get("builds_cap") or "50g")
        scratch_cap = size_option(a.scratch_cap or host.get("scratch_cap") or "2g")
    except ValueError as e:
        p.error(str(e))
    clone = Path(a.clone).resolve()
    if (clone / ".nsight").is_symlink():
        raise SystemExit("nsight-local-broker: %s/.nsight is a symlink" % clone)
    cdi = os.environ.get("NSIGHT_LOCAL_CDI_SPECS")
    try:
        broker = local_broker(
            a.session, clone, a.state_dir or NSIGHT_HOME / "local" / "sessions" / a.session,
            podman=os.environ.get("NSIGHT_LOCAL_PODMAN", "podman"),
            nvidia_smi=os.environ.get("NSIGHT_LOCAL_NVIDIA_SMI", "nvidia-smi"),
            cdi_specs=tuple(cdi.split(":")) if cdi else CDI_SPECS, cache_cap=cache_cap,
            builds_cap=builds_cap, scratch_cap=scratch_cap, memory=memory, cpus=cpus,
            no_gpu=a.no_gpu)
    except (ValueError, OSError) as e:
        raise SystemExit("nsight-local-broker: %s" % e)
    log("job memory cap: %s, CPUs: %s" % (memory or "none", cpus or "no limit"))
    sock = clone / nsight_integrations.broker_socket("local")
    return nsightbrokers.server.serve(broker, sock, "nsight-local-broker", note=log)

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
