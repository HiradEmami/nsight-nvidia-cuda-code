# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What this machine needs for local jobs, checked in the order `nsight configure local` walks
them: Linux with an NVIDIA GPU and driver, rootless podman, the NVIDIA Container Toolkit, a CDI
spec for the running driver that podman reads, the driver's GPU counter setting, and one job end
to end. The local status and the broker's refusals read the same checks.

Each check reads the machine fresh and changes nothing. A failed check carries the commands
that fix it; the operator runs them (each needs root, and Nsight AI Agent never runs one).
"""
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import nsight_podman
from nsightbrokers import jobspec
from nsight_local.gpu import GpuSetupError, phase_command
from nsight_local.podman import DEVICE, home_size_command, runtime_mounts

# Where podman finds a CDI spec for the GPU. The toolkit's refresh service writes
# REFRESH_SPEC at boot and after every driver or toolkit change.
CDI_SPECS = ("/etc/cdi/nvidia.json", "/etc/cdi/nvidia.yaml", "/var/run/cdi/nvidia.json",
             "/var/run/cdi/nvidia.yaml")
REFRESH_SPEC = "/var/run/cdi/nvidia.yaml"
REFRESH_UNITS = ("nvidia-cdi-refresh.service", "nvidia-cdi-refresh.path")
UNIT_DIRS = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
NVIDIA_PARAMS = "/proc/driver/nvidia/params"
TOOLKIT_GUIDE = ("https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/"
                 "install-guide.html")
COUNTERS_CONF = "/etc/modprobe.d/nvidia-profiling.conf"
# The image the end-to-end job runs when none is named.
JOB_IMAGE = "nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04"
JOB_TIMEOUT_S = 600
JOB_PIDS = 4096
JOB_MEMORY = "8g"
CMD_TIMEOUT_S = 30
CMD = "$ "
# Jetson's libcuda.so.1.1 names a library version, not a driver release. Only
# driver-branch-shaped suffixes (580.142, 595.58.03, ...) support this comparison.
_SPEC_DRIVER = re.compile(rb"libcuda\.so\.([1-9]\d{2,}(?:\.\d+)+)(?![\d.])")
_SPEC_VERSION = re.compile(rb'"?cdiVersion"?\s*:\s*["\']?(\d+)\.(\d+)\.(\d+)')
# The newest CDI spec version podman reads, by podman major version. A newer spec is rejected
# whole: its devices are "unresolvable" and every GPU job fails to start. Container toolkit
# 1.19.0 writes 0.5.0 and 1.20 writes 0.7.0, which podman 5.2 reads. Majors not listed are not
# judged.
PODMAN_CDI = {4: (0, 6, 0)}
PODMAN_READS_0_7 = "5.2"
# The toolkit's spec generation option for runtimes that cannot read 0.7.0: it leaves out
# additionalGids and writes an older spec version. The refresh service reads it from REFRESH_ENV.
OLDER_SPEC_FLAG = "no-additional-gids-for-device-nodes"
REFRESH_ENV = "/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env"


@dataclass(frozen=True)
class Check:
    name: str
    state: str          # ok; warn: works, with less; unset: not set up yet; fail: set up and
                        # wrong; unavailable: not on this machine
    summary: str
    fix: tuple = ()     # lines for the operator, in order: a command to run starts with CMD;
                        # the others say what the commands do and when they take effect


def _run(argv, timeout=CMD_TIMEOUT_S):
    """(returncode, stdout, stderr), or None when it cannot run."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.returncode, p.stdout, p.stderr


def local_gpus(nvidia_smi):
    """This host's GPUs as `nvidia-smi -L` lists them, or [] (no driver, no GPU)."""
    r = _run([nvidia_smi, "-L"])
    if r is None or r[0] != 0:
        return []
    return [line.strip() for line in r[1].splitlines() if line.strip()]


def driver_version(nvidia_smi):
    """The running driver's version (580.142), or None."""
    r = _run([nvidia_smi, "--query-gpu=driver_version", "--format=csv,noheader"])
    if r is None or r[0] != 0:
        return None
    lines = r[1].split()
    return lines[0] if lines else None


def spec_driver(path):
    """A driver-stamped libcuda version in a CDI spec, or None for other library names."""
    try:
        m = _SPEC_DRIVER.search(Path(path).read_bytes())
    except OSError:
        return None
    return m.group(1).decode() if m else None


def spec_version(path):
    """A CDI spec's cdiVersion as (major, minor, patch), or None when it names none."""
    try:
        m = _SPEC_VERSION.search(Path(path).read_bytes())
    except OSError:
        return None
    return tuple(int(g) for g in m.groups()) if m else None


