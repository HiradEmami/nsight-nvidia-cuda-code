# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The job request every broker takes, checked the same way on every kind.

  {"op": "submit",
   "trees": [{"commit": SHA}, ...] | [{"workspace": DIR}] | [{}],
   "inputs": [PATH, ...],            untracked paths, with the working tree ([{}]) only
   "build": TEXT | null,              commands.build
   "run": {"argv": [...]} | {"shell": TEXT} | null,
   "rounds": N,                       1.., with a run
   "out": DIR,                        the results, relative to the clone
   "time_min": N}                     optional, within the kind's limit

check_request returns the request normalized ({"trees", "inputs", "build", "argv", "rounds",
"out", "time_min"}; argv is None for a build alone, a shell command becomes
["bash", "-c", TEXT]) or raises BadRequest. A commit must exist in the clone; nsight-run resolves
a ref to its full sha before it sends it. host_mounts returns the operator's host mounts a job
gets, read from the host's record of the session, each kind adding only its own limits. A leaf
above wire and validate.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import nsight_hostrec
import nsight_clonegit
import nsight_jobs
import nsight_pathid

from .wire import BadRequest

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# A job's output directory, relative to the job's root.
OUT_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,7}$")
# The most sides one job compares, and the most rounds it runs them.
MAX_SIDES = 8
MAX_ROUNDS = 50
# The longest build or shell command text.
MAX_COMMAND_BYTES = 1 << 16


def in_artifacts(rel):
    """Whether `rel` is inside an artifact directory, .nsight/artifacts/<dir>/...: the one part
    of .nsight a job may take its tree from or write its results to."""
    parts = rel.split("/")
    return parts[:2] == [".nsight", "artifacts"] and len(parts) > 2 and all(parts[2:])


def check_out(root, out):
    """Check a job request's output directory against the session at `root`. Raises
    ValueError with the text the agent sees."""
    if not isinstance(out, str) or not OUT_RE.fullmatch(out) or ".." in out.split("/") \
            or (out.split("/")[0] in (".git", ".nsight") and not in_artifacts(out)):
        raise ValueError("--out must be a directory of the session, outside .git and outside "
                         ".nsight but for an artifact directory (.nsight/artifacts/<dir>)")
    if out.startswith("-"):
        raise ValueError("--out must not start with '-': %s" % out)
    nsight_jobs.check_no_symlink_dirs(root, out + "/x")
    # The output directory is never sent, so it must not hold the job's own files. Four names
    # are listed: the message names three, and "..." for more.
    tracked = nsight_clonegit.git_names(root, ["ls-files", "-z", "--", out], 3)
    if tracked:
        raise ValueError(
            "--out %s holds files git tracks (%s), and the output directory is never "
            "sent to the job; use a directory of its own, such as out/ or build/"
            % (out, ", ".join(tracked[:3]) + (", ..." if len(tracked) > 3 else "")))


def _command(text, what):
    if not isinstance(text, str) or not text.strip():
        raise BadRequest("%s must be a non-empty command" % what)
    if len(text.encode()) > MAX_COMMAND_BYTES:
        raise BadRequest("%s is longer than %d bytes; put it in a script" % (what, MAX_COMMAND_BYTES))
    return text


