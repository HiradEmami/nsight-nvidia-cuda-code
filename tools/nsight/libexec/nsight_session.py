# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Facts about a session that read its clone and the host's files for it: where its Claude Code
transcripts are, when it was last active, whether its clone has uncommitted changes.

The clone is the agent's: git on it is hardened (nsight_clonegit) and its files are read without
following a link (nsight_safefs). Stdlib only.
"""
import os
import stat
import subprocess
import time
from datetime import datetime

import nsight_hostrec
import nsight_clonegit
import nsight_safefs

# The clone's path inside the agent container: Claude Code names a project's transcript
# directory after its working directory there.
CONTAINER_SESSIONS = "/home/nsight-user/.nsight-sessions"


def projects_dir(name):
    """The host directory holding session `name`'s Claude Code transcripts."""
    slug = ("%s/%s" % (CONTAINER_SESSIONS, name)).replace("/", "-").replace(".", "-")
    return nsight_hostrec.nsight_home() / "projects" / slug


def _git(clone, *args):
    try:
        return subprocess.run(nsight_clonegit.git_cmd(clone, *args), env=nsight_clonegit.git_env(clone),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=nsight_clonegit.GIT_TIMEOUT_S)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None  # no usable git (nsight_clonegit refuses one too old), or it did not finish


def created(rec):
    """Epoch seconds of the host record's `created`, or None."""
    try:
        return datetime.fromisoformat(rec["created"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        return None


def _newest_transcript(name):
    try:
        entries = list(os.scandir(projects_dir(name)))
    except OSError:
        return None
    times = [e.stat(follow_symlinks=False).st_mtime for e in entries
             if e.name.endswith(".jsonl") and e.is_file(follow_symlinks=False)]
    return max(times) if times else None


def _clone_file_mtime(clone, rel):
    try:
        root = nsight_safefs.open_root(clone)
    except ValueError:
        return None
    try:
        parts = rel.split("/")
        dfd = nsight_safefs.walk_dir(root, parts[:-1])
        try:
            st = os.stat(parts[-1], dir_fd=dfd, follow_symlinks=False)
        finally:
            os.close(dfd)
        return st.st_mtime if stat.S_ISREG(st.st_mode) else None
    except (ValueError, OSError):
        return None
    finally:
        os.close(root)


def _session_commit(clone, base):
    """The commit time of the newest commit the session made above its base, or None."""
    if not base:
        return None
    done = _git(clone, "log", "-1", "--format=%ct", "%s..HEAD" % base, "--")
    try:
        return float(done.stdout.strip()) if done and done.returncode == 0 else None
    except ValueError:
        return None


def last_active(name, clone=None, rec=None):
    """Epoch seconds of session `name`'s last activity: the latest of its creation, its newest
    transcript, its event log and the newest commit it made above its base — never later
    than now. The source repository's own commits are not activity of the session. None when
    nothing records a time."""
    clone = nsight_hostrec.sessions_dir() / name if clone is None else clone
    rec = nsight_hostrec.load(name) if rec is None else rec
    times = [t for t in (created(rec), _newest_transcript(name),
                         _clone_file_mtime(clone, ".nsight/events.jsonl"),
                         _session_commit(clone, rec.get("base"))) if t is not None]
    if not times:
        try:
            times = [os.lstat(clone).st_mtime]  # nsight-lint: ok the clone directory's own mtime
        except OSError:
            return None
    return min(max(times), time.time())


def changes(clone):
    """"none" (no git repository: a clone that never completed), "clean", "dirty", or
    "unchecked" when git could not say. The caller makes sure the agent is not running: a
    running agent could rewrite the clone's config while git reads it."""
    if not os.path.lexists(os.path.join(clone, ".git")):
        return "none"
    done = _git(clone, "status", "--porcelain")
    if done is None or done.returncode != 0:
        return "unchecked"
    return "dirty" if done.stdout.strip() else "clean"
