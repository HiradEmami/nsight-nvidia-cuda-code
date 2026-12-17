# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Path identity for host-side checks on paths the agent may have chosen.

Comparing path strings is not enough: on macOS realpath keeps the case it was given on a
case-insensitive APFS volume and does not resolve firmlinks (/System/Volumes/Data/Users is
/Users), so "/System/Volumes/Data" + a session clone, or a differently cased spelling of it,
compares as a different string while naming the same directory. Here a directory is its
(st_dev, st_ino): "inside" means the path or one of its ancestors IS the root; "holds" means
the path IS the root or one of the root's ancestors. Stdlib only.
"""
import os


def identity(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _chain(path):
    """`path` (made real) and each of its ancestors up to /."""
    p = os.path.realpath(path)
    while True:
        yield p
        parent = os.path.dirname(p)
        if parent == p:
            return
        p = parent


def _ids(path):
    out = []
    for p in _chain(path):
        try:
            out.append(identity(p))
        except OSError:
            pass
    return out


def inside(path, root):
    """True when `path` is `root` or below it (by identity)."""
    try:
        rid = identity(root)
    except OSError:
        return False
    return rid in _ids(path)


# macOS: the data volume is mounted here, and /Users etc. are firmlinks into it, so a root's
# directories are also reached as this prefix + the root's real path.
_FIRMLINK_DATA = "/System/Volumes/Data"


def _spellings(root):
    real = os.path.realpath(root)
    out = [real]
    alias = _FIRMLINK_DATA + real
    if not real.startswith(_FIRMLINK_DATA + "/") and os.path.isdir(_FIRMLINK_DATA) \
            and os.path.exists(alias):
        out.append(alias)
    return out


def holds(path, root):
    """True when `path` is `root` or one of its ancestors (by identity), on any spelling of
    the root's real path (the firmlink one too); or when `path` is a mount point of the
    root's own filesystem (a bind or volume mount that contains it under another name)."""
    try:
        pid = identity(path)
    except OSError:
        return False
    for spelling in _spellings(root):
        if pid in _ids(spelling):
            return True
    try:
        if os.path.ismount(path) and os.stat(path).st_dev == os.stat(root).st_dev:
            return True
    except OSError:
        pass
    return False


def refused(path, roots, home=None):
    """Why `path` may not be used as a host directory the agent's work reaches (a mount, the
    repository accept fetches into), or None. `roots` are the agent-writable trees and the
    host's own records (the sessions dir, NSIGHT_HOME): the path may be neither inside nor an
    ancestor of any. Never / nor the operator's home."""
    try:
        pid = identity(path)
    except OSError as e:
        return "cannot stat it (%s)" % e.strerror
    if pid == identity("/"):
        return "it is /"
    if home:
        try:
            if pid == identity(home):
                return "it is your home directory"
        except OSError:
            pass
    for root in roots:
        if not root:
            continue
        if inside(path, root):
            return "it is inside %s" % root
        if holds(path, root):
            return "it holds %s" % root
    return None


def mount_refused(host, clone, nsight_home):
    """Why the broker of the session whose clone is `clone` may not give its jobs `host`
    (a host mount from the session's record), or None: an existing directory, not /, not the
    operator's home, neither inside nor holding the clone, the sessions directory
    ($NSIGHT_SESSIONS, default ~/.nsight-sessions) or NSIGHT_HOME."""
    if not isinstance(host, str) or not os.path.isdir(host):
        return "it is not an existing directory"
    sessions = os.environ.get("NSIGHT_SESSIONS") or os.path.expanduser("~/.nsight-sessions")
    roots = [str(clone), sessions, str(nsight_home)]
    return refused(host, [r for r in roots if os.path.exists(r)],
                   home=os.path.expanduser("~"))