def podman_version(podman="podman"):
    r = _run([podman, "--version"])
    return nsight_podman.parse_version(r[1]) if r and r[0] == 0 else None


def refresh_available(unit_dirs=UNIT_DIRS):
    return all(any(os.path.isfile(os.path.join(d, u)) for d in unit_dirs) for u in REFRESH_UNITS)


def counters_restricted(params=NVIDIA_PARAMS):
    """True when the driver lets only admins read GPU counters, False when it lets every user,
    None when this host does not say."""
    try:
        text = Path(params).read_text()
    except OSError:
        return None
    m = re.search(r"^RmProfilingAdminOnly:\s*(\d+)", text, re.M)
    return None if m is None else m.group(1) != "0"


def spec_fix(stale=None, unit_dirs=UNIT_DIRS):
    """The commands that give podman a CDI spec for the running driver. stale: the spec
    generated for another driver, when there is one."""
    if refresh_available(unit_dirs):
        if stale == REFRESH_SPEC:
            return (CMD + "sudo systemctl restart nvidia-cdi-refresh.service",)
        return (((CMD + "sudo rm %s" % stale,) if stale else ())
                + (CMD + "sudo systemctl enable --now " + " ".join(REFRESH_UNITS),
                   "The toolkit's refresh service writes %s now, at every boot and after every "
                   "driver update." % REFRESH_SPEC))
    out = stale or "/etc/cdi/nvidia.yaml"
    return (CMD + "sudo nvidia-ctk cdi generate --output=%s" % out,
            "Run it again after every driver update (a toolkit of 1.18 or newer does this "
            "itself: its nvidia-cdi-refresh service).")


def older_spec_fix(path, unit_dirs=UNIT_DIRS):
    """The commands that replace the CDI spec at path with one of an older spec version
    (OLDER_SPEC_FLAG), for podman that cannot read the toolkit's default."""
    if refresh_available(unit_dirs):
        return (CMD + "echo NVIDIA_CTK_CDI_GENERATE_FEATURE_FLAGS=%s | sudo tee -a %s"
                % (OLDER_SPEC_FLAG, REFRESH_ENV),) + spec_fix(path, unit_dirs)
    return (CMD + "sudo nvidia-ctk cdi generate --feature-flag %s --output=%s"
            % (OLDER_SPEC_FLAG, path),
            "Run it again, with the same flag, after every driver update.")


COUNTERS_FIX = (
    "This lets every user on this host read the GPU's performance counters:",
    CMD + "echo 'options nvidia NVreg_RestrictProfilingToAdminUsers=0' | sudo tee %s"
    % COUNTERS_CONF,
    "It takes effect when the driver loads again: reboot, or stop what holds the GPU (nvidia-smi "
    "lists it; a desktop session counts) and reload the nvidia modules. When the initramfs loads "
    "the driver, run `sudo update-initramfs -u` before rebooting.",
)


# -- the checks -------------------------------------------------------------------------

def check_gpu(nvidia_smi="nvidia-smi", system=None):
    system = system or os.uname().sysname
    if system != "Linux":
        return Check("GPU", "unavailable",
                     "local jobs need a Linux host with an NVIDIA GPU, and this host runs %s"
                     % system)
    gpus = local_gpus(nvidia_smi)
    if not gpus:
        return Check("GPU", "unavailable", "no GPU on this host (nvidia-smi -L lists none); "
                     "local jobs need an NVIDIA GPU and its driver")
    driver = driver_version(nvidia_smi) or "version unknown"
    models = sorted({_model(g) for g in gpus})
    return Check("GPU", "ok", "driver %s, %d GPU%s: %s" % (
        driver, len(gpus), "" if len(gpus) == 1 else "s", ", ".join(models)))


def _model(line):
    """'GPU 0: NVIDIA GB10 (UUID: ...)' -> 'NVIDIA GB10'."""
    return re.sub(r"\s*\(UUID:.*$", "", re.sub(r"^GPU \d+:\s*", "", line)).strip()


def check_podman(podman="podman"):
    r = _run([podman, "info", "--format", "{{.Host.Security.Rootless}}"])
    if r is None:
        return Check("podman", "unset", "podman is not installed", (CMD + "make deps",))
    if r[0] != 0:
        return Check("podman", "fail", "podman does not answer (%s)"
                     % ((r[2].strip().splitlines() or ["exit %d" % r[0]])[-1][:200]))
    if r[1].strip() != "true":
        return Check("podman", "fail", "podman runs rootful; local jobs need rootless podman, "
                     "so a job's root is your uid, not root")
    version = _run([podman, "--version"])
    said = version[1].strip() if version else "podman"
    too_old = nsight_podman.problem(said)
    if too_old:
        return Check("podman", "fail", too_old)
    return Check("podman", "ok", "rootless, " + said)


