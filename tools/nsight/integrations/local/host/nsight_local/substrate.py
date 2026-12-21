# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local substrate: a session's jobs run on this host's GPU, each phase a rootless podman
container with no network that sees only what is mounted, running the job runtime
(nsightbrokers/runtime):

  build  each tree to build, staged into the kept builds' directory and mounted at its key
         path; no GPU, no host mounts
  run    each side's kept build as an overlay (the job writes its own copy), the GPU, the
         operator's read-only host mounts

Both get the job's spec (read-only), its results directory, the session's compiler cache and
the tools bundle. podman.phase_command builds each `podman run` argv; agent text reaches the
job only through the spec, never as a podman argument. While a phase runs, a watchdog measures
its results, the compiler cache and (building) the kept builds against their caps, and the
container is removed past one, past its time limit, past the output podman may print, or when
the broker stops.

The pin pulls the environment image, checks that podman is rootless and applies a job's limits,
measures the image's /root, and runs the runtime's probe once per digest (the targets). Kept
builds, the compiler cache, logs and the probe's record are in the broker's state dir, outside
the agent's reach.
"""
import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import nsight_credential
import nsight_jobs
import nsight_safefs
from nsight_local import hostfacts, image
from nsight_local.cache import BuildCache
from nsight_local.podman_cli import Podman
from nsight_local.gpu import phase_command
from nsight_local.hostcheck import CDI_SPECS
from nsight_local.log import log
from nsight_local.podman import DEVICE, host_platform, runtime_mounts
from nsightbrokers import jobspec, store, trees
from nsightbrokers.substrate import Pin, PhaseResult, stopping_failure
from nsightbrokers.wire import BadRequest

TIME_LIMIT_MIN = 60  # a job's run phase, at most, in minutes
BUILD_LIMIT_MIN = 120  # a job's build phase, at most, in minutes
# How long one usage walk may take before the watchdog starts over.
POLL_BUDGET_S = 5.0
# What a probe records per digest.
PROBED = ("cuda_arch", "cpu_arch")
# What a build cache breach was, as the job's reason tells it.
CACHE_NOTES = {"bytes": "the build cache grew past its cap",
               "entries": "the build cache held too many entries",
               "deep": "the build cache was nested too deep",
               "late": "the build cache could not be measured in time"}


def job_cpus(cpus):
    """NSIGHT_JOB_CPUS for a job under the CPU limit `cpus` (None: the host's CPUs)."""
    if cpus is None:
        return os.cpu_count() or 1
    return max(1, int(cpus))


def remove_tree(path):
    """Remove a tree a job wrote; what cannot be removed is logged, never raised."""
    errors = nsight_safefs.remove_tree(path)
    if errors:
        log("could not remove %s: %s" % (path, "; ".join(errors[:5])))
    return not errors


def tail(path, limit=2000):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - limit))
            return f.read().decode(errors="replace").strip()
    except OSError:
        return ""


def trim(path, limit):
    """Keep only the last `limit` bytes of a log."""
    try:
        if os.lstat(path).st_size <= limit:
            return
        with open(path, "rb") as f:
            f.seek(-limit, os.SEEK_END)
            data = f.read(limit)
        with open(path, "wb") as f:
            f.write(data)
    except OSError:
        pass


def _size(path):
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


