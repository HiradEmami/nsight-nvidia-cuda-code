# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The session broker: the wire ops, the pin, the job runner and the job records, for any
substrate (nsightbrokers.substrate says what a substrate supplies).

One Broker per session, on a unix socket in the clone (nsightbrokers.server). The ops:
  describe  the broker's facts and the substrate's (substrate.describe)
  pin       fix the session's GPU and prepare its environment image (substrate.prepare, on a
            thread): "preparing" until it is ready, then "pinned" once, or the failure once;
            the call after that prepares again, from what the environment names then
  submit    check the request, admit it (substrate.admit), and run it on a thread
  wait      a job's state, blocking up to its timeout; its summary once it finished

A job runs as two phases, in this order and the same on every substrate: its trees are keyed
(nsightbrokers.trees), the store plans which keys to build (nsightbrokers.store), the build phase
builds them and the store keeps what built, the run phase runs the command on every side's
kept build, then the kept builds are touched and evicted, the summary is made
(nsightbrokers.jobspec) and the results are copied back into the clone. A job whose kept build the
substrate lost (BuildGone) runs again, once. Every job ends with a summary, its record saved and
its waiters released, whatever failed on the way. One job runs at a time.

The broker's state is in state_dir, never the clone: pin.json, jobs/jNNNN.json (one record per
job, written atomically), scratch/<job>/, audit.jsonl. A job's record names the
handle of what its phase started on the substrate, so a broker that restarts after a crash stops
it (substrate.cancel) and finishes the job as stopped: a launcher binds the socket first, then
settles (settle_in_background), and submit refuses until that is done.
"""
import json
import sys
import threading
import time
from pathlib import Path

import nsight_credential
import nsight_jobs
import nsight_safefs

from . import jobspec, records, request as job_request, trees
from .substrate import BuildGone, Phase, PhaseFailed, PhaseResult, Pin, PinGone
from .substrate import stopping_failure
from .validate import GPU_RE, JOB_ID_RE, REFERENCE_RE, SESSION_RE, TOOLS_KEY_RE
from .wire import BadRequest

# The longest one wait request blocks before it answers with the job's state.
MAX_WAIT_S = 600
# How long close() waits for each running job to write its summary after it is stopped.
CLOSE_WAIT_S = 60
# The share of the output limit a job's results may hold: the rest is room for its record, whose
# logs keep their tails in half of it (log_bytes).
RESULTS_SHARE = 0.9
# How long before the run phase's time limit the job runtime stops the command, so that it
# records the runs and packs the results before the substrate stops the job: the container's
# start before the runtime, the command's grace to exit after it is signalled
# (runtime/run's KILL_AFTER_S) and packing a record, the only results such a job returns. A
# limit no longer than this is the substrate's alone.
STOP_MARGIN_S = 30
RESTARTED = ("the broker stopped before the job finished, and the job was stopped with it; "
             "run it again")


def forget_main(broker, prog):
    """A launcher's --forget: remove what the session keeps on the substrate (substrate.forget),
    named on stderr when something is left. Exits 0 when nothing is."""
    try:
        left = broker.substrate.forget()
    except Exception as e:
        left = ["everything the session keeps there (%s: %s)" % (type(e).__name__, e)]
    for what in left:
        print("%s: not removed from the substrate: %s" % (prog, what), file=sys.stderr)
    return 1 if left else 0


def venv_main(argv, name, *, connect, make_broker, serve, **serve_options):
    """main() of a broker whose transport holds the operator's credential (a venv_helper's):
    `nsight-<name>-broker --session NAME --clone DIR [--state-dir DIR] [--forget]`.
    connect(nsight_home) makes the transport; make_broker(session, clone, transport, state_dir,
    nsight_home=) the Broker. --forget runs forget_main (the clone may be gone); otherwise
    serve(broker, socket, prog, on_close=(transport.close,), **serve_options) serves it at
    <clone>/.nsight/<name>.sock. State is in --state-dir (default
    $NSIGHT_HOME/<name>/sessions/<session>)."""
    import argparse

    import nsight_hostrec
    import nsight_integrations
    prog = "nsight-%s-broker" % name
    p = argparse.ArgumentParser(prog=prog)
    p.add_argument("--session", required=True)
    p.add_argument("--clone")
    p.add_argument("--state-dir")
    p.add_argument("--forget", action="store_true",
                   help="remove what the session keeps on the substrate, and exit")
    a = p.parse_args(argv)
    if not a.clone and not a.forget:
        p.error("--clone is required")
    nsight_home = nsight_hostrec.nsight_home()
    state_dir = Path(a.state_dir or nsight_home / name / "sessions" / a.session)
    clone = Path(a.clone).resolve() if a.clone else state_dir  # --forget: the clone is gone
    transport = connect(nsight_home)
    broker = make_broker(a.session, clone, transport, state_dir, nsight_home=nsight_home)
    if a.forget:
        return forget_main(broker, prog)
    # The substrate's work runs beyond this process: the broker stops it as it closes.
    sock = clone / nsight_integrations.broker_socket(name)
    return serve(broker, sock, prog, on_close=(transport.close,), **serve_options)


def log_bytes(max_out, logs):
    """The most of each of a job's `logs` logs its record keeps: jobspec.LOG_BYTES, or less, so
    that together they take at most half the record's share of the output limit `max_out`."""
    share = max_out - int(max_out * RESULTS_SHARE)
    return max(1, min(jobspec.LOG_BYTES, share // (2 * max(1, logs))))


def outcome_of(cause):
    """The summary's outcome for a job that ended for `cause` (never None)."""
    return {nsight_jobs.CAUSE_CODE: nsight_jobs.CODE_FAILURE,
            nsight_jobs.CAUSE_REJECTED: nsight_jobs.REJECTED}.get(cause, nsight_jobs.INFRA_FAILURE)


def exit_code_of(cause):
    """nsight-run's exit status for a job that ended for `cause`, other than CAUSE_CODE (whose status
    is the command's own)."""
    return nsight_jobs.EXIT_REJECTED if cause == nsight_jobs.CAUSE_REJECTED else nsight_jobs.EXIT_INFRA


def failure(job_id, cause, reason):
    """The summary of a job that ended for `cause` before it had a summary of its own."""
    return {"id": job_id, "outcome": outcome_of(cause),
            "exit_code": exit_code_of(cause), "cause": cause, "reason": reason,
            "files": []}


def _merge(into, facts):
    """Merge a phase's facts into the job's, one level deep (a phase adds to `timing`)."""
    for key, value in (facts or {}).items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            into[key] = dict(into[key], **value)
        else:
            into[key] = value


class Broker:
    def __init__(self, substrate, session, clone, state_dir, env_record, *, budget=None,
                 note=lambda text: None):
        if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
            raise ValueError("not a session name: %r" % (session,))
        self.substrate, self.session, self.budget, self.note = substrate, session, budget, note
        self.clone = Path(clone).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.env_record = Path(env_record)
        self.lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._pin_lock = threading.Lock()
        self._prep = None  # {"state": "preparing" | "pinned" | "failed", "gpu", "error"}
        self.closing = threading.Event()
        self.jobs = {}  # id -> {"state", "done", "summary", "submitted", "detail", "handle"}
        for sub in ("jobs", "scratch"):
            (self.state_dir / sub).mkdir(parents=True, exist_ok=True)  # nsight-lint: ok state_dir is the host's
        self.seq = self._scan_seq()
        self.settled = threading.Event()

    def settle(self):
        """Reconcile what a dead broker left (reconcile), then take jobs. A launcher runs it on
        a thread once the socket is bound, so a substrate that must be asked to stop a dead
        broker's work never delays the broker answering; until it is done, submit refuses."""
        try:
            self.reconcile()
        finally:
            self.settled.set()

    def settle_in_background(self):
        threading.Thread(target=self.settle, daemon=True).start()

    # -- the wire ops ---------------------------------------------------------------

    def handle(self, request):
        op = request.get("op")
        if op == "describe":
            return self.describe()
        if op == "pin":
            return self.pin(request)
        if op == "submit":
            return {"ok": True, "id": self.submit(request)}
        if op == "wait":
            return self.wait(request)
        raise BadRequest("unknown op %r" % (op,))

    def describe(self):
        out = {"ok": True, "kind": self.substrate.kind, "session": self.session,
               "environment": self.environment().get("reference"),
               "pinned": self.pin_state()}
        out.update(self.substrate.describe())
        return out

    def wait(self, request):
        job_id = request.get("id")
        timeout = request.get("timeout_s", 60)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
            raise BadRequest("timeout_s must be a number")
        job = self.jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            # A job a dead broker left is finished by the settle that follows a restart: until
            # it is, its record has no summary yet, so the wait waits for it.
            self.settled.wait(max(0, min(timeout, MAX_WAIT_S)))
            record = self.load(job_id)
            if record is None or record.get("summary") is None:
                raise BadRequest("no job %r" % (job_id,))
            return {"ok": True, "id": job_id, "state": "finished", "summary": record["summary"]}
        job["done"].wait(max(0, min(timeout, MAX_WAIT_S)))
        response = {"ok": True, "id": job_id, "state": job["state"],
                    "submitted": job["submitted"]}
        if job.get("detail"):  # why it has not started yet
            response["detail"] = job["detail"]
        if job["done"].is_set():
            response.update(state="finished", summary=job["summary"])
        return response

    # -- the environment and the pin --------------------------------------------------

    def environment(self):
        """The host's record of the session's job environment (never the clone's copy), or {}."""
        try:
            record = json.loads(self.env_record.read_text())
        except (OSError, ValueError):
            return {}
        return record if isinstance(record, dict) else {}

    def reference(self, record):
        """The environment reference the record names; BadRequest saying what the operator
        does when it names none."""
        ref = record.get("reference")
        if not isinstance(ref, str) or not REFERENCE_RE.fullmatch(ref):
            raise BadRequest("this session has no host record of its job environment; the "
                             "operator records one: nsight session config %s set environment "
                             "<image>" % self.session)
        return ref

    @staticmethod
    def tools(record):
        """The tools bundle's key the record names, or None."""
        key = record.get("tools")
        return key if isinstance(key, str) and TOOLS_KEY_RE.fullmatch(key) else None

    def pinned(self):
        """The session's Pin, or None. A pin.json that is not a pin is refused: the operator
        removes it."""
        path = self.state_dir / "pin.json"
        try:
            record = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            record = None
        pin = Pin.from_record(record)
        if pin is None:
            raise BadRequest("the session's pin %s is unreadable; the operator removes it" % path)
        return pin

    def _pin_gone(self):
        try:
            return json.loads((self.state_dir / "pin.json").read_text()).get("gone")
        except (OSError, ValueError, AttributeError):
            return None

    def _write_pin(self, record):
        nsight_credential.write_atomic(self.state_dir / "pin.json", json.dumps(record, sort_keys=True),
                                    0o600)

    def pin_state(self):
        """The pin as describe shows it: pinned, being prepared, or None."""
        pin = self.pinned()
        if pin is not None:
            return dict(pin.record(), state="pinned")
        prep = self._prep
        if prep and prep["state"] == "preparing":
            return {"state": "preparing", "gpu": prep["gpu"]}
        return None

    def _answer(self, state, gpu, record=None):
        return dict(record or {}, ok=True, kind=self.substrate.kind, state=state, gpu=gpu)

    def pin(self, request):
        """Fix the session's GPU, and the image every job runs until the next pin."""
        gpu = request.get("gpu")
        with self._pin_lock:
            current = self.pinned()
            if current is not None and gpu != current.gpu:
                raise BadRequest("this session is pinned to %s with image %s; only the operator "
                                 "can change it (remove %s)"
                                 % (current.gpu, current.image, self.state_dir / "pin.json"))
            prep = self._prep
            if prep and prep["state"] == "preparing":
                if gpu != prep["gpu"]:
                    raise BadRequest("this session's image is being prepared for %s" % prep["gpu"])
            else:
                prep = self._start_preparing(gpu, prep)
        prep["done"].wait(self.substrate.pin_wait_s)
        with self._pin_lock:
            if prep["state"] == "preparing":
                return self._answer("preparing", gpu)
            if self._prep is prep:
                self._prep = None
            if prep["state"] == "failed":
                raise BadRequest(prep["error"])
            return self._answer("pinned", gpu, self.pinned().record())

    def _start_preparing(self, gpu, prep):
        """Start a preparation for `gpu` (under _pin_lock); the preparation, which _prepare
        updates in place, so every pin waiting on it reads its outcome."""
        if prep and prep["state"] in ("pinned", "failed") and prep["gpu"] == gpu:
            return prep  # answered by the next pin, once
        if self.closing.is_set():
            raise BadRequest("the broker is stopping")
        offered = self.substrate.gpus()  # None: any GPU name
        if not isinstance(gpu, str) or not GPU_RE.fullmatch(gpu) \
                or (offered is not None and gpu not in offered):
            raise BadRequest("gpu %r is not offered here; choose from %s"
                             % (gpu, ", ".join(sorted(offered or ())) or "(none)"))
        record = self.environment()
        ref, tools = self.reference(record), self.tools(record)
        self.substrate.check_pin(gpu, ref, tools)
        self._prep = {"state": "preparing", "gpu": gpu, "done": threading.Event()}
        threading.Thread(target=self._prepare, args=(self._prep, ref, tools),
                         daemon=True).start()
        return self._prep

    def _prepare(self, prep, ref, tools):
        """The background half of pin; pin.json is written only when it all succeeded."""
        try:
            pin = self.substrate.prepare(prep["gpu"], ref, tools)
            self._write_pin(pin.record())
            self.audit(dict(pin.record(), event="pin"))
            outcome = {"state": "pinned"}
        except BadRequest as e:
            outcome = {"state": "failed", "error": str(e)}
        except Exception as e:
            outcome = {"state": "failed", "error": "preparing the job environment %s failed: "
                       "%s: %s" % (ref, type(e).__name__, e)}
        with self._pin_lock:
            prep.update(outcome)
        prep["done"].set()

    # -- submit -----------------------------------------------------------------------

    def submit(self, request):
        if not self.settled.is_set():
            raise BadRequest("the broker is still settling the jobs a stopped broker left; "
                             "try again in a moment")
        pin = self.pinned()
        if pin is None:
            prep = self._prep
            if prep and prep["state"] == "preparing":
                raise BadRequest("the image is still being prepared; run nsight-run pin again "
                                 "until it is pinned")
            raise BadRequest("no GPU is pinned for this session yet; pin one first "
                             "(nsight-run pin --kind %s <gpu>)" % self.substrate.kind)
        gone = self._pin_gone()
        if gone:
            raise BadRequest("%s; run nsight-run pin --kind %s %s again"
                             % (gone, self.substrate.kind, pin.gpu))
        record = self.environment()
        ref, tools = record.get("reference"), self.tools(record)
        if ref != pin.reference or tools != pin.tools:
            raise BadRequest("the job environment changed since the GPU was pinned (pinned from "
                             "%s, tools %s; the environment now names %s, tools %s): run nsight-run "
                             "pin --kind %s %s again, which prepares it"
                             % (pin.reference, pin.tools, ref or "none", tools,
                                self.substrate.kind, pin.gpu))
        job = job_request.check_request(request, self.clone)
        self.refuse_leftovers()
        context = self.substrate.admit(job, pin)
        job_id = self._allocate(job)
        self.audit({"event": "submit", "id": job_id, "request": job})
        threading.Thread(target=self.run_job, args=(job_id, job, pin, context),
                         daemon=True).start()
        return job_id

    def refuse_leftovers(self):
        """Refuse a job while an earlier one's phase left resources that are still there: each
        is asked to stop again (substrate.cancel), and one now gone has its record cleared."""
        for path in records.record_paths(self.state_dir):
            job_id = path.stem
            record = self.load(job_id) if JOB_ID_RE.fullmatch(job_id) else None
            if not record or not record.get("left"):
                continue
            handle = record.get("handle")
            if handle and not self._cancel(job_id, handle):
                raise BadRequest("%s of the earlier job %s could not be removed; %s"
                                 % (handle, job_id, self.substrate.stuck_hint(handle)))
            record.pop("left", None)
            self.save(job_id, record)
            self.audit({"event": "left_gone", "id": job_id, "handle": handle})

    def _scan_seq(self):
        """The largest job number of the records on disk."""
        ids = [int(p.stem[1:]) for p in records.record_paths(self.state_dir)
               if JOB_ID_RE.fullmatch(p.stem)]
        return max(ids, default=0)

    def _allocate(self, job):
        """A new job's id, registered and its record saved under the lock; refused while the
        broker is stopping, while another job is in progress, or (OverBudget) when what the
        substrate spent has reached its cap. A refused job takes no id; nor does one whose
        record cannot be saved (its error is raised)."""
        with self.lock:
            if self.closing.is_set():
                raise BadRequest("the broker is stopping")
            busy = [j for j, rec in self.jobs.items() if not rec["done"].is_set()]
            if busy:
                raise BadRequest("job %s is still in progress; wait for it first" % busy[0])
            if self.budget is not None:
                self.budget.check()
            job_id = "j%04d" % (self.seq + 1)
            submitted = time.time()
            self.save(job_id, {"id": job_id, "state": "submitted", "request": job,
                               "submitted": submitted})
            self.seq += 1
            self.jobs[job_id] = {"state": "submitted", "done": threading.Event(),
                                 "summary": None, "submitted": submitted}
        return job_id

    # -- a job ----------------------------------------------------------------------

    def _started(self, job_id, handle):
        """A phase of job_id started `handle` on the substrate: on disk before anything else."""
        with self.lock:
            record = dict(self.load(job_id) or {}, state="running", handle=handle)
            self.save(job_id, record)
            entry = self.jobs[job_id]
            entry.update(state="running", handle=handle)
            entry.pop("detail", None)
            if self.closing.is_set():
                raise stopping_failure()

    def _waiting(self, job_id, text):
        with self.lock:
            entry = self.jobs.get(job_id)
            if entry is not None:
                if text:
                    entry["detail"] = text
                else:
                    entry.pop("detail", None)

    def run_job(self, job_id, job, pin, context):
        """The job's thread: whatever happens, it ends with a summary and its waiters released."""
        started = time.time()
        facts = dict(self.substrate.job_facts(pin))
        summary, left = None, False
        try:
            for attempt in (1, 2):
                try:
                    summary, left = self.execute(job_id, job, pin, context, facts)
                    break
                except BuildGone as gone:
                    self.substrate.builds.forget(gone.keys)
                    self.note("%s: %s; its kept builds are forgotten" % (job_id, gone))
                    if attempt == 2:
                        summary = failure(job_id, nsight_jobs.CAUSE_INFRA,
                                          "the substrate lost the job's kept builds twice")
        except PinGone as e:
            self._mark_pin_gone(str(e))
            summary = failure(job_id, nsight_jobs.CAUSE_INFRA, "%s; run nsight-run pin --kind %s %s "
                              "again" % (e, self.substrate.kind, pin.gpu))
        except BadRequest as e:
            summary = failure(job_id, nsight_jobs.CAUSE_REJECTED, str(e))
        except PhaseFailed as e:
            summary = failure(job_id, e.cause, e.reason)
        except BaseException as e:
            summary = failure(job_id, nsight_jobs.CAUSE_INFRA,
                              "the broker failed: %s: %s" % (type(e).__name__, e))
        finally:
            summary = summary or failure(job_id, nsight_jobs.CAUSE_INFRA, "the broker failed")
            summary["id"] = job_id
            summary.setdefault("files", [])
            _merge(facts, summary.get("job"))
            facts["total_s"] = round(time.time() - started, 1)
            summary["job"] = facts
            self.finish(job_id, job, summary, left)

    def _mark_pin_gone(self, reason):
        with self._pin_lock:
            pin = self.pinned()
            if pin is not None:
                self._write_pin(dict(pin.record(), gone=reason))

    def execute(self, job_id, job, pin, context, facts):
        """The job's two phases, then its results copied back into the clone. Returns
        (summary, whether a phase left its resources behind)."""
        sub, builds, out = self.substrate, self.substrate.builds, job["out"]
        scratch = self.state_dir / "scratch" / job_id
        res = scratch / "res"
        left = False
        nsight_safefs.remove_tree(scratch)
        (res / out).mkdir(parents=True)
        try:
            def staging(i):
                return builds.staging(job_id, i, scratch)
            try:
                sides, staged = trees.key_job(self.clone, job, pin.digest, pin.cuda_arch,
                                              pin.cpu_arch, staging, sub.max_in, trees.MAX_ENTRIES)
                keys = sorted({k for _, k, _ in sides})
                plan = builds.plan(keys)
                to_build = trees.stage_keys(self.clone, job, sides, plan.build, staged, staging,
                                            sub.max_in, trees.MAX_ENTRIES)
            except BadRequest as e:
                return failure(job_id, nsight_jobs.CAUSE_REJECTED, str(e)), False
            spec = dict(sub.spec_facts(pin), cuda_arch=pin.cuda_arch, cpu_arch=pin.cpu_arch,
                        log_bytes=log_bytes(sub.max_out, len(keys) + len(sides) * job["rounds"]))
            how = {k: "none" if job["build"] is None else "kept" for k in keys}
            cause = reason = None
            # -- build: the keys without a kept build ------------------------------------
            if to_build and job["build"] is None and builds.keeps_staged:
                builds.keep(plan, to_build)
            elif to_build:
                jobspec.write_spec(scratch / "spec", job=job_id,
                                   build_keys=sorted(to_build), build=job["build"], **spec)
                result = self.phase(Phase(self, job_id, "build", job, pin, context,
                                          scratch / "spec", res, to_build, plan,
                                          pin.image), facts)
                cause, reason, left = result.cause, result.reason, result.left
                results = jobspec.Results(res / out, out, job_id)
                ok = {k: v for k, v in to_build.items()
                      if job["build"] is None or results.build(k)["state"] == "built"}
                if cause is None:
                    builds.keep(plan, ok, result.made)
                if job["build"] is not None:
                    how.update({k: "built" for k in to_build})
            results = jobspec.Results(res / out, out, job_id)
            built_ok = cause is None and all(
                how[k] != "built" or results.build(k)["state"] == "built" for k in keys)
            # -- run: every side, on its kept build -------------------------------------
            ran = False
            if job["argv"] and built_ok:
                nsight_safefs.remove_tree(scratch / "spec")
                limit_s = sub.run_limit_s(job)
                jobspec.write_spec(scratch / "spec", job=job_id,
                                   sides=[(n, k) for n, k, _ in sides], argv=job["argv"],
                                   rounds=job["rounds"],
                                   limit_bytes=int(sub.max_out * RESULTS_SHARE),
                                   stop_s=max(0, int(limit_s - STOP_MARGIN_S)), **spec)
                result = self.phase(Phase(self, job_id, "run", job, pin, context,
                                          scratch / "spec", res, builds.view(plan, keys),
                                          plan, plan.image or pin.image), facts)
                cause, reason, left = result.cause, result.reason, result.left
                if cause is None and results.read("time_limit") is not None:
                    cause = nsight_jobs.CAUSE_TIME_LIMIT
                    reason = ("the job's run phase reached its time limit of %g min (the "
                              "command is stopped %d s before it, so its logs come back)"
                              % (limit_s / 60, STOP_MARGIN_S))
                # A run stopped short still reports its sides' runs when it left their
                # records (the log's tail of a command stopped at its time limit).
                ran = cause is None or (res / jobspec.record_rel(out, job_id) / "runs").is_dir()
            builds.touch(plan, keys)
            evicted = builds.evict(plan, keys)
            if evicted:
                self.audit({"event": "evict", "id": job_id, "evicted": evicted})
            summary = jobspec.summarize(job_id, sides, how, results, job["rounds"], ran)
            if cause:
                summary.update(outcome=outcome_of(cause),
                               exit_code=exit_code_of(cause), cause=cause,
                               reason=reason)
            elif summary["outcome"] == nsight_jobs.CODE_FAILURE:
                summary["cause"] = nsight_jobs.CAUSE_CODE
            # A job stopped short gets back only its record: what it wrote past a limit is not
            # copied into the clone, and its reason stays the cause.
            try:
                summary["files"] = trees.copy_back(
                    res, self.clone, jobspec.record_rel(out, job_id) if cause else out,
                    sub.max_out)
            except ValueError as e:
                summary["files"] = list(getattr(e, "written", []))
                summary.update(outcome=nsight_jobs.INFRA_FAILURE, exit_code=nsight_jobs.EXIT_INFRA,
                               cause=cause or nsight_jobs.CAUSE_INFRA,
                               reason="%sthe job's results were not copied back: %s"
                               % (reason + "; " if reason else "", e))
            return summary, left
        finally:
            if not left:
                builds.discard_job(job_id)
                nsight_safefs.remove_tree(scratch)

    def phase(self, phase, facts):
        """Run one phase on the substrate; its result, its cost charged and its facts merged."""
        if self.closing.is_set():
            failed = stopping_failure()
            return PhaseResult(cause=failed.cause, reason=failed.reason)
        try:
            result = self.substrate.phase(phase)
        except PhaseFailed as e:
            result = PhaseResult(cause=e.cause, reason=e.reason, cost_usd=e.cost_usd)
        except (BuildGone, PinGone):
            raise
        except Exception as e:
            if not self.closing.is_set():
                raise
            result = PhaseResult(cause=nsight_jobs.CAUSE_INFRA, reason="%s: %s"
                                 % (type(e).__name__, e))
        if self.closing.is_set() and result.cause not in (None,
                                                          nsight_jobs.CAUSE_BROKER_STOPPING):
            # The broker stopping is what cut the phase short (its job cancelled, its transport
            # closed under it): the job is stopped with the broker, whatever the substrate saw.
            stopped = stopping_failure()
            result = PhaseResult(cause=stopped.cause, cost_usd=result.cost_usd,
                                 reason="%s (%s)" % (stopped.reason, result.reason),
                                 facts=result.facts, left=result.left)
        self.charge(result.cost_usd, phase.job_id)
        _merge(facts, result.facts)
        with self.lock:
            self.jobs[phase.job_id].pop("detail", None)
        return result

    def charge(self, usd, job_id):
        if self.budget is None or not usd:
            return
        try:
            self.budget.charge(usd)
        except Exception as e:
            self.note("cannot charge the cost of %s (uncounted spend): %s: %s"
                      % (job_id, type(e).__name__, e))

    def finish(self, job_id, job, summary, left=False):
        """Record the summary and release its waiters; they are released even if recording
        fails."""
        entry = self.jobs.get(job_id)
        try:
            record = dict(self.load(job_id) or {}, id=job_id, state="finished", request=job,
                          summary=summary)
            if entry:
                record["submitted"] = entry["submitted"]
            if left:
                record["left"] = True
            else:
                record.pop("left", None)
            self.save(job_id, record)
            self.audit({"event": "finish", "id": job_id, "outcome": summary["outcome"],
                        "cause": summary.get("cause"), "exit_code": summary["exit_code"],
                        "files": summary.get("files", [])})
        except Exception as e:
            self.note("recording %s failed: %s: %s" % (job_id, type(e).__name__, e))
        finally:
            if entry:
                entry.pop("detail", None)
                entry.update(summary=summary, state="finished")
                entry["done"].set()

    # -- the records ------------------------------------------------------------------

    def save(self, job_id, record):
        nsight_credential.write_atomic(records.record_path(self.state_dir, job_id),
                                    json.dumps(record, indent=2, sort_keys=True), 0o600)

    def load(self, job_id):
        return records.load_tolerant(self.state_dir, job_id)

    def audit(self, event):
        event = dict(event, time=time.strftime("%Y-%m-%dT%H:%M:%S%z"), session=self.session)
        with self._audit_lock, open(self.state_dir / "audit.jsonl", "a") as f:
            f.write(json.dumps(event, sort_keys=True) + "\n")

    # -- stopping and restarting --------------------------------------------------------

    def close(self):
        """No job starts any more; what the running ones started is stopped, and each gets up
        to CLOSE_WAIT_S to write its summary."""
        with self.lock:
            self.closing.set()
            running = [(j, rec.get("handle")) for j, rec in self.jobs.items()
                       if not rec["done"].is_set()]
        self.substrate.close()
        for job_id, handle in running:
            if handle:
                self._cancel(job_id, handle)
        for job_id, _ in running:
            self.jobs[job_id]["done"].wait(CLOSE_WAIT_S)

    def _cancel(self, job_id, handle):
        try:
            return bool(self.substrate.cancel(handle))
        except Exception as e:
            self.note("cannot stop %s of %s: %s: %s" % (handle, job_id, type(e).__name__, e))
            return False

    def reconcile(self):
        """What a dead broker left in its records: each unfinished job's handle is stopped and
        the job finished as stopped (charged what the substrate says it cost, when metered);
        a finished job whose phase left its resources has them removed. Returns the ids whose
        resources are still there (stuck). One stuck record never stops the broker starting."""
        stuck = set()
        for path in records.record_paths(self.state_dir):
            job_id = path.stem
            if not JOB_ID_RE.fullmatch(job_id):
                continue
            try:
                record = json.loads(path.read_text())
                unfinished = record.get("summary") is None
                if not unfinished and not record.get("left"):
                    continue
                handle = record.get("handle")
                gone = self._cancel(job_id, handle) if handle else True
                if gone:
                    nsight_safefs.remove_tree(self.state_dir / "scratch" / job_id)
                    self.substrate.builds.discard_job(job_id)
                else:
                    stuck.add(job_id)
                if unfinished:
                    if self.budget is not None:
                        cost = getattr(self.substrate, "unfinished_cost", None)
                        self.charge(cost(record, gone) if cost else 0.0, job_id)
                    summary = failure(job_id, nsight_jobs.CAUSE_BROKER_STOPPING, RESTARTED)
                    summary["job"] = {"kind": self.substrate.kind}
                    record.update(state="finished", summary=summary)
                    self.audit({"event": "reaped", "id": job_id, "handle": handle})
                if gone:
                    record.pop("left", None)
                else:
                    record["left"] = True
                self.save(job_id, record)
            except Exception as e:
                stuck.add(job_id)
                self.note("cannot reap %s: %s: %s" % (job_id, type(e).__name__, e))
        return stuck
