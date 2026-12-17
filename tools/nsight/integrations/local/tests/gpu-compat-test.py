#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Opt-in hardware checks; use a fresh --work directory and an idle GPU.

No agent, model-provider credentials or inference calls are involved. --device scopes only
this private test broker; --configure additionally exercises the default all-GPU host check.
The tools directory must contain bin/nsys and bin/ncu and their distribution files.
The environment image must already be cached with podman pull.
"""

import argparse, dataclasses, json, os, shutil, subprocess, sys, threading, time, types
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--source", required=True)
p.add_argument("--tools", required=True)
p.add_argument("--work", required=True)
p.add_argument("--image", default="nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04")
p.add_argument("--device", default="nvidia.com/gpu=all")
p.add_argument("--configure", action="store_true")
a = p.parse_args()
src = Path(a.source).resolve()
work = Path(a.work).resolve()
work.mkdir(parents=True)
tools = Path(a.tools).resolve()
sys.path[:0] = [str(src / "libexec"), str(src / "integrations/local/host")]
from nsight_local import hostcheck, substrate, gpu
from nsight_local import image as image_api
from nsight_local.podman_cli import Podman
from nsightbrokers import jobspec
from nsightbrokers.substrate import Pin

summary = {
    "tegra": gpu.is_tegra(),
    "source": str(src),
    "image": a.image,
    "device": a.device,
    "checks": {},
}


def record():
    (work / "summary.json").write_text(
        json.dumps(summary, indent=2, default=str) + "\n"
    )


def invoke(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"{cmd[0:3]} failed: {r.stderr[-500:]}")
    return r.stdout.strip()


podman = Podman("podman", "gpu-admission-" + str(os.getpid()))
image_api.check_rootless(podman)
summary["runtime_before"] = invoke(
    ["podman", "info", "--format", "{{.Host.OCIRuntime.Name}}"]
)
try:
    summary["image_id"] = invoke(
        ["podman", "image", "inspect", "--format", "{{.Id}}", a.image]
    )
except RuntimeError as e:
    raise RuntimeError(
        "Cache the environment image first: podman pull " + a.image
    ) from e
image_api.check_limits(podman, a.image, memory="8g", pids_limit=4096, cpus=None)
summary["checks"]["admission"] = {"rootless": True, "memory": "8g", "pids_limit": 4096}
record()
if a.configure:
    checks = hostcheck.check_job(
        str(tools), image=a.image, say=lambda s: print(s, flush=True)
    )
    summary["checks"]["configure"] = [dataclasses.asdict(x) for x in checks]
    record()
    assert checks[0].state == "ok", checks
clone = work / "clone"
shutil.copytree(src / "demo", clone)
for f in clone.iterdir():
    if f.name in ("bench", "kernel.o", "bench.o"):
        f.unlink()
sub = substrate.Local(
    "gpu-validation-" + str(os.getpid()),
    clone,
    work / "broker",
    nsight_home=work / "home",
    host_json=work / "host.json",
    tools_root=tools.parent.parent,
    pids_limit=4096,
    memory="8g",
)
sub.time_limit_s = 180
sub.build_limit_s = 180
# Select only the operator-approved idle device for this isolated test broker.
substrate.DEVICE = a.device
try:
    targets = sub.probe(a.image, summary["image_id"], str(tools), 0)
    summary["checks"]["broker_probe"] = targets
    record()
    tree = work / "tree"
    shutil.copytree(clone, tree)
    pin = Pin(
        gpu="validation",
        image=a.image,
        digest=summary["image_id"],
        reference=a.image,
        extra={"home_kib": 0},
    )
    for name, build, argv in [
        ("build", "make", None),
        (
            "run",
            None,
            [
                "bash",
                "-ec",
                'make test; ./bench --iters 20; nsys profile --force-overwrite true -o "$NSIGHT_OUT/demo" ./bench --iters 2; nsys export --type sqlite -o "$NSIGHT_OUT/demo.sqlite" "$NSIGHT_OUT/demo.nsys-rep"',
            ],
        ),
    ]:
        root = work / name
        root.mkdir()
        spec = root / "spec"
        res = root / "res"
        (res / "out").mkdir(parents=True)
        jobspec.write_spec(
            spec,
            job=name,
            sides=[("current", "demo")],
            build_keys=["demo"],
            build=build,
            argv=argv,
            limit_bytes=200 << 20,
            cuda_arch=targets.get("cuda_arch"),
            cpu_arch=targets.get("cpu_arch"),
        )
        phase = types.SimpleNamespace(
            name=name,
            job_id=name,
            pin=pin,
            context={"tools": str(tools), "mounts": []},
            results=res,
            out="out",
            spec=spec,
            trees={"demo": tree},
            time_min=3,
            stopping=threading.Event(),
            audit=lambda event: print(json.dumps(event), flush=True),
            started=lambda handle: print("STARTED " + handle, flush=True),
        )
        result = sub.phase(phase)
        summary["checks"][name] = dataclasses.asdict(result)
        logs = list((res / "out/.nsight-job" / name).rglob("rc"))
        summary["checks"][name]["command_exit_codes"] = [
            x.read_text().strip() for x in logs
        ]
        record()
        assert result.cause is None, result
        assert logs and all(x.read_text().strip() == "0" for x in logs)
    db = work / "run/res/out/demo.sqlite"
    import sqlite3

    c = sqlite3.connect(db)
    rows = c.execute(
        "select deviceId,count(*) from CUPTI_ACTIVITY_KIND_KERNEL group by deviceId"
    ).fetchall()
    summary["checks"]["trace_kernels"] = rows
    summary["checks"]["trace_devices"] = c.execute(
        "select id,name from TARGET_INFO_GPU"
    ).fetchall()
    assert sum(n for _, n in rows) > 0
    summary["runtime_after"] = invoke(
        ["podman", "info", "--format", "{{.Host.OCIRuntime.Name}}"]
    )
    assert summary["runtime_after"] == summary["runtime_before"]
    summary["success"] = True
    record()
    print(json.dumps(summary, indent=2, default=str), flush=True)
finally:
    sub.close()
