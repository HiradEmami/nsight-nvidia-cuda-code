# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Nsight AI Agent job format, shared by nsight-run and every broker: the names on the wire between
them, a job's outcomes and causes, where a job finds the build cache and the tools bundle,
and text made safe to print.
"""
import re
from pathlib import Path, PurePosixPath

JOB_DIR = ".nsight-job"

# The wire between an agent's nsight-run and a host broker: the definition of what both sides
# name. nsight-run and every broker import these names from here, so neither side repeats them.
JOB_ID_RE = re.compile(r"^j\d{4,}$")
# A tools bundle's key.
TOOLS_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
# Outcome of one job, as the agent sees it.
OK = "ok"
CODE_FAILURE = "code_failure"
INFRA_FAILURE = "infra_failure"
REJECTED = "rejected"

# The refusal code a broker answers when the substrate's spend has reached its cost budget:
# the job is declined at submit, and is not sent again unless the operator raises the budget.
OVER_BUDGET = "over_budget"

# Exit status of `nsight-run run` for outcomes that are not the workload's own exit code.
EXIT_INFRA = 75
EXIT_REJECTED = 76
EXIT_OVER_BUDGET = 80

# Why a job did not end as its command left it: a finished summary's "cause", beside the
# outcome and exit code it sets. None (no cause) is a job whose phases ran to their end: its
# outcome is OK or CODE_FAILURE, by the command's own status.
CAUSE_CODE = "code"                    # the build or the command failed
CAUSE_TIME_LIMIT = "time_limit"        # a phase reached its time limit and was stopped
CAUSE_NEVER_STARTED = "never_started"  # it waited as long as the substrate allows to start
CAUSE_STOPPED_AT_LIMIT = "stopped_at_limit"  # it outgrew a limit (output, disk) and was stopped
CAUSE_BROKER_STOPPING = "broker_stopping"    # the broker stopped (or restarted) under it
CAUSE_INFRA = "infra"                  # the substrate failed; the command may never have run
CAUSE_REJECTED = "rejected"            # the request was refused before anything ran

# Where every job finds the session's build cache.
CACHE_PATH = "/tmp/.nsight-cache"

# Where every job finds Nsight AI Agent's tools bundle (Nsight Systems and Nsight Compute at the
# agent's versions, ccache): mounted beside the session's environment, never part of it;
# the job runtime puts its bin/ ahead of the image's own.
TOOLS_PATH = "/opt/nsight-tools"


class ProtocolError(Exception):
    """A response or a result tar could not be parsed or unpacked."""


def check_relpath(rel):
    """Reject absolute paths and `..`; return the normalized relative path."""
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or ".." in p.parts:
        raise ValueError("not a relative path inside the workspace: %r" % rel)
    return str(p)


# Characters that change how text around them reads without showing themselves: DEL, C1,
# the Arabic letter mark, zero-width and directional marks, line and paragraph separators,
# bidi embeddings and isolates, invisible operators, BOM. one_line and terminal_safe escape
# these and the C0 controls; this is the one copy (nsight-summary and nsight-session-config use it).
_INVISIBLE = "\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
_CONTROL = re.compile("[\x00-\x1f" + _INVISIBLE + "]")


def _escape(m):
    c = ord(m.group())
    return "\\x%02x" % c if c < 0x100 else "\\u%04x" % c


def one_line(text):
    """`text` (which may carry the agent's words: a path, a name) safe to write as one line
    of a file or a terminal: every control, C1, zero-width or bidi character escaped."""
    return _CONTROL.sub(_escape, str(text))


# Text the agent wrote, printed to the operator's terminal: escape sequences (CSI, OSC, any
# ESC x) are removed whole, and every other control (C0 but tab and newline) and invisible
# character is shown escaped, so none reaches the terminal as itself.
_ESC_SEQ = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)?|[PX^_][^\x1b]*(\x1b\\)?|.?)",
                      re.S)
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f" + _INVISIBLE + "]")


def terminal_safe(text):
    return _UNSAFE.sub(_escape, _ESC_SEQ.sub("", str(text)))


class TerminalSafeStream:
    """A text stream that writes terminal_safe(text) to `stream`."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        return self._stream.write(terminal_safe(text))

    def __getattr__(self, name):
        return getattr(self._stream, name)


def check_no_symlink_dirs(root, rel):
    """Raise if any directory between `root` and `rel` is a symlink.

    Reading or writing `root/rel` then cannot leave `root`, whatever the session
    has placed in its tree. The final component itself is not checked."""
    path = Path(root)
    for part in PurePosixPath(rel).parts[:-1]:
        path = path / part
        if path.is_symlink():
            raise ValueError("path goes through a symlinked directory: %s" % rel)
