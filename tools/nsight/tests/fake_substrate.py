# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A fake substrate for the core's tests: a real session broker (nsightbrokers.broker.Broker), on a
unix socket in a test clone, whose substrate runs each phase of a job as a plain process on this
host (no container, no GPU).

  Fake             the substrate (nsightbrokers.substrate), its kept builds a DirStore
  FakeBroker(...)  a Broker on a Fake, for the tests that drive it without a socket
  FakeSubstrate    a test's handle on one: serves <clone>/.nsight/fake.sock on a thread, records
                   the requests it gets, can stop and be switched to other behaviours
  install(base)    writes fake/integration.toml under <base>/integrations and returns that
                   root, which a test names in $NSIGHT_INTEGRATIONS: nsight-run then makes the client
                   of kind "fake" from the descriptor, as for any installed substrate

The broker runs a job as on every kind; the fake's phase runs the runtime's `build` or `run`
with its container paths as host directories (NSIGHT_RT_*), a run on a copy of each side's kept
build (as a container's overlay is). The job inherits this process's environment and is
isolated from nothing.

Behaviours the tests choose, as attributes of the Fake (broker.substrate; set them before the
request they are for): gpus_offered, prepare_s (a pin answers "preparing" for that long), pin_error
(every pin is refused with it), start_error (a phase never starts, for this reason),
time_limit_s, scratch_cap, max_in, max_out, builds.cap, tools_bin (a directory put first on
the job's PATH). The broker's budget (a nsightbrokers.budget.Budget) admits a job while what it
spent is under its cap.
"""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import nsight_jobs
from nsightbrokers import jobspec, server, store
from nsightbrokers.broker import Broker
from nsightbrokers.substrate import Pin, PhaseResult
from nsightbrokers.wire import BadRequest

KIND = "fake"
IMAGE = "registry.example/fake/cuda@sha256:" + "ab" * 32
CUDA_ARCH, CPU_ARCH = "90", "x86-64-v3"
DESCRIPTOR = ('name = "fake"\ndescription = "a fake substrate for the core tests"\n'
              '[broker]\nstate = "fake/sessions"\n'
              '[substrate]\nkind = "fake"\n')


def install(base):
    """The integrations root holding the fake's descriptor, under `base`."""
    root = Path(base) / "integrations"
    (root / "fake").mkdir(parents=True, exist_ok=True)
    (root / "fake" / "integration.toml").write_text(DESCRIPTOR)
    return root


def tree_bytes(directory):
    """Total size of the regular files under `directory`, symlinks not followed."""
    total = 0
    for dirpath, _, filenames in os.walk(directory):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.path.islink(path):
                total += os.path.getsize(path)
    return total


class Fake:
    kind = KIND
    pin_wait_s = 0.1

    def __init__(self, state_dir):
        self.state_dir = Path(state_dir).resolve()
        self.builds = store.DirStore(self.state_dir / "builds", 50 << 30)
        self.gpus_offered = ["gb10"]
        self.pin_error = None
        self.start_error = None
        self.prepare_s = 0.0
        self.time_limit_s = 60 * 60
        self.scratch_cap = 2 << 30
        self.max_in = 256 << 20
        self.max_out = 1 << 30
        self.poll_s = 0.05
        self.tools_bin = None
        self.running = {}  # handle -> its process

    def gpus(self):
        return list(self.gpus_offered)

    def describe(self):
        return {"gpus": list(self.gpus_offered),
                "max_time_min": int(self.time_limit_s // 60),
                "max_build_min": int(self.time_limit_s // 60)}

    def check_pin(self, gpu, reference, tools):
        if self.pin_error:
            raise BadRequest(self.pin_error)

    def prepare(self, gpu, reference, tools):
        time.sleep(self.prepare_s)
        return Pin(gpu=gpu, image=IMAGE, digest=IMAGE, reference=reference, tools=tools,
                   cuda_arch=CUDA_ARCH, cpu_arch=CPU_ARCH)

    def admit(self, job, pin):
        return {}

    def spec_facts(self, pin):
        return {"cpus": 4}

    def run_limit_s(self, request):
        return self.time_limit_s

    def job_facts(self, pin):
        return {"kind": KIND, "node": "fake-node", "image": pin.image}

    def cache_dir(self):
        path = self.state_dir / "cache" / "image"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def phase(self, phase):
        """Run the runtime's build or run with the phase's trees at their key paths (a copy
        of each for a run, as a run's overlay is) to its end, or stop it past the time limit,
        when its results outgrow scratch_cap, or when the broker stops."""
        out_dir = phase.results / phase.out
        builds = Path(tempfile.mkdtemp(prefix="fake-builds-", dir=self.state_dir))
        try:
            for key, path in phase.trees.items():
                if phase.name == "run":
                    shutil.copytree(path, builds / key, symlinks=True)
                else:
                    os.symlink(path, builds / key)
            tools = self.state_dir / "tools"
            tools.mkdir(exist_ok=True)
            if self.tools_bin and not (tools / "bin").exists():
                os.symlink(self.tools_bin, tools / "bin")
            env = dict(os.environ, NSIGHT_RT_SPEC=str(phase.spec), NSIGHT_RT_BUILDS=str(builds),
                       NSIGHT_RT_OUT=str(out_dir), NSIGHT_RT_CACHE=str(self.cache_dir()),
                       NSIGHT_RT_TOOLS=str(tools), NSIGHT_RT_CCACHE_BIN=str(self.state_dir / "ccache-bin"))
            if self.start_error:
                return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason=self.start_error)
            proc = subprocess.Popen(["bash", str(jobspec.RUNTIME_DIR / phase.name)], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            handle = "%s-%s" % (phase.job_id, phase.name)
            self.running[handle] = proc
            try:
                phase.started(handle)
                deadline = time.monotonic() + self.time_limit_s
                while True:
                    try:
                        rc = proc.wait(timeout=self.poll_s)
                        if rc == 0:
                            return PhaseResult()
                        return PhaseResult(cause=nsight_jobs.CAUSE_INFRA,
                                           reason="the %s phase failed (exit %s)"
                                           % (phase.name, rc))
                    except subprocess.TimeoutExpired:
                        pass
                    if phase.stopping.is_set():
                        cause, reason = (nsight_jobs.CAUSE_BROKER_STOPPING,
                                         "the broker stopped, and the job with it")
                    elif time.monotonic() >= deadline:
                        cause, reason = (nsight_jobs.CAUSE_TIME_LIMIT,
                                         "the job reached its time limit of %g min"
                                         % (self.time_limit_s / 60))
                    elif tree_bytes(out_dir) > self.scratch_cap:
                        cause, reason = (nsight_jobs.CAUSE_STOPPED_AT_LIMIT,
                                         "the job wrote more than %d bytes to its results; it "
                                         "was stopped" % self.scratch_cap)
                    else:
                        continue
                    self.kill(proc)
                    return PhaseResult(cause=cause, reason=reason)
            finally:
                self.kill(proc)
                self.running.pop(handle, None)
        finally:
            shutil.rmtree(builds, ignore_errors=True)

    @staticmethod
    def kill(proc):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    def cancel(self, handle):
        proc = self.running.get(handle)
        if proc is not None:
            self.kill(proc)
        return True

    def stuck_hint(self, handle):
        return "the operator stops it"

    def close(self):
        pass

    def unfinished_cost(self, record, cancelled):
        return 0.0

    def forget(self):
        return self.builds.clear()


def FakeBroker(session, clone, state_dir):
    """A Broker on a Fake, its environment record in state_dir naming IMAGE."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    env_record = state_dir / "environment.json"
    if not env_record.exists():
        env_record.write_text(json.dumps({"reference": IMAGE}))
    broker = Broker(Fake(state_dir), session, clone, state_dir, env_record)
    broker.settle()
    return broker


class FakeSubstrate:
    """A Broker on a Fake serving <clone>/.nsight/fake.sock on a thread of the test. `requests`
    lists what the broker was asked, in order. Call close() (or addCleanup it) at the end."""

    def __init__(self, base, clone, session="s1", pinned=True):
        self.clone = Path(clone)
        self.state = Path(base) / "fake-state"
        self.broker = FakeBroker(session, self.clone, self.state)
        self.fake = self.broker.substrate
        self.requests = []
        handle = self.broker.handle

        def recording(request):
            self.requests.append(request)
            return handle(request)
        self.broker.handle = recording
        self.sock = self.clone / ".nsight" / "fake.sock"
        self.server = self.thread = None
        self.start()
        if pinned:
            self.pin()

    def pin(self, gpu=None, timeout_s=10):
        """Pin the broker to `gpu` (the first offered) and wait until it is pinned."""
        gpu = gpu or self.fake.gpus_offered[0]
        deadline = time.monotonic() + timeout_s
        while self.broker.pin({"gpu": gpu})["state"] != "pinned":
            if time.monotonic() > deadline:
                raise AssertionError("the fake broker did not pin %s" % gpu)
            time.sleep(0.01)

    def start(self):
        self.server = server.bind(self.sock, self.broker, "test")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        """The broker stops answering; its socket file stays behind."""
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)

    def close(self):
        self.broker.close()
        if self.thread.is_alive():
            self.stop()

    def cache(self):
        return self.fake.cache_dir()

    def jobs_run(self):
        """The submit requests the broker took."""
        return [r for r in self.requests if r.get("op") == "submit"]
