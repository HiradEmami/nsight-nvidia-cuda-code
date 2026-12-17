# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Sourced by `build` and `run`: where the job finds things, the spec, and the environment
# both phases give a command.
#
# In the job's container (every kind lays it out the same way):
#   /opt/nsight-runtime     these scripts
#   /nsight/spec            the job's spec, one file per field, written by the broker
#   /nsight/builds/<key>    each tree, at a path its build key names
#   /nsight/out             the job's results; its record under .nsight-job/<job>/
#   /tmp/.nsight-cache      the session's compiler cache
#   /opt/nsight-tools       the tools bundle
# NSIGHT_RT_SPEC, NSIGHT_RT_BUILDS, NSIGHT_RT_OUT, NSIGHT_RT_CACHE and NSIGHT_RT_TOOLS move them, and
# NSIGHT_RT_CCACHE_BIN the compiler wrappers' directory, /tmp/nsight-ccache-bin (a kind whose
# container is laid out otherwise, and the tests, which run the scripts outside one).
# NSIGHT_RT_CCACHE=provided: the substrate's compiler cache is already set up; the runtime adds
# only its path settings.
# NSIGHT_RT_TEGRA=1: the job's libcuda is the host's, injected into one of the directories
# NSIGHT_RT_DRIVER_DIRS names (colon-separated, the first that has it wins).

SPEC=${NSIGHT_RT_SPEC:-/nsight/spec}
BUILDS=${NSIGHT_RT_BUILDS:-/nsight/builds}
OUT=${NSIGHT_RT_OUT:-/nsight/out}
CACHE=${NSIGHT_RT_CACHE:-/tmp/.nsight-cache}
TOOLS=${NSIGHT_RT_TOOLS:-/opt/nsight-tools}

# Tegra releases use different injected-driver layouts; keep image compat shims behind them.
setup_cuda_driver() {
    local dir
    for dir in "$@"; do
        if [ -r "$dir/libcuda.so.1" ]; then
            export LD_LIBRARY_PATH="$dir${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
            return 0
        fi
    done
    printf 'nsight: injected Tegra libcuda.so.1 is missing; check the host CDI spec.\n' >&2
    return 1
}
if [ "${NSIGHT_RT_TEGRA:-}" = 1 ]; then
    IFS=: read -ra driver_dirs <<< "${NSIGHT_RT_DRIVER_DIRS:-/usr/lib/aarch64-linux-gnu/nvidia:/usr/lib/aarch64-linux-gnu/tegra:/opt/nvidia/l4t-gpu-libs/openrm}"
    setup_cuda_driver "${driver_dirs[@]}" || exit 1
fi

# A spec field: the file's content, or $2 when the broker wrote none.
field() {
    if [ -f "$SPEC/$1" ]; then cat -- "$SPEC/$1"; else printf '%s' "${2:-}"; fi
}

JOB=$(field job)
RECORD=$OUT/.nsight-job/$JOB

now() { date +%s.%N; }
since() { awk -v a="$1" -v b="$(now)" 'BEGIN { printf "%.3f\n", b - a }'; }

# The environment of every command, in either phase: the tools bundle first on PATH, the
# substrate's facts, and the compilers on PATH run through ccache in the session's cache
# (NSIGHT_RT_CCACHE=provided: in the cache the substrate set up).
setup_env() {
    if [ -d "$TOOLS/bin" ]; then export PATH="$TOOLS/bin:$PATH"; fi
    # The broker's count; else the substrate's allocation (NSIGHT_RT_CPUS: a sandbox shows every
    # core of a shared node); else what nproc sees.
    export NSIGHT_JOB_CPUS
    NSIGHT_JOB_CPUS=$(field cpus "${NSIGHT_RT_CPUS:-$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)}")
    local arch
    arch=$(field cuda_arch)
    if [ -n "$arch" ]; then export NSIGHT_CUDA_ARCH=$arch; fi
    arch=$(field cpu_arch)
    if [ -n "$arch" ]; then export NSIGHT_CPU_ARCH=$arch; fi
    command -v ccache >/dev/null 2>&1 || return 0
    export CCACHE_BASEDIR=$BUILDS CCACHE_NOHASHDIR=1
    # A substrate that provides its own compiler cache has set up where it keeps it; the
    # compilers still go through it below.
    if [ "${NSIGHT_RT_CCACHE:-}" != provided ]; then
        export CCACHE_DIR=$CACHE/ccache
        CCACHE_MAXSIZE=$(field ccache_maxsize 1G)
        export CCACHE_MAXSIZE
    fi
    # A script named after each compiler, first on PATH, runs it through ccache. Each takes
    # its real compiler's time: ccache keys an nvcc compile on the size and time of the host
    # compilers on PATH, which are these scripts.
    local links=${NSIGHT_RT_CCACHE_BIN:-/tmp/nsight-ccache-bin} c real
    mkdir -p "$links"
    for c in nvcc gcc g++ cc c++ clang clang++; do
        real=$(command -v "$c") || continue
        printf '#!/bin/sh\nexec %s %s "$@"\n' "$(command -v ccache)" "$real" > "$links/$c"
        chmod +x "$links/$c"
        touch -r "$real" "$links/$c"
    done
    export PATH="$links:$PATH"
    # The compilers already go through ccache: a launcher a substrate set for CMake would
    # run each compile through it twice.
    unset CMAKE_C_COMPILER_LAUNCHER CMAKE_CXX_COMPILER_LAUNCHER CMAKE_CUDA_COMPILER_LAUNCHER
}

# Cut the log $1 to its last spec/log_bytes bytes, behind a line that says how many before them
# are cut. A log no longer, or a spec without log_bytes, stays whole.
trim_log() {
    local cap size
    cap=$(field log_bytes 0)
    [ "$cap" -gt 0 ] || return 0
    size=$(($(wc -c < "$1")))
    [ "$size" -gt "$cap" ] || return 0
    { printf '[nsight: the first %s bytes of this log are cut; its last %s follow]\n' \
          $((size - cap)) "$cap"
      tail -c "$cap" -- "$1"; } > "$1.cut" && mv -f -- "$1.cut" "$1"
}

# ccache's counters for one phase ($1: build or run), beside the job's record.
save_ccache_stats() {
    if command -v ccache >/dev/null 2>&1; then
        ccache --print-stats > "$RECORD/ccache-stats-$1" 2>/dev/null \
            || rm -f "$RECORD/ccache-stats-$1"
    fi
}