class Local:
    kind = "local"
    pin_wait_s = 0

    def __init__(self, session, clone, state_dir, *, nsight_home, podman="podman",
                 nvidia_smi="nvidia-smi", cdi_specs=CDI_SPECS, host_json, tools_root,
                 max_in=256 << 20, max_out=1 << 30, scratch_cap=2 << 30, cache_cap=10 << 30,
                 builds_cap=50 << 30, pids_limit=4096, memory=None, cpus=None, no_gpu=False):
        self.session = session
        self.clone = Path(clone).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.nsight_home = Path(nsight_home)
        self.podman = Podman(podman, session)
        self.nvidia_smi, self.cdi_specs = nvidia_smi, tuple(cdi_specs)
        self.host_json, self.tools_root = Path(host_json), Path(tools_root)
        self.max_in, self.max_out = max_in, max_out
        self.scratch_cap = scratch_cap
        self.log_cap = 1 << 20  # podman's own output, per job
        self.pids_limit, self.memory, self.cpus, self.no_gpu = pids_limit, memory, cpus, no_gpu
        self.time_limit_s = TIME_LIMIT_MIN * 60
        self.build_limit_s = BUILD_LIMIT_MIN * 60
        self.poll_s = 1.0
        self._rootless = self._limits_ok = False
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self.running = {}  # container name -> its `podman run` process
        for sub in ("jobs", "scratch"):
            (self.state_dir / sub).mkdir(parents=True, exist_ok=True)  # nsight-lint: ok state_dir is the host's
        self.cache = BuildCache(self.state_dir / "cache", cache_cap, 1000000)
        self.builds = store.DirStore(self.state_dir / "builds", builds_cap)

    # -- the host and the pin -----------------------------------------------------

    def check_host(self):
        if not self.no_gpu:
            hostfacts.check_host(self.nvidia_smi, self.cdi_specs)

    def gpus(self):
        self.check_host()
        names = hostfacts.gpu_names(self.nvidia_smi)
        return None if not names and self.no_gpu else names

    def describe(self):
        self.check_host()
        return {"gpus": hostfacts.gpu_names(self.nvidia_smi),
                "max_time_min": TIME_LIMIT_MIN, "max_build_min": BUILD_LIMIT_MIN,
                "memory": self.memory, "cpus": self.cpus}

    def tools_dir(self, key):
        """The tools bundle `key` for this machine, as a host path."""
        return str(jobspec.tools_bundle(self.tools_root, key, host_platform().split("/")[-1],
                                        self.session))

    def data_mounts(self):
        return hostfacts.data_mounts(self.host_json, self.session, self.clone, self.nsight_home)

    def check_rootless(self):
        """Asked once; a yes is kept."""
        if not self._rootless:
            image.check_rootless(self.podman)
            self._rootless = True

    def check_limits(self, image_ref):
        """Asked once; a yes is kept."""
        if not self._limits_ok:
            image.check_limits(self.podman, image_ref, memory=self.memory,
                               pids_limit=self.pids_limit, cpus=self.cpus)
            self._limits_ok = True

    def check_pin(self, gpu, reference, tools):
        self.tools_dir(tools)
        self.data_mounts()  # refuses one podman cannot take, before anything is pulled
        self.check_rootless()

    def prepare(self, gpu, reference, tools):
        pulled, digest = image.pull(self.podman, reference)
        self.check_limits(pulled)
        home_kib = image.home_usage(self.podman, pulled)
        targets = self.probe(pulled, digest, self.tools_dir(tools), home_kib)
        return Pin(gpu=gpu, image=pulled, digest=digest, reference=reference, tools=tools,
                   cuda_arch=targets.get("cuda_arch", ""), cpu_arch=targets.get("cpu_arch", ""),
                   extra={"home_kib": home_kib})

    def probe(self, image_ref, digest, tools, home_kib):
        """The runtime's probe of an image with the tools bundle at `tools`, once per digest
        and bundle (probed.json, keyed "<digest> <tools>"): what every job needs is there,
        and on a GPU host a kernel is built, run and profiled. Returns the targets it found
        ({"cuda_arch", "cpu_arch"}, "" when unknown); refuses (BadRequest) when a check failed,
        with its log in state_dir/probe.log."""
        probed_path = self.state_dir / "probed.json"
        try:
            probed = json.loads(probed_path.read_text())
            if not isinstance(probed, dict):
                probed = {}
        except (OSError, ValueError):
            probed = {}
        cached = probed.get("%s %s" % (digest, tools))
        if isinstance(cached, dict):
            return dict({"cuda_arch": "", "cpu_arch": ""},
                        **{k: cached[k] for k in PROBED if k in cached})
        name = self.podman.name("probe")
        scratch = self.state_dir / "scratch" / "probe"
        log_path = self.state_dir / "probe.log"
        remove_tree(scratch)
        res, spec = scratch / "res", scratch / "spec"
        res.mkdir(parents=True)
        jobspec.write_spec(spec, job="probe")
        if not self.no_gpu:
            (spec / "gpu").write_text("1")
        open(log_path, "wb").close()  # this probe's output only: the cap is per run
        cache = self.cache.ensure(image_ref, self.note_event)
        cmd = phase_command(
            podman=self.podman.binary, name=name, image=image_ref,
            device=None if self.no_gpu else DEVICE,
            mounts=runtime_mounts(res, spec, tools, cache), pids_limit=self.pids_limit,
            memory=self.memory, cpus=self.cpus, timeout_s=self.time_limit_s, home_kib=home_kib,
            entry="probe")
        rc, cause, reason, gone, cache_why = self.run_container(
            cmd, name, log_path, self.watched(res, cache), self.time_limit_s, self.closing)
        podman_said = tail(log_path)  # before the probe's own log is added
        targets = {}
        if gone and cache_why:
            self.cache.reset(cache, reason or CACHE_NOTES[cache_why], self.note_event)
        ran = False
        if gone:
            results = jobspec.Results(res, "", "probe")
            text = results.read("log", self.log_cap)
            ran = text is not None
            if text:
                with open(log_path, "a") as f:
                    f.write(text)
            targets.update(results.targets())
            remove_tree(scratch)
        trim(log_path, self.log_cap)
        if not gone or reason or rc is None or not ran:
            raise BadRequest("the probe of %s did not run (%s); nothing is pinned; its log: %s"
                             % (image_ref, reason or "podman: %s" % (
                                 podman_said or "it printed nothing"), log_path))
        if rc != 0:
            raise BadRequest("the probe of %s failed (exit %s); nothing is pinned. The image "
                             "needs the CUDA toolkit, bash, tar and timeout; its log: %s"
                             % (image_ref, rc, log_path))
        probed["%s %s" % (digest, tools)] = targets
        nsight_credential.write_atomic(probed_path, json.dumps(probed), 0o600)
        return targets

    def note_event(self, event):
        log(json.dumps(event, sort_keys=True))

    # -- a job ----------------------------------------------------------------------

    def admit(self, job, pin):
        self.check_rootless()  # a broker restarted against a rootful podman (asked once)
        self.check_limits(pin.image)  # and against a host that stopped delegating cgroups
        return {"tools": self.tools_dir(pin.tools),
                "mounts": self.data_mounts() if job["argv"] else []}

    def spec_facts(self, pin):
        return {"cpus": job_cpus(self.cpus),
                "ccache_maxsize": "%dM" % max(1, (self.cache.cap // 2) >> 20)}

    def run_limit_s(self, request):
        asked = request.get("time_min")
        return min(self.time_limit_s, asked * 60) if asked else self.time_limit_s

    def job_facts(self, pin):
        return {"kind": "local", "gpu": pin.gpu, "node": socket.gethostname(),
                "image": pin.image}

    def watched(self, res, cache, building=None):
        """What the watchdog measures while a phase runs: (root, cap, entries, what, the
        compiler cache's)."""
        roots = [(res, self.scratch_cap, trees.MAX_ENTRIES, "its results", False),
                 (cache, self.cache.cap, self.cache.max_entries, "the build cache", True)]
        if building is not None:
            roots.append((building, self.builds.cap, store.MAX_ENTRIES, "its builds", False))
        return roots

    def phase(self, phase):
        """Run one phase's container to its end."""
        try:
            cache = self.cache.ensure(phase.pin.image, phase.audit, POLL_BUDGET_S)
        except (BadRequest, ValueError) as e:
            return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason=str(e))
        res_out = phase.results / phase.out
        mounts = runtime_mounts(res_out, phase.spec, phase.context["tools"], cache)
        if phase.name == "build":
            mounts = [(str(b), "%s/%s" % (jobspec.BUILDS, k), "rw")
                      for k, b in sorted(phase.trees.items())] + mounts
            watched = self.watched(phase.results, cache, self.builds.building_root)
            limit, device = self.build_limit_s, None
        else:
            mounts = [(str(p), "%s/%s" % (jobspec.BUILDS, k), "O")
                      for k, p in sorted(phase.trees.items())] + mounts
            mounts += [(h, c, "ro") for h, c in phase.context["mounts"]]
            watched = self.watched(phase.results, cache)
            limit = self.run_limit_s(phase.request)
            device = None if self.no_gpu else DEVICE
        name = self.podman.name(phase.job_id)
        log_path = self.state_dir / "jobs" / ("%s.log" % phase.job_id)
        cmd = phase_command(podman=self.podman.binary, name=name, image=phase.pin.image,
                            device=device, mounts=mounts, pids_limit=self.pids_limit,
                            memory=self.memory, cpus=self.cpus, timeout_s=limit,
                            home_kib=phase.pin.extra.get("home_kib", 0), entry=phase.name)
        phase.audit({"event": "start", "phase": phase.name, "container": name,
                     "argv_sha256": hashlib.sha256(json.dumps(cmd).encode()).hexdigest()})
        started = time.monotonic()
        try:
            rc, cause, reason, gone, cache_why = self.run_container(
                cmd, name, log_path, watched, limit, phase.stopping, phase.started)
        finally:
            trim(log_path, self.log_cap)
        if cause == nsight_jobs.CAUSE_TIME_LIMIT:
            reason = "the job's %s phase%s" % (phase.name, reason[len("the job"):])
        if gone and cache_why:
            note = CACHE_NOTES[cache_why]
            if self.cache.reset(cache, reason or note, phase.audit):
                note += " and could not be reset; the operator removes %s" % cache
            else:
                note += " and was reset"
            if reason:
                reason += "; " + note
            else:
                log("%s: %s" % (phase.job_id, note))
        if gone and cause is None and rc != 0:
            if time.monotonic() - started >= limit:
                cause = nsight_jobs.CAUSE_TIME_LIMIT
                reason = "the job's %s phase reached its time limit of %g min" % (
                    phase.name, limit / 60)
            else:
                cause = nsight_jobs.CAUSE_INFRA
                reason = "the %s phase's container failed (podman exit %s): %s" % (
                    phase.name, rc, tail(log_path) or "podman printed nothing")
        if not gone:
            cause = cause or nsight_jobs.CAUSE_INFRA
            reason = ("%s; the container %s could not be removed, so its files stay until the "
                      "broker removes it" % (reason or "it was stopped", name))
        return PhaseResult(cause=cause, reason=reason, left=not gone)

    def run_container(self, cmd, name, log_path, watched, time_limit_s, stopping,
                      started=None):
        """Run `podman run` to its end, or kill and remove the container past the time limit,
        when podman's output passes log_cap, on a usage breach of a tree in `watched` (see
        watched(); measured on another thread, so a slow walk never delays these checks), or
        when `stopping` is set. `started(name)` is told before the container starts. Returns
        (podman's exit code, the cause it was stopped for or None, why, whether the container
        is verified gone, the compiler cache's breach as a CACHE_NOTES key or None)."""
        breach, stop = [], threading.Event()
        if started is not None:
            try:
                started(name)
            except Exception:
                return None, nsight_jobs.CAUSE_BROKER_STOPPING, stopping_failure().reason, True, None
        with self.lock:
            if stopping.is_set():
                return None, nsight_jobs.CAUSE_BROKER_STOPPING, stopping_failure().reason, True, None
            with open(log_path, "ab") as out:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            self.running[name] = proc
        threading.Thread(target=self.watch, args=(watched, stop, breach), daemon=True).start()
        try:
            deadline = time.monotonic() + time_limit_s
            while True:
                try:
                    rc = proc.wait(timeout=self.poll_s)
                except subprocess.TimeoutExpired:
                    rc = None
                # One snapshot: the watcher may append between two reads of `breach`, and
                # a breach reported without its cache kind would skip the cache reset.
                seen = list(breach)
                cache_why = next((kind for _, kind in seen if kind), None)
                if stopping.is_set():
                    cause, reason = nsight_jobs.CAUSE_BROKER_STOPPING, stopping_failure().reason
                elif rc is not None:
                    # podman returned; its container may not have (a client killed on its
                    # own): it is gone only once podman says so. A cache breach seen as it
                    # ended still counts.
                    return rc, None, None, self.podman.verify_gone(name), cache_why
                elif time.monotonic() >= deadline:
                    cause = nsight_jobs.CAUSE_TIME_LIMIT
                    reason = "the job reached its time limit of %g min" % (time_limit_s / 60)
                elif _size(log_path) > self.log_cap:
                    cause = nsight_jobs.CAUSE_STOPPED_AT_LIMIT
                    reason = ("the job printed more than %d bytes to the container's output, "
                              "the most a local job may; it was stopped" % self.log_cap)
                elif seen:
                    cause, reason = nsight_jobs.CAUSE_STOPPED_AT_LIMIT, seen[0][0]
                else:
                    continue
                return proc.returncode, cause, reason, self.podman.kill(proc, name), cache_why
        except BaseException:
            self.podman.kill(proc, name)  # never leave a container writing a scratch dir being removed
            raise
        finally:
            stop.set()
            with self.lock:
                self.running.pop(name, None)

    def watch(self, watched, stop, breach):
        """The usage watchdog of one run: every poll it measures each tree in `watched` and
        appends (reason, the compiler cache's breach kind or None) to `breach` on the first
        breach."""
        late = {}
        while not stop.wait(self.poll_s):
            try:
                for root, cap, entries, what, is_cache in watched:
                    used, _, problem = nsight_safefs.tree_usage(
                        root, entries, deadline=time.monotonic() + POLL_BUDGET_S)
                    kind = None
                    if problem == nsight_safefs.INCOMPLETE:
                        late[what] = late.get(what, 0) + 1
                        if late[what] < 2:
                            continue
                        why, kind = ("the broker could not measure the job's use of %s in "
                                     "time; it was stopped" % what), "late"
                    elif problem:
                        late[what] = 0
                        why = "the job made %s in %s; it was stopped" % (problem, what)
                        kind = "deep" if "deeper" in problem else "entries"
                    elif used > cap:
                        why = ("the job wrote more than %d bytes to %s, the most a local job "
                               "may; it was stopped" % (cap, what))
                        kind = "bytes"
                    else:
                        late[what] = 0
                        continue
                    breach.append((why, kind if is_cache else None))
                    return
            except Exception as e:
                breach.append(("the broker could not measure the job's disk use: %s" % e, None))
                return

    # -- stopping -------------------------------------------------------------------

    def cancel(self, handle):
        """Remove a container by name (a job's own: a podman timeout bounds it anyway); True
        once it is gone."""
        with self.lock:
            proc = self.running.get(handle)
        if proc is not None:
            return self.podman.kill(proc, handle)
        return self.podman.remove(handle)

    def stuck_hint(self, handle):
        return "the operator removes it (podman rm -f %s) or restarts the broker" % handle

    def close(self):
        """Stop every container that runs (a job's phase, a pin's probe); cancel then finds
        them gone."""
        self.closing.set()
        with self.lock:
            running = list(self.running.items())
            self.running.clear()
        for name, proc in running:
            self.podman.kill(proc, name)

    def forget(self):
        """Nothing beyond the state dir, which the session helper removes."""
        return []