def _commit_exists(clone, sha):
    try:
        proc = subprocess.run(nsight_clonegit.git_cmd(clone, "cat-file", "-e", sha + "^{commit}"),
                              env=nsight_clonegit.git_env(clone), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=nsight_clonegit.GIT_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def check_trees(trees, inputs, clone):
    if not isinstance(trees, list) or not trees or len(trees) > MAX_SIDES:
        raise BadRequest("trees must list 1 to %d trees" % MAX_SIDES)
    out = []
    for tree in trees:
        if not isinstance(tree, dict) or len(tree) > 1 or set(tree) - {"commit", "workspace"}:
            raise BadRequest("a tree is {}, {\"commit\": SHA} or {\"workspace\": DIR}: %r"
                             % (tree,))
        if "commit" in tree:
            sha = tree["commit"]
            if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
                raise BadRequest("a commit is its full sha: %r" % (sha,))
            if not _commit_exists(clone, sha):
                raise BadRequest("commit %s is not in the session's repository" % sha)
            out.append({"commit": sha})
        elif "workspace" in tree:
            try:
                rel = nsight_jobs.check_relpath(tree["workspace"])
                nsight_jobs.check_no_symlink_dirs(clone, rel + "/x")
            except (TypeError, ValueError) as e:
                raise BadRequest("workspace: %s" % e)
            if (rel.split("/")[0] in (".git", ".nsight") and not in_artifacts(rel)) \
                    or not (clone / rel).is_dir():
                raise BadRequest("a workspace is a directory of the session, outside .git and "
                                 "outside .nsight but for an artifact directory "
                                 "(.nsight/artifacts/<dir>): %s" % rel)
            out.append({"workspace": rel})
        else:
            out.append({})
    plain = [t for t in out if "commit" not in t]
    if plain and len(out) > 1:
        raise BadRequest("the working tree or a workspace is a job's only tree; compare "
                         "commits instead")
    if inputs and out != [{}]:
        raise BadRequest("inputs go with the working tree only")
    return out


def check_request(request, clone):
    inputs = request.get("inputs", [])
    if not isinstance(inputs, list) or not all(isinstance(i, str) for i in inputs):
        raise BadRequest("inputs must be a list of paths")
    trees = check_trees(request.get("trees"), inputs, clone)
    build = request.get("build")
    if build is not None:
        build = _command(build, "build")
    run = request.get("run")
    argv = None
    if run is not None:
        if not isinstance(run, dict) or len(run) != 1:
            raise BadRequest("run is {\"argv\": [...]} or {\"shell\": TEXT}")
        if "argv" in run:
            argv = run["argv"]
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
                raise BadRequest("run.argv must be a non-empty list of strings")
        elif "shell" in run:
            argv = ["bash", "-c", _command(run["shell"], "run.shell")]
        else:
            raise BadRequest("run is {\"argv\": [...]} or {\"shell\": TEXT}")
    if build is None and argv is None:
        raise BadRequest("a job builds, runs or both")
    rounds = request.get("rounds", 1)
    if type(rounds) is not int or not 1 <= rounds <= MAX_ROUNDS:
        raise BadRequest("rounds must be 1 to %d" % MAX_ROUNDS)
    if rounds > 1 and argv is None:
        raise BadRequest("rounds go with a run")
    out = request.get("out", "out")
    try:
        check_out(clone, out)
    except ValueError as e:
        raise BadRequest(str(e))
    time_min = request.get("time_min")
    if time_min is not None and (type(time_min) is not int or time_min < 1):
        raise BadRequest("time_min must be a positive number of minutes")
    return {"trees": trees, "inputs": inputs, "build": build, "argv": argv, "rounds": rounds,
            "out": out, "time_min": time_min}


def recorded_mounts(host_json, session):
    """The operator's host mounts, [(host path, container path)], from the session's host record
    `host_json` (never the clone's copy, which the agent can replace); [] when there is none or
    it is unreadable. BadRequest saying what the operator fixes when a mount in it is invalid."""
    try:
        meta = json.loads(Path(host_json).read_text())  # nsight-lint: ok validated just below
    except (OSError, ValueError):
        return []
    # Every field through nsight_hostrec: the operator may have edited the record by hand.
    rec = nsight_hostrec.load(session, rec=meta if isinstance(meta, dict) else {})
    if rec.get("mount_errors"):
        raise BadRequest("the session's host %s; the operator fixes it in %s"
                         % (nsight_jobs.one_line(rec["mount_errors"][0]), host_json))
    return [(m["host"], m["container"]) for m in rec.get("mounts", [])]


def host_mounts(host_json, session, clone, nsight_home):
    """The host mounts a job of the session whose clone is `clone` gets, [(real host path,
    container path)]: recorded_mounts, each refused when it is in or around the agent's reach
    (or /, or home) or not a directory."""
    checked = []
    for host, container in recorded_mounts(host_json, session):
        why = nsight_pathid.mount_refused(host, clone, nsight_home)
        if why:
            raise BadRequest("the session's host mount %s is refused: %s; the operator fixes "
                             "it in %s" % (nsight_jobs.one_line(host), why, host_json))
        checked.append((os.path.realpath(host), container))
    return checked
