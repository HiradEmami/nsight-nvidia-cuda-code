# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What a Modal job phase runs in its Sandbox, and where it finds things.

The build phase runs COMPILE_COMMAND in the working directory where its source archive is
unpacked (sdk.SOURCE_DIR: spec/, runtime/ and trees/<key>/): the runtime's compile places the
trees and builds them in the compiler cache on the session's Volume (CCACHE_DIR, on
sdk.CACHE_MOUNT); the builds' records stay in the image at /nsight/build-out. The run phase runs
RUN (command) on that image.
"""
import shlex
from dataclasses import dataclass

import nsight_jobs
from nsightbrokers import jobspec

CCACHE_DIR = "/nsight-cache/ccache"  # on the session's Volume (sdk.CACHE_MOUNT)
COMPILE_COMMAND = "CCACHE_DIR=%s CCACHE_MAXSIZE=5G bash runtime/compile" % CCACHE_DIR


@dataclass
class Paths:
    """Where a job finds and leaves things in its Sandbox. The defaults are the real ones; a
    test points them into a temporary directory."""
    in_dir: str = "/nsight/in"  # the job's input, unpacked: spec/ and runtime/
    in_tar: str = "/nsight/in.tgz"  # where the input arrives (sdk.run copies it in)
    result: str = "/nsight/result.tgz"
    tools: str = nsight_jobs.TOOLS_PATH  # unpacked into the image at the pin (sdk.add_tools)


# The scripts below are `bash -c <script> nsight-job <in_dir> <tools> <out> <job> <result> <in_tar>`
# (see command): $1..$6. Before anything else a job's input is unpacked.
PREP = r"""mkdir -p "$1" && tar -xzf "$6" -C "$1" || exit 93
"""

# RUN is the core's run phase (jobspec.RUN) on the unpacked input; it leaves the result tar at
# $5.
RUN = PREP + jobspec.RUN


def command(paths, script, out, job):
    """The command of a phase running `script` whose results are named under `out`, with `job`
    the record's name."""
    return "bash -c %s nsight-job %s" % (shlex.quote(script), " ".join(
        shlex.quote(a) for a in (paths.in_dir, paths.tools, out, job, paths.result,
                                 paths.in_tar)))
