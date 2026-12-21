# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The broker's side of the job runtime (runtime/build, runtime/run, runtime/compile): where a
job's container finds things, the spec a broker writes for it, a phase's input as one tar, the
run phase's script and the compilation's output for a substrate that builds inside an image,
and the summary made from what the runtime wrote.

The layout of the container is the same on every kind (runtime/common.sh). The spec is a
directory of one file per field, lists NUL- or newline-separated, so the scripts never parse
JSON. What the runtime wrote is the job's and is read through nsight_safefs, bounded. A leaf
above wire, validate and trees.
"""
import os
import re
from pathlib import Path, PurePosixPath

import nsight_jobs
import nsight_safefs

from . import trees, validate
from .wire import BadRequest

# Where the runtime's scripts are on the host: beside this module.
RUNTIME_DIR = Path(__file__).resolve().parent / "runtime"

# The container's layout.
RUNTIME = "/opt/nsight-runtime"
SPEC = "/nsight/spec"
BUILDS = "/nsight/builds"
OUT = "/nsight/out"
CACHE = nsight_jobs.CACHE_PATH
TOOLS = nsight_jobs.TOOLS_PATH

# A target as the probe reports it: a compute capability (90) or a -march name.
ARCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")

# The most of one record file the summary reads, and the lines of a log's tail it shows.
RECORD_BYTES = 4096
LOG_TAIL_BYTES = 16384
TAIL_LINES = 5
TAIL_CHARS = 300
# The most of one log a job's record keeps (its tail); the broker gives less when the job has
# more logs than the record's share of the output limit holds at this size.
LOG_BYTES = 1 << 20

# ccache's counters for calls it ran the compiler for without caching. called_for_link is
# also every link step, so it counts only for a job that cached no compile at all.
UNCACHEABLE = ("called_for_preprocessing", "multiple_source_files", "no_input_file",
               "unsupported_code_directive", "unsupported_compiler_option",
               "unsupported_source_language", "could_not_use_modules",
               "could_not_use_precompiled_header", "autoconf_test")


def tools_bundle(root, key, arch, session, tarball=False):
    """The tools bundle `key` for `arch` that `make build` leaves under the host's tools root
    `root`: the directory <key>/<arch> (with bin/), or with `tarball` its gzip tar
    <key>/<arch>.tar.gz. BadRequest naming the operator's fix when the session's environment
    names none or it is not there."""
    fix = "`make build`, then `nsight session config %s set environment <image>`" % session
    if not isinstance(key, str) or not validate.TOOLS_KEY_RE.fullmatch(key):
        raise BadRequest("this session's environment record names no tools bundle; the "
                         "operator runs %s" % fix)
    path = Path(root) / key / ("%s.tar.gz" % arch if tarball else arch)
    if not (path.is_file() if tarball else (path / "bin").is_dir()):
        raise BadRequest("the tools bundle %s for %s is not on the host (%s); the operator "
                         "runs %s" % (key, arch, root, fix))
    return path


def write_spec(dest, *, job, sides=(), build_keys=(), build=None, argv=None, rounds=1,
               limit_bytes=0, log_bytes=0, stop_s=0, cpus=None, cuda_arch=None, cpu_arch=None,
               ccache_maxsize=None):
    """Write a job's spec into the broker-owned directory `dest`. sides: [(name, key)];
    limit_bytes: the most the run's results keep; log_bytes: the most of each log the record
    keeps (its tail); stop_s: the seconds the run phase gives the command, 0 for no limit of
    its own."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)  # nsight-lint: ok broker-owned
    fields = {"job": job, "sides": "".join("%s %s\n" % s for s in sides),
              "build_keys": "".join("%s\n" % k for k in build_keys), "rounds": str(rounds),
              "limit_bytes": str(limit_bytes), "log_bytes": str(log_bytes)}
    for name, value in (("build", build), ("stop_s", stop_s), ("cpus", cpus),
                        ("cuda_arch", cuda_arch), ("cpu_arch", cpu_arch),
                        ("ccache_maxsize", ccache_maxsize)):
        if value:
            fields[name] = str(value)
    for name, value in fields.items():
        (dest / name).write_text(value)  # nsight-lint: ok broker-owned
    if argv:
        (dest / "argv").write_bytes(b"".join(a.encode() + b"\0" for a in argv))  # nsight-lint: ok broker-owned


def pack_input(dest, spec, builds=None):
    """A phase's input as a gzip tar at `dest`, returned: spec/ (the spec at `spec`), runtime/
    and, for a build, trees/<key>/ for each of `builds` ({key: staged tree})."""
    members = [("spec", spec), ("runtime", RUNTIME_DIR)]
    members += [("trees/%s" % k, path) for k, path in sorted((builds or {}).items())]
    trees.pack(dest, members)
    return Path(dest)


