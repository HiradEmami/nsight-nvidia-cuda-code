# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Modal substrate: a session's jobs run in Modal Sandboxes, each phase in one Sandbox with no
network, billed per second to the operator's Modal workspace. The transport (sdk.ModalSdk)
holds the operator's token; nothing here sees it.

  build  a CPU Sandbox (build_size) on the kept image that holds the most of the job's builds,
         or on the environment image, with the session's compiler cache on a Volume: the trees
         to build are unpacked into it and the runtime's compile places and builds them. When
         every build succeeded its filesystem is kept as an image holding them
         (store.ImageStore, at most MAX_IMAGE_KEYS builds an image, KEPT_IMAGES images).
  run    a GPU Sandbox (run_size) on the image that holds every side's build: wrapper.RUN runs
         the runtime's run and leaves the results as one tar, copied back once its size is
         known to fit.

The pin builds the environment image on Modal and unpacks the tools bundle into it in a CPU
Sandbox, once per environment image and bundle while the broker runs; the GPU's targets are
the table's (sdk.CUDA_ARCH, sdk.CPU_ARCH). Kept images expire on Modal after
sdk.SNAPSHOT_TTL_S: a kept image found gone is BuildGone, the pinned image found gone PinGone.

Every Sandbox is priced from the seconds it lived at what it was made with (sandbox_cost): a
phase reports its own cost, the pin's Sandbox is charged as it ends (never declined), and a
Sandbox that would not stop is priced to its own timeout, as Modal bills it until then. A
phase's handle names its Sandbox, the phase, the GPU and when it started, so a restarted
broker charges what a dead broker's Sandbox cost (unfinished_cost): until it was cancelled, or
to its own timeout when the cancel failed.
"""
import os
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import nsight_jobs
from nsight_modal import sdk, wrapper
from nsight_modal.sdk import ImageGone, ModalError, NeverStarted, Stopped
from nsightbrokers import jobspec, store, trees
from nsightbrokers.request import recorded_mounts
from nsightbrokers.substrate import BuildGone, PhaseFailed, PhaseResult, Pin, PinGone
from nsightbrokers.substrate import stopping_failure
from nsightbrokers.wire import BadRequest

PLATFORM = "linux/amd64"  # Modal runs x86 only
# The most builds one image holds: an image compiled on another holds its builds too, so this
# also bounds how many compilations deep an image is.
MAX_IMAGE_KEYS = 8
# How many images of builds a session keeps on Modal.
KEPT_IMAGES = int(os.environ.get("NSIGHT_MODAL_KEPT_IMAGES", 8))
# In the state dir once a build has run: the session has a compiler cache Volume on Modal.
VOLUME_MARKER = "cache-volume"
# How long one compilation may run.
COMPILE_WAIT_S = 7500
# How long a job with no time_min runs at most (a Sandbox could live a day: an hour is what a
# job needs and a runaway job costs).
DEFAULT_TIME_MIN = int(os.environ.get("NSIGHT_MODAL_DEFAULT_TIME_MIN", 60))
# What a job's command may take beyond its time limit: copying its input in, unpacking it, and
# the result's tar. Modal starts a Sandbox without a queue.
SETUP_ALLOWANCE_S = 120
# How long a cancel waits for Modal to answer.
CANCEL_WAIT_S = 10


def build_size():
    """(cores, MiB) of a build Sandbox: Modal's default 0.125 core and 128 MiB is too small for
    a compiler."""
    return (int(os.environ.get("NSIGHT_MODAL_BUILD_CPUS", 8)),
            int(os.environ.get("NSIGHT_MODAL_BUILD_MEM_MB", 16384)))


def run_size():
    """(cores, MiB) of a run Sandbox."""
    return (int(os.environ.get("NSIGHT_MODAL_RUN_CPUS", 4)),
            int(os.environ.get("NSIGHT_MODAL_RUN_MEM_MB", 16384)))


def sandbox_cost(seconds, cpus, mem_mb, gpu_usd_per_s):
    """The USD a Sandbox that lived `seconds` costs: its GPU at the Sandbox multiple of the
    list price, its cores and its memory at the Sandbox rates (Modal bills what was asked
    for, at least)."""
    per_s = (gpu_usd_per_s * sdk.SANDBOX_MULTIPLIER + cpus * sdk.SANDBOX_CPU_USD_PER_S
             + mem_mb / 1024 * sdk.SANDBOX_MEM_USD_PER_GIB_S)
    return seconds * per_s


def time_min(request):
    """A job's time limit in minutes: its own, or the default, at most a Sandbox's life."""
    asked = (request or {}).get("time_min")
    if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
        asked = None
    return min(sdk.MAX_TIME_MIN, asked or DEFAULT_TIME_MIN)


def wall_s(phase_name, request):
    """How long a phase's command may run before the substrate ends it."""
    if phase_name == "build":
        return COMPILE_WAIT_S
    return time_min(request) * 60 + SETUP_ALLOWANCE_S


