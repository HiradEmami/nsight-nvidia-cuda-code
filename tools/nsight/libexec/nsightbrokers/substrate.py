# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a substrate gives the broker (nsightbrokers.broker.Broker), and what the broker gives it.

A substrate is where a session's jobs run. The broker owns everything a job's life has in
common: the wire, the pin, admission, the job runner (stage and key the trees, plan the builds,
the build and run phases, keep, evict, summarize, copy back), the job records, close and
restart. The substrate runs one phase at a time and answers for its own resources:

  kind                 the name nsight-run asks for (`--kind`)
  builds               its kept builds: a nsightbrokers.store DirStore, RemoteStore or ImageStore
  max_in, max_out      the most bytes a job's trees, and its results, may hold
  pin_wait_s           how long a pin request waits for its preparation before answering
                       "preparing" (0: at once)
  gpus()               the GPUs it offers now, by name; None: any name (a host without one)
  describe()           its own fields of the describe answer (limits, its offer)
  offer() -> dict      optional, for a remote substrate: what it offers (GPUs, limits), cached
                       (OfferCache); serve(first_offer=True) fetches it in the background at
                       start
  check_pin(gpu, reference, tools)
                       refuse a pin at once (BadRequest), before anything is prepared
  prepare(gpu, reference, tools) -> Pin
                       make the environment image ready for the GPU and find its targets;
                       blocking: the broker runs it on a thread of its own
  admit(job, pin) -> dict
                       refuse a checked request (BadRequest), or answer what its phases
                       need beside it (a tools path, host mounts): Phase.context
  spec_facts(pin) -> dict
                       the spec fields of every phase it sets (cpus, ccache_maxsize)
  run_limit_s(request) -> number
                       the run phase's time limit in seconds for a checked request: its
                       time_min within the substrate's limit, else the substrate's default
  job_facts(pin) -> dict
                       the summary's `job` fields it sets on every job (kind, gpu, image, node)
  phase(Phase) -> PhaseResult
                       run one phase to its end; raises PhaseFailed, BuildGone or PinGone
  cancel(handle) -> bool
                       stop what a phase started (close, a restart for what a dead broker
                       left, and before a job while an earlier one's is left); True once it
                       is gone
  stuck_hint(handle)   what the operator does about a handle that cannot be removed
  close()              the broker is stopping: end what it runs outside a phase (a pin's)
  unfinished_cost(record, cancelled) -> float
                       optional, for a metered substrate: what a job a dead broker left is
                       charged (0 without it)
  forget() -> list     remove what the session keeps on the substrate, at `nsight session rm`
                       (the launcher's --forget); what it could not remove, named for the
                       operator

A substrate never writes a job record, never touches the registry and never sets a summary:
it says how a phase ended (PhaseResult) and the broker does the rest.
"""
import threading
import time
from dataclasses import dataclass, field

import nsight_jobs

from .wire import BadRequest


class PhaseFailed(Exception):
    """A phase did not run to its end: its cause (nsight_jobs.CAUSE_*) and why, in a sentence the
    agent reads; cost_usd is what it spent before it failed (metered substrates)."""

    def __init__(self, cause, reason, cost_usd=0.0):
        super().__init__(reason)
        self.cause, self.reason, self.cost_usd = cause, reason, cost_usd


class BuildGone(Exception):
    """The substrate no longer has kept builds the store named (a cluster's scratch was
    cleaned, an image expired): the broker forgets `keys` and runs the job again, once."""

    def __init__(self, keys, reason):
        super().__init__(reason)
        self.keys = list(keys)


class PinGone(Exception):
    """The pinned environment image is gone from the substrate: the pin is marked gone and
    every later job is refused until the agent pins again."""


@dataclass
class Pin:
    """The session's pin: the GPU, the environment image every job runs (its digest frozen),
    the environment reference and tools bundle it was prepared from, and the targets a build
    is made for. `extra` holds the substrate's own fields (an offer's platform, a base image).

    `digest` is what identifies the image's content, and every build key holds it: the
    registry's sha256:<hex> where the substrate runs the image the registry serves, the
    substrate's own image id where it runs an image it built from it."""
    gpu: str
    image: str
    digest: str
    reference: str
    tools: object = None
    cuda_arch: str = ""
    cpu_arch: str = ""
    extra: dict = field(default_factory=dict)

    FIELDS = ("gpu", "image", "digest", "reference", "tools", "cuda_arch", "cpu_arch")

    def record(self):
        """The pin as pin.json holds it and the wire answers it."""
        out = dict(self.extra)
        out.update({k: getattr(self, k) for k in self.FIELDS})
        return out

    @classmethod
    def from_record(cls, record):
        """The Pin a record holds, or None when it is not one."""
        if not isinstance(record, dict) or not all(
                isinstance(record.get(k), str) for k in ("gpu", "image", "reference")):
            return None
        known = {k: record[k] for k in cls.FIELDS if k in record}
        if not isinstance(known.get("digest"), str):  # an image named by its digest
            known["digest"] = record["image"].rpartition("@")[2]
        return cls(extra={k: v for k, v in record.items()
                          if k not in cls.FIELDS and k not in ("gone",)}, **known)


@dataclass
class PhaseResult:
    """How a phase ended. cause None: it ran to its end (a build's or command's own failure is
    in the records it left). cost_usd: what it spent (metered substrates). facts: fields for
    the summary's `job`, merged one level deep across phases. made: what a build made for the
    store to keep (an ImageStore's image; a RemoteStore's {key: bytes}). left: the phase's
    resources could not be removed (the broker keeps the job's scratch and its handle, and a
    restart removes them)."""
    cause: object = None
    reason: object = None
    cost_usd: float = 0.0
    facts: dict = field(default_factory=dict)
    made: object = None
    left: bool = False


class Phase:
    """One phase of a job, as the broker hands it to substrate.phase:

      name          "build" or "run"
      job_id        the job's id
      request       the checked request (nsightbrokers.request.check_request)
      pin           the session's Pin
      context       what substrate.admit answered for the job
      spec          the broker-owned spec directory (nsightbrokers.jobspec.write_spec)
      results       the broker-owned results root: the runtime's NSIGHT_OUT is results/<out>, and
                    the job's record is under it (jobspec.Results reads it)
      trees         build: {key: staged tree to build}; run on a DirStore: {key: kept build},
                    on a RemoteStore: {key: None}, on an ImageStore: {}
      plan          the store's Plan (an ImageStore's base, the image a run uses)
      image         the image the phase runs on: the environment image, or for a run on an
                    ImageStore the image that holds its builds
      stopping      an Event set when the broker stops: end the phase at once

    started(handle) records what the phase started on the substrate (a container name, a
    remote job's id) before anything else, so close and a restart can stop it; it raises
    PhaseFailed when the broker is already stopping (stop what was started, and return).
    waiting(text) tells whoever waits on the job why it has not started; waiting(None) once it
    has. audit(event) writes to the broker's audit log."""

    def __init__(self, broker, job_id, name, request, pin, context, spec, results, trees, plan,
                 image):
        self._broker = broker
        self.job_id, self.name, self.request, self.pin = job_id, name, request, pin
        self.context, self.spec, self.results = context, spec, results
        self.trees, self.plan, self.image = trees, plan, image
        self.stopping = broker.closing

    @property
    def out(self):
        return self.request["out"]

    @property
    def log_bytes(self):
        """The most of each log the job's record keeps (the spec's log_bytes), 0 for no cut."""
        try:
            return int((self.spec / "log_bytes").read_text())
        except (OSError, ValueError):
            return 0

    def started(self, handle):
        self._broker._started(self.job_id, handle)

    def waiting(self, text):
        self._broker._waiting(self.job_id, text)

    def audit(self, event):
        """One event in the broker's audit log, with the job's id."""
        self._broker.audit(dict(event, id=self.job_id))


def log_file(path):
    """note(text): one timestamped line appended to the log `path`."""
    def note(text):
        with open(path, "a") as log:
            log.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), text))
    return note


def stopping_failure():
    return PhaseFailed(nsight_jobs.CAUSE_BROKER_STOPPING,
                       "the broker stopped (the session is stopping), and the job with it")


class OfferCache:
    """What a remote substrate offers (its GPUs and limits), from fetch() -> dict, which raises
    BadRequest. Fetched before the first answer; after that, one older than ttl_s is refreshed
    in the background while requests get the one in hand (a fetch can take minutes), and kept
    when the refresh fails. A fetch that sets value to None leaves none to fall back on."""

    def __init__(self, fetch, ttl_s, note=lambda text: None):
        self.fetch, self.ttl_s, self.note = fetch, ttl_s, note
        self.value, self.at = None, 0
        self._fetching = threading.Lock()

    def get(self):
        value = self.value
        if value is None:
            with self._fetching:
                if self.value is None:
                    self.value, self.at = self.fetch(), time.time()
                return self.value
        if time.time() - self.at > self.ttl_s and self._fetching.acquire(False):
            threading.Thread(target=self._refresh, daemon=True).start()
        return value

    def _refresh(self):
        try:
            self.value, self.at = self.fetch(), time.time()
        except BadRequest as e:
            self.note("offer refresh failed, using the one in hand: %s" % e)
        finally:
            self._fetching.release()