# The run phase on an image that holds the job's builds, as
# `bash -c RUN nsight-job <input> <tools> <out> <job> <result>`: the input (spec/, runtime/) at $1,
# the tools bundle at $2. It runs the runtime's run (each side in /nsight/builds/<key>: the
# container's own layer is its private view), with the records of a build this job made copied
# in beside its runs, and ends with the runtime's finish, which leaves a gzip tar of the
# results, named under the job's out ($3), at $5 and exits with the phase's status.
RUN = r"""set -u
mkdir -p /nsight/out/.nsight-job
if [ -d "/nsight/build-out/.nsight-job/$4" ]; then cp -a "/nsight/build-out/.nsight-job/$4" /nsight/out/.nsight-job/; fi
NSIGHT_RT_SPEC=$1/spec NSIGHT_RT_OUT=/nsight/out NSIGHT_RT_TOOLS=$2 NSIGHT_RT_BUILDS=/nsight/builds \
    bash "$1/runtime/run"
NSIGHT_RT_OUT=/nsight/out bash "$1/runtime/finish" "$3" "$5" "$?"
"""

# runtime/compile's lines, each perhaps behind a prefix the substrate's log adds (BuildKit's
# "#8 0.300 "): `nsight-build: started`, `nsight-ccache: <counter> <value>`, `nsight-build: failed <key>`
# followed by the end of that build's log, and last `nsight-build: done[ failed <key>...]`.
STARTED_RE = re.compile(r"(?:^|\s)nsight-build: started\s*\Z")
FAILED_RE = re.compile(r"(?:^|\s)nsight-build: failed ([0-9a-f]{24})\s*\Z")
DONE_RE = re.compile(r"(?:^|\s)nsight-build: done(?: failed((?: [0-9a-f]{24})+))?\s*\Z")
CCACHE_RE = re.compile(r"(?:^|\s)nsight-ccache: (.*)\Z")