def check_toolkit(nvidia_ctk="nvidia-ctk"):
    if not shutil.which(nvidia_ctk):
        return Check("container toolkit", "unset", "nvidia-ctk is not installed: podman gives "
                     "a container the GPU through the NVIDIA Container Toolkit",
                     ("Install it: " + TOOLKIT_GUIDE,))
    r = _run([nvidia_ctk, "--version"])
    line = (r[1].strip().splitlines() or [""])[0] if r and r[0] == 0 else ""
    return Check("container toolkit", "ok", line.replace("NVIDIA Container Toolkit CLI ", "")
                 or "nvidia-ctk")


def _version(v):
    return ".".join(map(str, v))


def check_spec(driver, cdi_specs=CDI_SPECS, unit_dirs=UNIT_DIRS, podman="podman"):
    """A CDI spec podman reads, generated for the running driver. A spec for another driver
    mounts libraries that are gone, and one newer than this podman reads (PODMAN_CDI) is
    rejected: either way every GPU job fails to start."""
    present = [p for p in cdi_specs if os.path.exists(p)]
    if not present:
        return Check("GPU spec", "unset", "no CDI spec for the GPU (%s), so podman cannot give "
                     "a job the GPU" % ", ".join(cdi_specs), spec_fix(None, unit_dirs))
    for path in present:
        made_for = spec_driver(path)
        if driver and made_for and made_for != driver:
            return Check("GPU spec", "fail", "%s was generated for driver %s and the driver is "
                         "%s, so GPU jobs cannot start" % (path, made_for, driver),
                         spec_fix(path, unit_dirs))
    newest = max(filter(None, map(spec_version, present)), default=None)
    if newest and newest > min(PODMAN_CDI.values()):
        found = podman_version(podman)
        reads = PODMAN_CDI.get(found[0]) if found else None
        if reads and newest > reads:
            path = next(p for p in present if spec_version(p) == newest)
            return Check("GPU spec", "fail", "%s is CDI spec version %s and podman %s reads up "
                         "to %s, so GPU jobs cannot start (podman says \"unresolvable CDI "
                         "devices\")" % (path, _version(newest), _version(found), _version(reads)),
                         older_spec_fix(path, unit_dirs)
                         + ("Or install podman %s or newer, which reads spec version %s, and "
                            "keep this spec." % (PODMAN_READS_0_7, _version(newest)),))
    return Check("GPU spec", "ok", ", ".join(present))


def check_counters(params=NVIDIA_PARAMS):
    restricted = counters_restricted(params)
    if restricted is None:
        return Check("GPU counters", "ok", "this driver does not report its setting; the "
                     "end-to-end job checks it")
    if restricted:
        return Check("GPU counters", "warn", "the driver lets only admins read GPU counters "
                     "(RmProfilingAdminOnly: 1), so ncu in a job collects nothing; builds, "
                     "runs, benchmarks and nsys work", COUNTERS_FIX)
    return Check("GPU counters", "ok", "every user may read them (RmProfilingAdminOnly: 0)")


def host_checks(nvidia_smi="nvidia-smi", podman="podman", nvidia_ctk="nvidia-ctk",
                cdi_specs=CDI_SPECS, params=NVIDIA_PARAMS, unit_dirs=UNIT_DIRS, system=None):
    """Every check but the job's, in order. One that is unset or fails ends the list: the
    next ones depend on it."""
    gpu = check_gpu(nvidia_smi, system)
    if gpu.state != "ok":
        return [gpu]
    checks = [gpu]
    for check in (lambda: check_podman(podman), lambda: check_toolkit(nvidia_ctk),
                  lambda: check_spec(driver_version(nvidia_smi), cdi_specs, unit_dirs, podman),
                  lambda: check_counters(params)):
        checks.append(check())
        if checks[-1].state in ("unset", "fail"):
            break
    return checks


