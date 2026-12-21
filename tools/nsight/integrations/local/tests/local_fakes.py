# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fakes for the local broker's tests (test_local_broker.py, test_wire_contract_local.py): a
podman that runs a job's runtime on the host, and an nvidia-smi.

Write FAKE_PODMAN and FAKE_SMI into one bin directory, with fake.json (the podman's
configuration), gpus.txt (what `nvidia-smi -L` lists) and optionally driver.txt (the driver
version, default 580.142) beside them.
"""

# A podman stand-in: logs every call, keeps "present" images, and for `run` runs the phase's
# runtime script (the mounted /opt/nsight-runtime/<entry>) with bash on the host, with the
# runtime's NSIGHT_RT_* variables naming each mount's host path (registering the container by
# name so `rm -f` can kill it). The pin's probe is answered from fake.json (probe_rc,
# cuda_arch, cpu_arch, counters: null for none). Each runtime run appends to envs.jsonl what it was
# given: {"entry", "mounts": {ctr: [host, mode]}, "spec": {file: text}, "builds": the host
# directory standing for /nsight/builds (job phases)}. A job's command inherits the NSIGHT_RT_*
# variables, so a test's script finds the cache's host dir as "$NSIGHT_RT_CACHE".
# It isolates nothing: the job inherits the host's environment, sees the whole host filesystem
# and has the host's network (--network=none is only recorded).
# A test here proves what the broker asks podman for, never that a job is isolated.
FAKE_PODMAN = r'''#!/usr/bin/env python3
import json, os, signal, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(HERE, "fake.json")))
args = sys.argv[1:]
with open(os.path.join(HERE, "raw-calls.jsonl"), "a") as f:
    f.write(json.dumps(args) + "\n")
if args[:1] == ["--runtime"]:
    args = args[2:]
with open(os.path.join(HERE, "calls.jsonl"), "a") as f:
    f.write(json.dumps(args) + "\n")
state = os.path.join(HERE, "containers")
os.makedirs(state, exist_ok=True)
present_path = os.path.join(HERE, "present.json")
present = json.load(open(present_path)) if os.path.exists(present_path) else cfg.get("present", [])
if args[:1] == ["info"]:
    # Only the broker's rootless question: {{.Host.Security.Rootless}}.
    if cfg.get("info_fails"):
        print("Error: cannot connect to podman", file=sys.stderr)
        sys.exit(125)
    print(cfg.get("rootless", "true"))
    sys.exit(0)
if args[:2] == ["image", "exists"]:
    sys.exit(0 if args[2] in present else 1)
if args[:2] == ["container", "exists"]:
    if cfg.get("exists_rc") is not None:
        sys.exit(cfg["exists_rc"])
    sys.exit(0 if os.path.exists(os.path.join(state, args[-1])) else 1)
def wait_for(path, limit=60):
    """Block until the test creates `path` (a release flag), at most `limit` seconds."""
    import time
    deadline = time.monotonic() + limit
    while not os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.01)
if args[:1] == ["pull"]:
    if cfg.get("pull_wait"):
        wait_for(cfg["pull_wait"])
    if cfg.get("pull_fails"):  # True, or what podman says
        said = cfg["pull_fails"] if isinstance(cfg["pull_fails"], str) else "Error: unauthorized"
        print(said, file=sys.stderr)
        sys.exit(125)
    present.append(args[-1])
    json.dump(present, open(present_path, "w"))
    sys.exit(0)
if args[:2] == ["image", "inspect"]:
    if args[-1] not in present:
        sys.exit(125)
    print(json.dumps([{"Id": cfg["id"], "RepoDigests": cfg.get("digests", [])}]))
    sys.exit(0)
if args[:1] == ["rm"]:
    if cfg.get("rm_fails"):
        print("Error: cannot remove", file=sys.stderr)
        sys.exit(125)
    path = os.path.join(state, args[-1])
    try:
        pid = int(open(path).read())
    except (OSError, ValueError):
        sys.exit(1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        os.unlink(path)
    except OSError:
        pass
    sys.exit(0)
if args[:1] == ["run"]:
    entry = args[-1].rsplit("/", 1)[-1]
    if cfg.get("run_fails") or (cfg.get("probe_start_fails") and entry == "probe"):
        print("Error: crun: cannot start the container", file=sys.stderr)
        sys.exit(126)
    i, mounts, name, opts = 1, {}, None, {}
    while args[i] != "--entrypoint":
        if args[i] == "-v":
            host, ctr, mode = args[i + 1].split(":")
            mounts[ctr] = (host, mode)
            i += 2
        elif args[i] in ("--name", "--pids-limit", "--memory", "--cpus", "--device", "--timeout"):
            opts[args[i]] = args[i + 1]
            if args[i] == "--name":
                name = args[i + 1]
            i += 2
        else:
            i += 1
    if args[i + 1] == "cat":
        # The limits probe (limits_probe_command): a host that applies --memory,
        # --pids-limit and --cpus, unless fake.json's "limits" gives what the container got.
        mem = opts.get("--memory", "max")
        if mem != "max":
            mem = str(int(mem[:-1]) << {"b": 0, "k": 10, "m": 20, "g": 30}[mem[-1]])
        got = [mem, opts.get("--pids-limit", "max")]
        if "--cpus" in opts:
            got.append("%d 100000" % round(float(opts["--cpus"]) * 100000))
        print("\n".join(cfg.get("limits", got)))
        sys.exit(0)
    if args[i + 1] == "du":
        # The pin's measure of the image's /root (home_size_command).
        print("%s\t/root" % cfg.get("root_kib", 12))
        sys.exit(0)
    path = os.path.join(state, name)
    open(path, "w").write(str(os.getpid()))
    out = mounts["/nsight/out"][0]
    # What the runtime is given, for the tests to read: each mount and the spec's files.
    spec_dir = mounts["/nsight/spec"][0]
    spec = {n: open(os.path.join(spec_dir, n), "rb").read().decode(errors="replace")
            for n in sorted(os.listdir(spec_dir))}
    seen = {"entry": entry, "mounts": mounts, "spec": spec}
    if cfg.get("stdout_bytes"):
        if cfg.get("stdout_delay"):
            import time
            time.sleep(cfg["stdout_delay"])
        sys.stdout.write("x" * cfg["stdout_bytes"])
        sys.stdout.flush()
    def record_seen():
        with open(os.path.join(HERE, "envs.jsonl"), "a") as f:
            f.write(json.dumps(seen) + "\n")
    if entry == "probe":
        record_seen()
        if cfg.get("probe_wait"):
            wait_for(cfg["probe_wait"])
        record = os.path.join(out, ".nsight-job", "probe")
        os.makedirs(record, exist_ok=True)
        open(os.path.join(record, "log"), "w").write("probed\n")
        for key in ("cuda_arch", "cpu_arch", "counters"):
            if cfg.get(key, "") is not None:
                open(os.path.join(record, key), "w").write(cfg.get(key, {"cuda_arch": "90", "cpu_arch": "neoverse-v2", "counters": "yes"}[key]) + "\n")
        rc = cfg.get("probe_rc", 0)
    else:
        # The container's paths, as the runtime's NSIGHT_RT_* variables name them on the host.
        # Each tree under /nsight/builds/<key> is a link to its host dir; an overlay (mode O) is
        # a copy of it, so the job writes its own and the host's stays as it is.
        import shutil, tempfile
        builds = tempfile.mkdtemp(prefix="fake-builds-", dir=HERE)
        for ctr, (host, mode) in mounts.items():
            if ctr.startswith("/nsight/builds/"):
                dest = os.path.join(builds, ctr.rsplit("/", 1)[-1])
                if mode == "O":
                    shutil.copytree(host, dest, symlinks=True)
                else:
                    os.symlink(host, dest)
        env = dict(os.environ, NSIGHT_RT_SPEC=mounts["/nsight/spec"][0], NSIGHT_RT_OUT=out,
                   NSIGHT_RT_BUILDS=builds, NSIGHT_RT_CACHE=mounts["/tmp/.nsight-cache"][0],
                   NSIGHT_RT_TOOLS=mounts["/opt/nsight-tools"][0],
                   NSIGHT_RT_CCACHE_BIN=tempfile.mkdtemp(prefix="fake-ccache-bin-", dir=HERE))
        seen["builds"] = builds
        record_seen()
        script = os.path.join(mounts["/opt/nsight-runtime"][0], entry)
        if cfg.get("client_dies"):
            # The podman client goes (killed, out of memory) and the container keeps running.
            child = subprocess.Popen(["bash", script], env=env, start_new_session=True)
            open(path, "w").write(str(child.pid))
            sys.exit(137)
        rc = subprocess.run(["bash", script], env=env).returncode
    try:
        os.unlink(path)
    except OSError:
        pass
    sys.exit(rc)
sys.exit(2)
'''
FAKE_SMI = r'''#!/bin/bash
case "$1" in
  -L) cat "$(dirname "$0")/gpus.txt" ;;
  --query-gpu=compute_cap) echo 9.0 ;;
  --query-gpu=driver_version) cat "$(dirname "$0")/driver.txt" 2>/dev/null || echo 580.142 ;;
esac
'''
REF = "nvcr.io/nvidia/cuda:13.0-devel"
IMAGE_ID = "f" * 64
RUN_DIGEST = "nvcr.io/nvidia/cuda@sha256:" + "ab" * 32
GPU_LINE = "GPU 0: NVIDIA H100 80GB HBM3 (UUID: GPU-1234)"