def lifetime_s(phase_name, request):
    """How long a phase's Sandbox lives at most: its own timeout, when Modal ends it."""
    return min(wall_s(phase_name, request) + sdk.SANDBOX_SLACK_S, sdk.MAX_SANDBOX_S)


def price(phase_name, gpu, seconds):
    """What a phase's Sandbox costs for `seconds`, at the size it is made with."""
    if phase_name == "build":
        return sandbox_cost(seconds, *build_size(), 0.0)
    return sandbox_cost(seconds, *run_size(), sdk.GPUS.get(gpu, 0.0))


def handle(sandbox, phase_name, gpu, started):
    return "%s/%s/%s/%d" % (sandbox, phase_name, gpu or "-", started)


def parse_handle(text):
    """(sandbox, phase, gpu, started) of a handle; None for anything else."""
    parts = text.split("/") if isinstance(text, str) else []
    if len(parts) != 4 or parts[1] not in ("build", "run") or not parts[3].isdigit():
        return None
    return parts[0], parts[1], parts[2], int(parts[3])


class Modal:
    kind = "modal"
    pin_wait_s = 8

    def __init__(self, session, transport, state_dir, *, tools_root, host_json,
                 max_in=256 << 20, max_out=1 << 30, charge=lambda usd: None,
                 note=lambda text: None):
        self.session, self.transport = session, transport
        self.state_dir = Path(state_dir)
        self.tools_root, self.host_json = Path(tools_root), Path(host_json)
        self.max_in, self.max_out = max_in, max_out
        self.charge, self.note = charge, note
        self.volume = "nsight-builds-%s" % session  # the session's compiler cache Volume
        self.paths = wrapper.Paths()
        self.closing = threading.Event()
        self.prepared = {}  # (reference, tools) -> (environment image, image with the tools)
        self.builds = store.ImageStore(self.state_dir / "images.json", KEPT_IMAGES,
                                       self.remove_image, MAX_IMAGE_KEYS)

    def tags(self, kind, job_id):
        """The tags of a Sandbox: what it is for and whose it is."""
        return {"nsight-kind": kind, "nsight-session": self.session, "nsight-job": job_id}

    # -- the offer and the pin ------------------------------------------------------

    def gpus(self):
        return sorted(sdk.GPUS)

    def describe(self):
        return {"gpus": self.gpus(),
                "prices": {g: p * sdk.SANDBOX_MULTIPLIER for g, p in sdk.GPUS.items()},
                "cuda_arch": dict(sdk.CUDA_ARCH), "cpu_arch": sdk.CPU_ARCH,
                "max_time_min": sdk.MAX_TIME_MIN, "default_time_min": DEFAULT_TIME_MIN,
                "max_build_min": COMPILE_WAIT_S // 60, "max_output_bytes": self.max_out}

    def tools_bundle(self, tools):
        """The gzip tar of the tools bundle the environment record names."""
        return jobspec.tools_bundle(self.tools_root, tools, PLATFORM.split("/")[1], self.session,
                                    tarball=True)

    def check_pin(self, gpu, reference, tools):
        self.tools_bundle(tools)

    def prepare(self, gpu, reference, tools):
        """Modal builds the environment image, then a CPU Sandbox unpacks the tools bundle onto
        it (a Volume would lose the bundle's symlinks): the image every job starts from."""
        prepared = self.prepared.get((reference, tools))
        if prepared is None:
            try:
                base = self.transport.build_environment(reference)
            except ModalError as e:
                if e.status in (401, 403):
                    raise BadRequest(str(e))
                raise BadRequest("Modal could not build the job environment %s (%s). Modal "
                                 "pulls public images; the operator sets such a job environment"
                                 % (reference, e))
            prepared = base, self.add_tools(base, self.tools_bundle(tools))
            self.prepared[(reference, tools)] = prepared
        base, image = prepared
        return Pin(gpu=gpu, image=image, digest=image, reference=reference, tools=tools,
                   cuda_arch=sdk.CUDA_ARCH[gpu], cpu_arch=sdk.CPU_ARCH,
                   extra={"base": base, "platform": PLATFORM})

    def add_tools(self, base, bundle):
        """The tools Sandbox, charged for as long as it lived (to its timeout if it would not
        stop)."""
        ran = None
        try:
            ran = self.transport.add_tools(base, bundle, self.tags("tools", "pin"),
                                           self.closing.is_set)
            return ran.image
        except ModalError as e:
            ran = e.ran
            raise
        finally:
            if ran is not None:
                seconds = sdk.TOOLS_WAIT_S + sdk.SANDBOX_SLACK_S if ran.stuck else ran.billed_s
                self.spend(sandbox_cost(seconds, sdk.TOOLS_CPUS, sdk.TOOLS_MEM_MB, 0.0),
                           "the pin's tools Sandbox")
                if ran.stuck:
                    self.note("the Sandbox %s could not be stopped; it ends at its own timeout"
                              % ran.sandbox)

    def spend(self, usd, what):
        """Spend outside a job: charged, never declined; a charge that cannot be recorded is
        noted."""
        try:
            self.charge(usd)
        except Exception as e:
            self.note("cannot charge %s: %s: %s" % (what, type(e).__name__, e))

    # -- a job ----------------------------------------------------------------------

    def admit(self, job, pin):
        """A command takes no host mounts on Modal: refused while the session has some."""
        if job["argv"] and recorded_mounts(self.host_json, self.session):
            raise BadRequest("this session has host mounts; Modal jobs take no host mounts "
                             "(ask the operator to drop them)")
        return {}

    def spec_facts(self, pin):
        return {}

    def run_limit_s(self, request):
        return time_min(request) * 60

    def job_facts(self, pin):
        return {"kind": "modal", "gpu": pin.gpu, "image": pin.image}

    def phase(self, phase):
        with tempfile.TemporaryDirectory(prefix="modal-", dir=self.state_dir) as tmp:
            if phase.name == "build":
                return self.build(phase, Path(tmp))
            return self.run(phase, Path(tmp))

    def sandboxed(self, phase, gpu, call):
        """call(started) under the phase's rules: (the Ran, what its Sandbox cost). The handle
        is recorded as soon as the Sandbox exists; a Sandbox that would not stop is noted,
        audited and priced to its timeout; how Modal failed becomes the phase's cause."""
        def started(sandbox):
            phase.started(handle(sandbox, phase.name, gpu, time.time()))
        try:
            ran = call(started)
            return ran, self.cost(phase, gpu, ran)
        except ImageGone:
            raise self.gone(phase)
        except PhaseFailed as e:  # the broker stopped as the Sandbox started
            e.cost_usd = self.cost(phase, gpu, getattr(e, "ran", None))
            raise
        except NeverStarted as e:
            raise PhaseFailed(nsight_jobs.CAUSE_NEVER_STARTED, str(e))
        except Stopped as e:
            raise PhaseFailed(nsight_jobs.CAUSE_BROKER_STOPPING, str(e),
                              self.cost(phase, gpu, e.ran))
        except ModalError as e:
            raise PhaseFailed(nsight_jobs.CAUSE_INFRA, str(e), self.cost(phase, gpu, e.ran))

    def cost(self, phase, gpu, ran):
        if ran is None:
            return 0.0
        seconds = ran.billed_s
        if ran.stuck:
            seconds = lifetime_s(phase.name, phase.request)
            self.note("the Sandbox %s could not be stopped; it ends at its own timeout"
                      % ran.sandbox)
            phase.audit({"event": "unstopped", "sandbox": ran.sandbox})
        return price(phase.name, gpu, seconds)

    def gone(self, phase):
        """What the phase's image being gone from Modal means: a kept image is BuildGone (the
        job runs again, building its trees anew); the pinned image is PinGone."""
        plan = phase.plan
        kept = phase.image if phase.name == "run" else self.builds.image_of(plan.base)
        if kept and kept != phase.pin.image:
            held = self.builds.index.load()
            keys = [k for v in held.values() if v.get("image") == kept for k in v["keys"]]
            return BuildGone(keys, "the kept image %s is gone from Modal" % kept)
        self.prepared = {k: v for k, v in self.prepared.items() if v[1] != phase.pin.image}
        return PinGone("the job environment image %s is gone from Modal (it expired)"
                       % phase.pin.image)

    @staticmethod
    def facts(phase, ran, cost, **more):
        out = {"cost_usd_estimate": {phase.name: round(cost, 4)}}
        if ran.stuck:
            out["unstopped_sandboxes"] = {phase.name: ran.sandbox}
        out.update(more)
        return out

    @staticmethod
    def cut_short(phase, ran, what):
        """The cause and reason of a phase whose command was cut short."""
        if ran.cut == "stopped":
            return nsight_jobs.CAUSE_BROKER_STOPPING, stopping_failure().reason
        if ran.cut == "time_limit":
            limit = COMPILE_WAIT_S / 60 if phase.name == "build" else time_min(phase.request)
            return nsight_jobs.CAUSE_TIME_LIMIT, ("the job's %s phase reached its time limit of "
                                               "%g min" % (phase.name, limit))
        return nsight_jobs.CAUSE_INFRA, ("%s in the Modal Sandbox %s lost its state (the job "
                                      "removed %s, or the Sandbox ended); its output ends: %s"
                                      % (what, ran.sandbox, sdk.DRIVE_STATE,
                                         nsight_jobs.one_line(ran.log[-2000:])))

    # -- the build phase --------------------------------------------------------------

    def build(self, phase, tmp):
        """Compile the trees on the plan's base image (or the environment image) and keep the
        Sandbox as an image when every build succeeded. Each build's record is written from the
        compilation's output, as the runtime would: a run of the image this job made replaces
        it with the build's own."""
        on = self.builds.image_of(phase.plan.base) or phase.pin.image
        source = jobspec.pack_input(tmp / "source.tgz", phase.spec, phase.trees)
        cpus, mem_mb = build_size()
        # The compilation creates the session's compiler cache Volume when it is missing; the
        # marker says the session has one, for forget.
        (self.state_dir / VOLUME_MARKER).touch()
        phase.waiting("waiting for Modal to start the build Sandbox")
        ran, cost = self.sandboxed(phase, None, lambda started: self.transport.compile(
            on, source, wrapper.COMPILE_COMMAND, cpus, mem_mb, self.tags("build", phase.job_id),
            self.volume, COMPILE_WAIT_S, started, phase.stopping.is_set))
        facts = self.facts(phase, ran, cost, timing={"compile_s": round(ran.billed_s, 1)})
        if ran.cut:
            cause, reason = self.cut_short(phase, ran, "the compilation")
            return PhaseResult(cause=cause, reason=reason, cost_usd=cost, facts=facts)
        compiled = jobspec.Compiled(ran.log.splitlines())
        if compiled.ended is None:
            return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, cost_usd=cost, facts=facts,
                               reason="Modal could not make the image of the job's trees: the "
                                      "compilation did not run to its end (exit %s); its output "
                                      "ends: %s" % (ran.rc, nsight_jobs.one_line(ran.log[-2000:])))
        if phase.request["build"] is not None:
            compiled.write_records(phase.results / phase.out, phase.job_id, phase.trees,
                                   ran.billed_s,
                                   {k: compiled.failed.get(k, []) for k in compiled.ended},
                                   phase.log_bytes)
        if ran.image:
            facts["builds_image"] = ran.image
            if on != phase.pin.image:
                facts["builds_on"] = on
        return PhaseResult(made=ran.image, cost_usd=cost, facts=facts)

    # -- the run phase ----------------------------------------------------------------

    def run(self, phase, tmp):
        """Run the command in a GPU Sandbox on the image of the job's builds; its results are
        unpacked into the phase's results once the Sandbox left them."""
        gpu, out = phase.pin.gpu, phase.out
        data = jobspec.pack_input(tmp / "input.tgz", phase.spec)
        dest = tmp / "result.tgz"
        cpus, mem_mb = run_size()
        command = wrapper.command(self.paths, wrapper.RUN, out, phase.job_id)
        phase.waiting("waiting for Modal to start a %s Sandbox (a GPU can take minutes to be "
                      "free)" % gpu)
        ran, cost = self.sandboxed(phase, gpu, lambda started: self.transport.run(
            phase.image, gpu, command, [(data, self.paths.in_tar)], self.paths.result, dest,
            self.max_out, cpus, mem_mb, self.tags("job", phase.job_id),
            wall_s("run", phase.request), started, phase.stopping.is_set))
        timing = {"sandbox_create_s" if k == "create_s" else k: v for k, v in ran.phases.items()}
        facts = self.facts(phase, ran, cost, sandbox=ran.sandbox, timing=timing)
        cause = reason = None
        if ran.cut:
            cause, reason = self.cut_short(phase, ran, "the job")
        elif ran.result_bytes is not None and (
                ran.result_bytes > self.max_out
                or ran.has_result and dest.stat().st_size > self.max_out):
            cause = nsight_jobs.CAUSE_STOPPED_AT_LIMIT
            reason = ("the job's result is %d bytes, more than the %d this broker takes; it was "
                      "not copied back" % (ran.result_bytes, self.max_out))
        elif ran.has_result:
            try:
                trees.extract_results(dest, phase.results, out, self.max_out)
            except trees.ResultTooLarge as e:
                cause = nsight_jobs.CAUSE_STOPPED_AT_LIMIT
                reason = "%s; it was not copied back" % e
            except (nsight_jobs.ProtocolError, tarfile.TarError, ValueError, OSError) as e:
                return PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason="unusable result tar: %s"
                                   % e, cost_usd=cost, facts=facts)
        if cause is None and (ran.rc != 0 or not ran.has_result):
            cause = nsight_jobs.CAUSE_INFRA
            reason = "Modal Sandbox %s %s (exit %s); its log ends: %s" % (
                ran.sandbox, "failed" if ran.has_result else "ended without a result", ran.rc,
                nsight_jobs.one_line(ran.log[-2000:]))
        return PhaseResult(cause=cause, reason=reason, cost_usd=cost, facts=facts)

    # -- kept images, stopping and restarting -----------------------------------------

    def remove_image(self, image):
        """Delete a kept image on Modal; one Modal no longer has is gone already."""
        try:
            self.transport.delete_image(image)
        except ModalError as e:
            if e.status != 404:
                self.note("cannot delete the image %s: %s" % (image, e))
                raise

    def cancel(self, text):
        """Terminate the handle's Sandbox: True once it is gone. Modal is given CANCEL_WAIT_S
        to answer (a restarting broker cancels before it listens): past that, or when Modal
        refuses, a ModalError, and the broker asks again before the next job."""
        parsed = parse_handle(text)
        sandbox, box = parsed[0] if parsed else text, {}

        def ask():
            try:
                box["gone"] = self.transport.cancel(sandbox)
            except Exception as e:
                box["error"] = e
        asking = threading.Thread(target=ask, daemon=True, name="modal-cancel")
        asking.start()
        asking.join(CANCEL_WAIT_S)
        if "error" in box:
            raise box["error"]
        if "gone" not in box:
            raise ModalError("Modal did not answer the cancel of the Sandbox %s within %d s"
                             % (sandbox, CANCEL_WAIT_S))
        return box["gone"]

    def stuck_hint(self, text):
        parsed = parse_handle(text)
        return ("the Sandbox %s bills until its own timeout unless the operator stops it in "
                "the Modal dashboard" % (parsed[0] if parsed else text))

    def close(self):
        self.closing.set()

    def unfinished_cost(self, record, cancelled):
        """A phase a dead broker left: its Sandbox priced from when it started until now when
        it was cancelled, or to its own timeout when it was not; nothing without a handle."""
        parsed = parse_handle(record.get("handle"))
        if parsed is None:
            return 0.0
        _, name, gpu, started = parsed
        request = record.get("request") if isinstance(record.get("request"), dict) else {}
        life = lifetime_s(name, request)
        seconds = min(max(0.0, time.time() - started), life) if cancelled else life
        return price(name, gpu, seconds)

    def forget(self):
        """Delete the session's kept images and, when a build of the session made one, its
        compiler cache Volume; what Modal would not delete is named."""
        left = self.builds.clear()
        if (self.state_dir / VOLUME_MARKER).exists():
            try:
                self.transport.delete_volume(self.volume)
            except ModalError as e:
                left.append("the compiler cache Volume %s (%s)" % (self.volume, e))
        return left
