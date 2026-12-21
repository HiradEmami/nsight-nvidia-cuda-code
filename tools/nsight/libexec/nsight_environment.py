#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A session's environment: the registry image every job of the session runs in.

The environment is one image reference that names its registry
(nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04). The operator builds and pushes images outside
Nsight AI Agent. Every pin fetches what the reference names then, and the session's jobs run that until
the next pin: each substrate's broker pulls, fetches or copies it.

The host records it per session in $NSIGHT_HOME/sessions/NAME/environment.json (0600, written by
the host only, mounted read-only into the agent at .nsight/environment.json, and rewritten in
place by nsight_hostrec.rewrite so that mount sees a change and a reader sees a whole document):
  {"reference": REF, "tools": KEY}
where KEY is the tools bundle every job gets beside the image (make build's current
one when the environment was set).

Host only, used by `nsight session create` and `nsight session config <name> set environment`:
  nsight_environment.py check REF
      Refuse a reference that does not name its registry.
  nsight_environment.py resolve REF
      Refuse a reference its registry says does not exist, or one the host has no login for.
      A registry that cannot be reached only warns: the first job pulls the image then.
  nsight_environment.py record NAME REF
      Write the session's record.
  nsight_environment.py stale NAME
      Say on stderr when the session's tools bundle is not make build's current one.

Exit status: 0 done; 1 refused or failed (the message says why); 2 usage.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import nsight_hostrec
import nsight_jobs

NSIGHT_HOME = nsight_hostrec.nsight_home()
# registry/path[:tag][@sha256:digest], the registry a host name (a dot or a port in it).
REFERENCE_RE = re.compile(
    r"^(?P<registry>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*(?::[0-9]+)?)/"
    r"(?P<repo>[a-z0-9]+(?:[._-]+[a-z0-9]+)*(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)*)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$")


class Refused(Exception):
    pass


def parse(ref):
    """The reference's parts {registry, repo, tag, digest}; refuses one without a registry."""
    m = REFERENCE_RE.fullmatch(ref or "") if isinstance(ref, str) else None
    if not m or not ("." in m["registry"] or ":" in m["registry"]) \
            or m["registry"].split(":")[0] == "localhost":
        raise Refused("%r is not a registry image reference; the environment names its registry, "
                      "e.g. nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04 or "
                      "docker.io/library/ubuntu:24.04 (build and push your own image first)"
                      % (ref,))
    return m.groupdict()


MISSING_RE = re.compile(r"manifest unknown|name unknown|\b404\b")
DENIED_RE = re.compile(r"denied|unauthorized|authentication required|\b40[13]\b")


def resolve(ref, run=subprocess.run, timeout=30):
    """Ask the registry about REF through the host's podman (its login, nothing pulled).
    Returns (verdict, what podman said): "ok", "missing" (no such tag or repository),
    "denied" (a private image, no login for it, or a repository that does not exist: registries
    answer all three alike) or "unchecked" (the registry or podman could not answer)."""
    try:
        done = run(["podman", "manifest", "inspect", ref], capture_output=True, text=True,
                   timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return "unchecked", str(e) or type(e).__name__
    if done.returncode == 0:
        return "ok", ""
    said = (done.stderr or "").strip().splitlines()
    said = (said[-1] if said else "") or "podman exited %d" % done.returncode
    low = said.lower()
    if MISSING_RE.search(low):
        return "missing", said
    if DENIED_RE.search(low):
        return "denied", said
    return "unchecked", said


def check_resolves(ref):
    """Refuse a reference that does not resolve; warn when that could not be told."""
    verdict, said = resolve(ref)
    if verdict == "missing":
        raise Refused("%s does not exist (%s); check the reference" % (ref, said))
    if verdict == "denied":
        registry = parse(ref)["registry"]
        raise Refused("the registry refused %s (%s); if it is private, run `podman login %s` and "
                      "try again, otherwise check the reference. To skip this check (the image is "
                      "pulled with other credentials), pass --no-image-check"
                      % (ref, said, registry))
    if verdict == "unchecked":
        print("nsight: warning: could not check %s (%s); it is pulled when the first job runs"
              % (ref, said), file=sys.stderr)


def current_tools(nsight_home):
    """The key of make build's current tools bundle ($NSIGHT_HOME/tools/current.json), or None."""
    try:
        key = json.loads((Path(nsight_home) / "tools" / "current.json").read_text()).get("key")
    except (OSError, ValueError, AttributeError):
        return None
    return key if isinstance(key, str) and nsight_jobs.TOOLS_KEY_RE.fullmatch(key) else None


def write_record(nsight_home, session, ref):
    """Record REF as the session's environment, with make build's current tools bundle."""
    parse(ref)
    record = {"reference": ref}
    key = current_tools(nsight_home)
    if key:
        record["tools"] = key
    path = Path(nsight_home) / "sessions" / session / "environment.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        nsight_hostrec.rewrite(fd, os.fstat(fd).st_size,
                            (json.dumps(record, indent=2, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)
    return record


def warn_stale(nsight_home, session):
    """Say on stderr how to move the session to the current tools bundle when its record names
    another one."""
    try:
        record = json.loads((Path(nsight_home) / "sessions" / session / "environment.json").read_text())
    except (OSError, ValueError):
        return
    current = current_tools(nsight_home)
    if isinstance(record, dict) and record.get("tools") and current and record["tools"] != current:
        print("nsight: %s's jobs get the tools bundle %s; the current one is %s. To move it: "
              "nsight session config %s set environment %s"
              % (session, record["tools"], current, session, record.get("reference", "<image>")),
              file=sys.stderr)


def main(argv):
    if len(argv) == 2 and argv[0] == "check":
        cmd = lambda: parse(argv[1])  # noqa: E731
    elif len(argv) == 2 and argv[0] == "resolve":
        cmd = lambda: check_resolves(argv[1])  # noqa: E731
    elif len(argv) == 3 and argv[0] == "record":
        cmd = lambda: write_record(NSIGHT_HOME, argv[1], argv[2])  # noqa: E731
    elif len(argv) == 2 and argv[0] == "stale":
        cmd = lambda: warn_stale(NSIGHT_HOME, argv[1])  # noqa: E731
    else:
        print(__doc__.split("Host only")[1].strip(), file=sys.stderr)
        return 2
    try:
        cmd()
    except (Refused, OSError) as e:
        print("nsight: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