class Compiled:
    """What runtime/compile printed, `lines`: whether the builds started; the keys the closing
    line names as failed (`ended`; None when there is no closing line: the compilation did not
    run to its end); and {key: the lines printed after it} of each build named as failed."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.started = any(STARTED_RE.search(line) for line in self.lines)
        done = next((m for m in map(DONE_RE.search, reversed(self.lines)) if m), None)
        self.ended = None if done is None else (done.group(1) or "").split()
        self.failed, current = {}, None
        for line in self.lines:
            m = FAILED_RE.search(line)
            if m:
                current = self.failed.setdefault(m.group(1), [])
            elif any(r.search(line) for r in (STARTED_RE, DONE_RE, CCACHE_RE)):
                current = None
            elif current is not None:
                current.append(line)

    def write_records(self, out_dir, job, keys, seconds, failed_logs, log_bytes=0):
        """Each build's record (rc, log, seconds) of `keys`, and the compiler cache's counters,
        under `out_dir` (the job's out in its results) in the runtime's form: a build in
        `failed_logs` ({key: [line]}) failed with that log, every other one built with the
        whole output as its log, each log cut to its tail of `log_bytes` (cut_log). A run on
        the image the compilation made replaces them with the builds' own."""
        record = Path(out_dir) / nsight_jobs.JOB_DIR / job
        stats = ["\t".join(m.group(1).split(None, 1))
                 for m in map(CCACHE_RE.search, self.lines) if m]
        if stats:
            record.mkdir(parents=True, exist_ok=True)
            (record / "ccache-stats-build").write_text("\n".join(stats) + "\n")
        for key in keys:
            d = record / "build" / key
            d.mkdir(parents=True, exist_ok=True)
            log = failed_logs.get(key)
            (d / "rc").write_text("0\n" if log is None else "1\n")
            (d / "seconds").write_text("%.3f\n" % seconds)
            text = "\n".join(self.lines if log is None else log) + "\n"
            (d / "log").write_bytes(cut_log(text.encode(errors="replace"), log_bytes))


def cut_log(data, cap):
    """The log `data` (bytes) as runtime's trim_log keeps it: whole when it is no longer than
    `cap` (or `cap` is 0), else its last `cap` bytes behind a line saying how many are cut."""
    if not cap or len(data) <= cap:
        return data
    return (b"[nsight: the first %d bytes of this log are cut; its last %d follow]\n"
            % (len(data) - cap, cap)) + data[-cap:]


def record_rel(out, job):
    """The job's record, relative to the clone: <out>/.nsight-job/<job>."""
    return str(PurePosixPath(out) / nsight_jobs.JOB_DIR / job)


class Results:
    """What the runtime wrote under the results root `root` (broker-owned scratch, written by
    the job), read without following a symlink."""

    def __init__(self, root, out, job):
        self.root, self.out, self.job = Path(root), out, job
        self.record = PurePosixPath(nsight_jobs.JOB_DIR) / job

    def read(self, rel, limit=RECORD_BYTES):
        """The record file `rel` as text (at most `limit` bytes), or None."""
        try:
            fd = nsight_safefs.open_root(self.root)
        except ValueError:
            return None
        try:
            return nsight_safefs.read_small(fd, str(self.record / rel), limit).decode(errors="replace")
        except ValueError:
            return None
        finally:
            os.close(fd)

    def _number(self, rel, kind):
        text = self.read(rel)
        try:
            return kind(text.strip()) if text is not None else None
        except ValueError:
            return None

    def tail(self, rel):
        """The last lines of a log, terminal-safe and cut."""
        try:
            fd = nsight_safefs.open_root(self.root)
        except ValueError:
            return []
        try:
            parts = (self.record / rel).parts
            dfd = nsight_safefs.walk_dir(fd, parts[:-1])
            try:
                lfd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
                try:
                    size = os.fstat(lfd).st_size
                    os.lseek(lfd, max(0, size - LOG_TAIL_BYTES), os.SEEK_SET)
                    text = os.read(lfd, LOG_TAIL_BYTES).decode(errors="replace")
                finally:
                    os.close(lfd)
            finally:
                os.close(dfd)
        except (ValueError, OSError):
            return []
        finally:
            os.close(fd)
        lines = [nsight_jobs.terminal_safe(line.split("\r")[-1])[:TAIL_CHARS]
                 for line in text.splitlines()]
        return lines[-TAIL_LINES:]

    def targets(self):
        """{"cuda_arch", "cpu_arch"} the probe recorded, "" for one it did not or that is not a
        target."""
        found = {}
        for key in ("cuda_arch", "cpu_arch"):
            value = (self.read(key) or "").strip()
            found[key] = value if ARCH_RE.fullmatch(value) else ""
        return found

    def log_path(self, rel):
        return "%s/%s" % (record_rel(self.out, self.job), rel)

    def build(self, key):
        """{"state": "built" | "failed", "seconds", "log"} of a build this job ran."""
        rc = self._number("build/%s/rc" % key, int)
        entry = {"state": "built" if rc == 0 else "failed",
                 "seconds": self._number("build/%s/seconds" % key, float),
                 "log": self.log_path("build/%s/log" % key)}
        if rc != 0:
            entry["exit_code"] = rc
            entry["tail"] = self.tail("build/%s/log" % key)
        return entry

    def run(self, side, round_):
        rel = "runs/%s/r%d" % (side, round_)
        rc = self._number(rel + "/rc", int)
        entry = {"round": round_, "exit_code": rc, "seconds": self._number(rel + "/seconds", float),
                 "log": self.log_path(rel + "/log"), "tail": self.tail(rel + "/log")}
        return entry

    def omitted(self):
        text = self.read("omitted", 1 << 20) or ""
        found = []
        for line in text.splitlines():
            size, _, path = line.partition(" ")
            if size.isdigit() and path:
                found.append({"path": "%s/%s" % (self.out, nsight_jobs.terminal_safe(path)),
                              "bytes": int(size)})
        return found

    def build_cache(self):
        """ccache's counters over both phases, or None when neither recorded any."""
        stats, found = {}, False
        for phase in ("build", "run"):
            text = self.read("ccache-stats-" + phase, 1 << 16)
            if not text:
                continue
            found = True
            for line in text.splitlines():
                name, _, value = line.partition("\t")
                if value.strip().isdigit():
                    stats[name] = stats.get(name, 0) + int(value)
        if not found:
            return None
        hits = stats.get("direct_cache_hit", 0) + stats.get("preprocessed_cache_hit", 0)
        misses = stats.get("cache_miss", 0)
        uncacheable = sum(stats.get(k, 0) for k in UNCACHEABLE)
        if not hits and not misses:
            uncacheable += stats.get("called_for_link", 0)
        return {"hits": hits, "misses": misses, "uncacheable": uncacheable}


def summarize(job, sides, builds, results, rounds, ran):
    """The job's summary from its phases' results.

    sides: [(name, key, commit or None)]; builds: {key: "kept" (a kept build, not built
    again), "built" (this job built it: `results` has it) or "none" (the session has no
    build command)}; ran: whether the run phase ran."""
    out_sides, failed, exit_code = [], None, 0
    for name, key, commit in sides:
        side = {"side": name}
        if commit:
            side["commit"] = commit
        how = builds.get(key)
        if how != "none":
            build = {"state": "kept"} if how == "kept" else results.build(key)
            side["build"] = build
            if build["state"] == "failed" and failed is None:
                failed, exit_code = {"side": name, "phase": "build"}, build.get("exit_code") or 1
        out_sides.append(side)
    if ran:
        for side, (name, _, _) in zip(out_sides, sides):
            side["runs"] = [results.run(name, r) for r in range(1, rounds + 1)]
            for run in side["runs"]:
                if run["exit_code"] != 0 and failed is None:
                    failed = {"side": name, "phase": "run", "round": run["round"]}
                    exit_code = run["exit_code"] if run["exit_code"] is not None else 1
    summary = {"id": job, "sides": out_sides, "exit_code": exit_code, "out": results.out,
               "outcome": nsight_jobs.OK if failed is None else nsight_jobs.CODE_FAILURE}
    if failed:
        summary["failed"] = failed
    omitted = results.omitted()
    if omitted:
        summary["omitted"] = omitted
    cache = results.build_cache()
    if cache:
        summary["build_cache"] = cache
    return summary