def unavailable_reason(nvidia_smi, cdi_specs, system=None, podman="podman"):
    """Why this host cannot run local jobs (no Linux, no GPU, no CDI spec for the running
    driver that podman reads), or None when it can. The broker refuses with this text, and the
    session starter does not start it."""
    gpu = check_gpu(nvidia_smi, system)
    if gpu.state != "ok":
        return gpu.summary + "; this session's jobs run on another substrate"
    spec = check_spec(driver_version(nvidia_smi), cdi_specs, podman=podman)
    if spec.state != "ok":
        return spec.summary + "; the operator runs `nsight configure local`"
    return None


# -- the end-to-end job -------------------------------------------------------------------

def counters_answer(text):
    """(True, "") when the probe's ncu collected a counter; else (False, why): one printable
    line the container wrote, cut."""
    text = (text or "").strip()
    if text == "yes":
        return True, ""
    line = "".join(c for c in " ".join(text.split()) if c.isprintable())
    return False, line[:300] or "ncu collected no counters"


def check_job(tools, image=JOB_IMAGE, podman="podman", say=print):
    """Run the pin's probe in a container started as the broker starts a job's (rootless, no
    network, the GPU): a kernel built, run, captured by nsys, and one ncu counter collected.
    tools: this machine's tools bundle (its bin/ holds nsys and ncu). Returns the job's
    Check, followed by the GPU counters' Check when the job ran."""
    if tools is None or not (Path(tools) / "bin").is_dir():
        return [Check("end-to-end job", "unset", "the tools bundle is not built",
                      (CMD + "make build",))]
    exists = _run([podman, "image", "exists", image])
    if exists is None or exists[0] != 0:
        say("  pulling %s ..." % image)
        pulled = _run([podman, "pull", "-q", image], timeout=JOB_TIMEOUT_S)
        if pulled is None or pulled[0] != 0:
            return [Check("end-to-end job", "fail", "podman cannot pull %s (%s)" % (
                image, (pulled[2].strip().splitlines() or ["?"])[-1][:200] if pulled
                else "podman did not run"), (CMD + "nsight configure local --image <reference>",))]
    name = "nsight-local-check-%d" % os.getpid()
    home = _run(home_size_command(podman=podman, name=name + "-home", image=image))
    try:
        home_kib = int(home[1].split()[0]) if home and home[0] == 0 else 0
    except (IndexError, ValueError):
        home_kib = 0
    say("  running a GPU job in %s ..." % image)
    with tempfile.TemporaryDirectory(prefix="nsight-local-check-") as tmp:
        res, spec, cache = Path(tmp, "res"), Path(tmp, "spec"), Path(tmp, "cache")
        res.mkdir()
        cache.mkdir()
        jobspec.write_spec(spec, job="probe")
        (spec / "gpu").write_text("1")
        mounts = runtime_mounts(res, spec, str(tools), str(cache))
        try:
            cmd = phase_command(podman=podman, name=name, image=image, device=DEVICE, mounts=mounts,
                                pids_limit=JOB_PIDS, memory=JOB_MEMORY, timeout_s=JOB_TIMEOUT_S,
                                home_kib=home_kib, entry="probe")
        except GpuSetupError as e:
            return [Check("end-to-end job", "unset", str(e), (CMD + "sudo apt-get install crun",))]
        ran = _run(cmd, timeout=JOB_TIMEOUT_S + 60)
        results = jobspec.Results(res, "", "probe")
        log = results.read("log", 1 << 20)
        if ran is None or log is None:
            said = (ran[2].strip().splitlines() or ["it printed nothing"])[-1][:300] if ran \
                else "podman did not run"
            return [Check("end-to-end job", "fail", "the job's container did not start: " + said,
                          busy_fix(said))]
        if ran[0] != 0:
            last = [l for l in log.splitlines() if l.strip()][-3:]
            return [Check("end-to-end job", "fail", "the job failed (exit %d): %s"
                          % (ran[0], " | ".join(last)[:300]), busy_fix(log))]
        ok, why = counters_answer(results.read("counters"))
    job = Check("end-to-end job", "ok", "built, ran and profiled a kernel (nsys%s)"
                % (", ncu" if ok else ""))
    if ok:
        return [job, Check("GPU counters", "ok", "ncu read them in the job")]
    return [job, Check("GPU counters", "warn", "ncu in the job read none: " + why,
                       busy_fix(why) or (COUNTERS_FIX if "ERR_NVGPUCTRPERM" in why else ()))]


def busy_fix(text):
    """The fix for a GPU the driver still holds for a profiler that is gone."""
    if "HARDWARE_BUSY" in (text or ""):
        return ("The driver holds the GPU's counters for a profiler that is gone. Stop what holds "
                "the GPU and reload the nvidia modules, or reboot.",)
    return ()
