#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Regression test: a local job's run-phase container has no network, no capabilities, and sees
# only what the local substrate mounts.
#
# Runs the `podman run` argv the local substrate builds for a run phase
# (nsight_local.podman's phase_command and runtime_mounts, called through python; the script
# builds the kept-build overlay and the data mount itself, as Local.phase does) without a GPU
# device, on the job runtime (nsightbrokers/runtime/run), and
# checks from inside the job: no network at all, no capabilities, only the substrate's mounts
# from the host, read-only spec, runtime, data and tools, a private copy of its kept build, its
# container's own writable layer as root (the GPU's CDI hooks write it) with sized tmpfs scratch,
# only the image's environment, podman's own time limit, no second copy of the job's output in
# podman's log store, and the run's record (<record>/runs/tree/r1/{rc,log}). It also builds two
# throwaway images FROM the image (removed at the end): one keeping 300 MiB in /root (the job's
# $HOME tmpfs is filled from it and sized at pin) and one whose USER is not root (the job still
# runs as container root), and a third that declares a VOLUME (the job must not get it as a
# writable volume).
#
#   integrations/local/tests/job-isolation-test.sh
#   NSIGHT_JOB_IMAGE=my-cuda-image NSIGHT_JOB_PODMAN=/usr/bin/podman integrations/local/tests/job-isolation-test.sh
#
# The image needs bash, coreutils (timeout, dd), awk and getent (any CUDA devel image has
# them). Needs rootless podman and GNU timeout (coreutils; gtimeout on macOS), not a GPU or
# network. Runs with bash 3.2. Not run by tests/run: it starts real containers.
set -uo pipefail

TIMEOUT=$(command -v timeout || command -v gtimeout) \
    || { echo "needs GNU timeout (coreutils; on macOS: brew install coreutils)"; exit 1; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST="$HERE/../host"
LIBEXEC="$HERE/../../../libexec"
IMAGE="${NSIGHT_JOB_IMAGE:-nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04}"
PODMAN="${NSIGHT_JOB_PODMAN:-podman}"
TAG="nsight-jobiso-$$"
KEY=0123456789abcdef01234567
WORK="$(mktemp -d)"
NAMES=(); IMAGES=()
PASS=0; FAIL=0
_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }
_info() { echo "INFO  $1"; }
_check() { if eval "$1"; then _pass "$2"; else _fail "$2${3:+ ($3)}"; fi; }
_cleanup() {
    local n
    [ -n "${BG:-}" ] && kill "$BG" 2>/dev/null
    for n in ${NAMES[@]+"${NAMES[@]}"}; do "$TIMEOUT" 60 "$PODMAN" rm -f "$n" >/dev/null 2>&1; done
    for n in ${IMAGES[@]+"${IMAGES[@]}"}; do "$TIMEOUT" 120 "$PODMAN" rmi -f "$n" >/dev/null 2>&1; done
    chmod -R u+rwX "$WORK" 2>/dev/null
    rm -rf "$WORK"
}
trap _cleanup EXIT

# A credential-shaped proxy setting in podman's own environment: none of it may reach a job.
PROXY_ENV=(HTTPS_PROXY=http://nsight:sekret@proxy.invalid:3128 https_proxy=http://nsight:sekret@proxy.invalid:3128
           HTTP_PROXY=http://nsight:sekret@proxy.invalid:3128 http_proxy=http://nsight:sekret@proxy.invalid:3128
           ALL_PROXY=http://nsight:sekret@proxy.invalid:3128 NO_PROXY=localhost)
DATA_PATH=/mnt/nsight-data
MEMORY=512m
PIDS=4096

mkdir -p "$WORK/build/$KEY" "$WORK/cache" "$WORK/data" "$WORK/tools/bin"
echo data > "$WORK/data/input.txt"
printf '#!/bin/sh\necho tool\n' > "$WORK/tools/bin/nsight-hello"
chmod +x "$WORK/tools/bin/nsight-hello"

# The substrate's argv builders, called through python (bash 3.2 cannot hold a heredoc in a
# process substitution, so the helper is a file). `job` writes a run phase's spec for the
# command (fresh results) and prints the phase's argv NUL-separated; `paths` prints the
# container's layout; `home` the pin's /root measure; `memory` the broker's default cap.
cat > "$WORK/argv.py" <<'PY'
import shutil, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from nsightbrokers import jobspec
from nsight_local import broker, podman
what, args = sys.argv[3], sys.argv[4:]
if what == "paths":
    print(jobspec.BUILDS, jobspec.OUT, jobspec.SPEC, jobspec.RUNTIME, jobspec.CACHE, jobspec.TOOLS)
    sys.exit(0)
if what == "memory":
    print(broker.memory_option(None) or "")
    sys.exit(0)
if what == "home":
    pod, name, image = args
    cmd = podman.home_size_command(podman=pod, name=name, image=image)
else:
    work, data, memory, pids, image, home_kib, pod, name, key, timeout_s = args[:10]
    work = Path(work)
    if memory == "DEFAULT":  # the cap the broker's main() gives every job by default
        memory = broker.memory_option(None)
    res, spec = work / "res" / name, work / "spec" / name
    for d in (res, spec):
        shutil.rmtree(d, ignore_errors=True)
    res.mkdir(parents=True)
    jobspec.write_spec(spec, job=name, sides=[("tree", key)], argv=args[10:], rounds=1,
                       limit_bytes=1 << 30, cpus=2, cuda_arch="90", ccache_maxsize="512M")
    mounts = [(str(work / "build" / key), "%s/%s" % (jobspec.BUILDS, key), "O")]
    mounts += podman.runtime_mounts(str(res), str(spec), str(work / "tools"),
                                    str(work / "cache"))
    mounts += [(str(work / "data"), data, "ro")]
    cmd = podman.phase_command(podman=pod, name=name, image=image, device=None, mounts=mounts,
                               pids_limit=int(pids), memory=memory, timeout_s=int(timeout_s),
                               home_kib=int(home_kib), entry="run")
sys.stdout.write("".join(a + "\0" for a in cmd))
PY

read -r BUILDS_PATH OUT_PATH SPEC_PATH RUNTIME_PATH CACHE_PATH TOOLS_PATH < <(
    python3 "$WORK/argv.py" "$HOST" "$LIBEXEC" paths) \
    || { echo "cannot import the local substrate from $HOST"; exit 1; }
TREE_PATH=$BUILDS_PATH/$KEY

JOB_IMAGE=$IMAGE
HOME_KIB=0
build() {   # build <podman> <name> <timeout_s> <argv...>: JOB=(the substrate's run-phase argv
            # for JOB_IMAGE, its /root measured as HOME_KIB)
    local a pod=$1 name=$2 timeout_s=$3
    shift 3
    JOB=()
    while IFS= read -r -d '' a; do JOB+=("$a"); done < <(python3 "$WORK/argv.py" "$HOST" "$LIBEXEC" job \
        "$WORK" "$DATA_PATH" "$MEMORY" "$PIDS" "$JOB_IMAGE" "$HOME_KIB" "$pod" "$name" "$KEY" \
        "$timeout_s" "$@")
    NAMES+=("$name")
}

run() {     # run <name> <timeout_s> <argv...>: run the job; RC (podman's exit status)
    build "$PODMAN" "$@"
    [ "${#JOB[@]}" -gt 0 ] || { RC=99; return; }
    env "${PROXY_ENV[@]}" "$TIMEOUT" $(( $2 + 120 )) "${JOB[@]}" >"$WORK/stdout" 2>"$WORK/stderr"
    RC=$?
}
HOME_N=0
measure_home() {   # measure_home <image>: HOME_KIB, as the pin measures it
    local cmd=() a name
    HOME_N=$((HOME_N + 1)); name="$TAG-home$HOME_N"   # never a name an earlier call left
    while IFS= read -r -d '' a; do cmd+=("$a"); done < <(python3 "$WORK/argv.py" "$HOST" "$LIBEXEC" home \
        "$PODMAN" "$name" "$1")
    NAMES+=("$name")
    [ "${#cmd[@]}" -gt 0 ] || return 1
    HOME_KIB=$("$TIMEOUT" 120 "${cmd[@]}" 2>/dev/null | awk 'NR == 1 { print $1 }')
    [[ "$HOME_KIB" =~ ^[0-9]+$ ]]
}
record() { echo "$WORK/res/$1/.nsight-job/$1/runs/tree/r1"; }   # record <name>: the run's record
log_of() { cat "$(record "$1")/log" 2>/dev/null; }
rc_of() { cat "$(record "$1")/rc" 2>/dev/null; }
val() { printf '%s\n' "$PROBE" | awk -v k="$1=" 'index($0, k) == 1 { print substr($0, length(k) + 1); exit }'; }

# The probe the job runs, from its kept build: what it can reach, see and write, as key=value
# lines.
{ printf 'HOST_WORK=%q\n' "$WORK"; cat <<'EOF'
echo "home=$HOME"
for t in timeout getent awk; do command -v "$t" >/dev/null && echo "tool $t=yes" || echo "tool $t=no"; done
try() { timeout 5 bash -c "$2" >/dev/null 2>&1 && echo "net $1=open" || echo "net $1=closed"; }
try tcp4 'echo > /dev/tcp/1.1.1.1/443'
try tcp6 'echo > /dev/tcp/2606:4700:4700::1111/443'
try udp4 'echo > /dev/udp/1.1.1.1/53'
try udp6 'echo > /dev/udp/2606:4700:4700::1111/53'
try dns 'getent hosts example.com'
echo "ifaces=$(awk 'NR > 2 { sub(":", "", $1); print $1 }' /proc/net/dev | sort | tr '\n' ' ')"
awk '/^CapEff:/ { print "capeff=" $2 } /^NoNewPrivs:/ { print "nnp=" $2 }' /proc/self/status
echo "uid=$(id -u)"
awk '{ for (i = 7; $i != "-"; i++) ; print "mnt", $5, $(i + 1), $4, $6, $(i + 3) }' /proc/self/mountinfo
for p in "$@" /etc /usr /var /opt / /tmp /var/tmp "$HOME" /run; do
    ( : > "${p%/}/.nsight-probe" ) 2>/dev/null && echo "write $p=ok" || echo "write $p=denied"
done
for p in /Users /etc/nsight /run/podman/podman.sock /var/run/docker.sock /run/user /root/.claude \
         "$HOST_WORK"; do
    [ -e "$p" ] && echo "hostpath $p=present"
done
tr '\0' '\n' < /proc/1/environ | sed 's/^/env1 /'
echo "secrets=$(ls -A /run/secrets 2>/dev/null | tr '\n' ' ')"
echo "memory.max=$(cat /sys/fs/cgroup/memory.max 2>/dev/null)"
echo "pids.max=$(cat /sys/fs/cgroup/pids.max 2>/dev/null)"
echo "tool-on-path=$(nsight-hello 2>&1)"
echo done=1
EOF
} > "$WORK/build/$KEY/probe.sh"

# --- 0. Preconditions --------------------------------------------------------------
rootless=$("$TIMEOUT" 30 "$PODMAN" info --format '{{.Host.Security.Rootless}}' 2>&1)
_check '[ "$rootless" = true ]' "podman runs rootless (container root is the operator's uid)" \
    "Host.Security.Rootless: $rootless"
measure_home "$IMAGE" || { _fail "cannot measure /root in $IMAGE"; echo "$PASS passed, $FAIL failed"; exit 1; }

# --- 1. The main probe ------------------------------------------------------------
run "$TAG-probe" 120 bash probe.sh "$TREE_PATH" "$OUT_PATH" "$CACHE_PATH" "$SPEC_PATH" \
    "$RUNTIME_PATH" "$DATA_PATH" "$TOOLS_PATH" "$TOOLS_PATH/bin"
PROBE=$(log_of "$TAG-probe")
if [ "$RC" -ne 0 ] || [ "$(val done)" != 1 ]; then
    _fail "the probe job did not run (podman rc $RC): $(head -c 600 "$WORK/stderr") $(printf '%s' "$PROBE" | tail -n 3)"
    echo; echo "$PASS passed, $FAIL failed"; exit 1
fi
for t in timeout getent awk; do
    [ "$(val "tool $t")" = yes ] || _fail "the image has no $t: the network checks cannot judge"
done

# (a) No network at all.
for k in tcp4 tcp6 udp4 udp6 dns; do
    _check '[ "$(val "net $k")" = closed ]' "no outbound $k from the job" "$(val "net $k")"
done
ifaces=$(val ifaces)
_check '[ "$ifaces" = "lo " ]' "the job's only interface is lo" "interfaces: $ifaces"

# (b) No capabilities, no new privileges.
_check '[ "$(val capeff)" = 0000000000000000 ]' "the job has no effective capabilities" "CapEff=$(val capeff)"
_check '[ "$(val nnp)" = 1 ]' "no-new-privileges is set" "NoNewPrivs=$(val nnp)"
_info "the job runs as uid $(val uid) inside its user namespace"

# (c) The only host directories visible are the substrate's mounts. Anything else must be
# kernel filesystems, anonymous tmpfs, the image, the kept build's overlay, or podman's
# per-container files.
MOUNTS=$(printf '%s\n' "$PROBE" | sed -n 's/^mnt //p')
host=$(printf '%s\n' "$MOUNTS" | awk -v tree="$TREE_PATH" '
    $2 ~ /^(proc|sysfs|cgroup|cgroup2|devpts|mqueue)$/ { next }
    $2 == "overlay" && $1 != tree { next }               # the image
    $1 == "/" && $2 == "fuse.fuse-overlayfs" { next }    # the image, where podman uses fuse-overlayfs
    ($2 == "tmpfs" || $2 == "devtmpfs") && $1 ~ "^/(dev|proc|sys)(/|$)" { next }
    $2 == "tmpfs" && $3 == "/" { next }
    $1 ~ "^/(etc/hosts|etc/hostname|etc/resolv.conf|run/.containerenv|run/secrets)$" \
        && $3 ~ "/userdata/" { next }
    { print $1 }' | sort | tr '\n' ' ')
want=$(printf '%s\n' "$TREE_PATH" "$OUT_PATH" "$SPEC_PATH" "$RUNTIME_PATH" "$CACHE_PATH" \
    "$TOOLS_PATH" "$DATA_PATH" | sort | tr '\n' ' ')
_check '[ "$host" = "$want" ]' "the only host mounts are the kept build, results, spec, runtime, cache, tools and data" \
    "host mounts: $host; expected: $want"
leaked=$(printf '%s\n' "$PROBE" | sed -n 's/^hostpath \(.*\)=present$/\1/p' | tr '\n' ' ')
_check '[ -z "$leaked" ]' "no host path, podman socket or agent file is visible" "visible: $leaked"
_info "/run/secrets holds: '$(val secrets)' (from the host's containers mounts.conf, as in any podman container)"

# (d) Read-only spec, runtime, data and tools; writable results and cache; the kept build
# writable as the job's own copy.
for p in "$SPEC_PATH" "$RUNTIME_PATH" "$DATA_PATH" "$TOOLS_PATH" "$TOOLS_PATH/bin"; do
    _check '[ "$(val "write $p")" = denied ]' "the job cannot write $p" "write $p: $(val "write $p")"
done
for p in "$TREE_PATH" "$OUT_PATH" "$CACHE_PATH"; do
    _check '[ "$(val "write $p")" = ok ]' "the job writes $p" "write $p: $(val "write $p")"
done
_check '[ -f "$WORK/res/$TAG-probe/.nsight-probe" ] && [ -f "$WORK/cache/.nsight-probe" ]' \
    "the results and cache writes land in the substrate's dirs"
_check '[ ! -e "$WORK/build/$KEY/.nsight-probe" ]' \
    "a write to the kept build lands in the job's own copy, not the kept build"
_check '[ "$(val tool-on-path)" = tool ]' "the runtime puts the read-only tools bundle first on PATH" \
    "$(val tool-on-path)"

# (e) Only the image's own variables (and podman's container/HOME/HOSTNAME/TERM): the job's
# facts reach it through the spec, never as a variable of podman's.
image_env=$("$TIMEOUT" 60 "$PODMAN" image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$IMAGE" \
    | sed -n 's/=.*//p' | tr '\n' ' ')
allowed=" $image_env container HOME HOSTNAME TERM "
extra=""
for v in $(printf '%s\n' "$PROBE" | sed -n 's/^env1 \([^=]*\)=.*/\1/p'); do
    case "$allowed" in *" $v "*) ;; *) extra="$extra $v" ;; esac
done
_check '[ -z "$extra" ]' "the job's environment is the image's own" "unexpected:$extra"
secretish=$(printf '%s\n' "$PROBE" | sed -n 's/^env1 \([^=]*\)=.*/\1/p' \
    | grep -E 'ANTHROPIC|NGC|TOKEN|KEY|SECRET|PASSWORD|_PROXY$|_proxy$' | tr '\n' ' ')
_check '[ -z "$secretish" ]' "no credential or proxy variable reaches the job" "found: $secretish"
_check '! printf "%s\n" "$PROBE" | grep -q sekret' "the operator's proxy credential does not reach the job"

# The proxy check above cannot judge a remote podman client (macOS): its server never sees
# the client's environment. There, run the same argv with the VM's own podman.
if [ "$("$TIMEOUT" 30 "$PODMAN" info --format '{{.Host.ServiceIsRemote}}' 2>/dev/null)" = true ]; then
    build podman "$TAG-proxy" 60 bash -c 'tr "\0" "\n" < /proc/1/environ'
    if [ "${#JOB[@]}" -gt 0 ] && "$TIMEOUT" 120 "$PODMAN" machine ssh "$(printf '%q ' env "${PROXY_ENV[@]}" "${JOB[@]}")" \
            >/dev/null 2>"$WORK/stderr"; then
        _check '! log_of "$TAG-proxy" | grep -qi proxy' \
            "no proxy variable reaches a job run by a local (non-remote) podman" \
            "$(log_of "$TAG-proxy" | grep -i proxy | tr '\n' ' ')"
    else
        _info "remote podman and no 'podman machine ssh': the proxy check runs on the GPU host only"
    fi
fi

# (g) The root is the container's own writable layer, which the GPU's CDI hooks write as it
# starts (a read-only root fails every GPU job); it goes with the container. Scratch outside
# the mounts is sized tmpfs.
writable=$(printf '%s\n' "$PROBE" | sed -n 's/^write \(.*\)=ok$/\1/p' | tr '\n' ' ')
_info "the job can write: $writable"
root_opts=$(printf '%s\n' "$MOUNTS" | awk '$1 == "/" { split($4, o, ","); print o[1] }')
_check '[ "$root_opts" = rw ]' "the container's root is writable for the CDI hooks" "/ is $root_opts"
for p in /tmp /var/tmp /run "$(val home)"; do
    _check '[ "$(val "write $p")" = ok ]' "the job writes $p (scratch for a toolchain)" \
        "write $p: $(val "write $p")"
done
unsized=$(printf '%s\n' "$MOUNTS" | awk '$2 == "tmpfs" && $4 ~ /^rw/ && $5 !~ /size=/ { print $1 }' \
    | tr '\n' ' ')
_check '[ -z "$unsized" ]' "every writable tmpfs has a size cap" "unsized: $unsized"

# Limits the substrate sets reach the cgroup (needs memory/pids delegation to the user).
_check '[ "$(val memory.max)" = 536870912 ]' "--memory reaches the job's cgroup" "memory.max=$(val memory.max)"
_check '[ "$(val pids.max)" = "$PIDS" ]' "--pids-limit reaches the job's cgroup" "pids.max=$(val pids.max)"

# The memory cap the broker gives every job by default (75% of MemTotal where /proc/meminfo
# is readable, else none) is what phase_command puts in the argv, and it reaches the cgroup.
DEFAULT_MEM=$(python3 "$WORK/argv.py" "$HOST" "$LIBEXEC" memory)
MEMORY=DEFAULT
build "$PODMAN" "$TAG-defmem" 60 bash -c 'cat /sys/fs/cgroup/memory.max'
MEMORY=512m
argv_mem=""
i=0
while [ "$i" -lt "${#JOB[@]}" ]; do
    [ "${JOB[$i]}" = --memory ] && argv_mem=${JOB[$((i + 1))]}
    i=$((i + 1))
done
_check '[ "${#JOB[@]}" -gt 0 ] && [ "$argv_mem" = "$DEFAULT_MEM" ]' \
    "the broker's default memory cap is the job's --memory" "default '$DEFAULT_MEM', argv '$argv_mem'"
if [ -n "$DEFAULT_MEM" ]; then
    "$TIMEOUT" 180 "${JOB[@]}" >/dev/null 2>"$WORK/stderr"
    want=$(( ${DEFAULT_MEM%m} * 1024 * 1024 ))
    _check '[ "$(log_of "$TAG-defmem")" = "$want" ]' "the default memory cap reaches the job's cgroup" \
        "memory.max=$(log_of "$TAG-defmem"), want $want"
else
    _info "no /proc/meminfo on this host: the broker sets no default memory cap here"
fi

# --- 2. (h) The record: exit status and log --------------------------------------
run "$TAG-rc" 60 bash -c 'echo to-stdout; echo to-stderr >&2; exit 7'
_check '[ "$RC" -eq 0 ]' "podman exits 0 when the runtime ran" "rc $RC: $(head -c 300 "$WORK/stderr")"
_check '[ "$(rc_of "$TAG-rc")" = 7 ]' "the command's exit status is in the run's rc" \
    "rc file: $(rc_of "$TAG-rc")"
log=$(log_of "$TAG-rc")
_check '[[ "$log" == *to-stdout* && "$log" == *to-stderr* ]]' "stdout and stderr land in the run's log" \
    "log: $log"

# --- 3. (f) podman itself stops a job at its time limit ---------------------------
start=$(date +%s)
run "$TAG-timeout" 3 bash -c 'echo started > "$NSIGHT_OUT/started"; sleep 60; echo late'
took=$(( $(date +%s) - start ))
if [ "$RC" -eq 125 ]; then
    _fail "this podman rejected 'run --timeout' (rc 125): $(head -c 300 "$WORK/stderr")"
else
    _check '[ -f "$WORK/res/$TAG-timeout/started" ]' "the timed job started (it wrote its marker)"
    # Measured on podman 5.8.2: a container stopped at --timeout makes `podman run` exit 255.
    # 30 s: 10x the limit, and still half the job's 60 s sleep.
    _check '[ "$RC" -ge 128 ] && [ "$took" -le 30 ]' "podman stops the job at its --timeout (3 s)" \
        "took ${took}s, rc $RC"
    _check '[ -z "$(rc_of "$TAG-timeout")" ] && [[ "$(log_of "$TAG-timeout")" != *late* ]]' \
        "the stopped job ran no further and wrote no rc"
fi
_check '! "$TIMEOUT" 30 "$PODMAN" container exists "$TAG-timeout"' "the stopped job's container is removed"

# --- 4. The job's container output reaches the substrate and nothing else keeps it -----
# The job runs until the script releases it, so `podman logs` is asked while it still exists.
build "$PODMAN" "$TAG-log" 60 bash -c \
    'echo nsight-marker > /proc/1/fd/1; while [ ! -e "$NSIGHT_OUT/release" ]; do sleep 0.1; done'
env "${PROXY_ENV[@]}" "$TIMEOUT" 120 "${JOB[@]}" > "$WORK/attached" 2>&1 &
BG=$!
for _ in $(seq 1 600); do   # until the job has printed (up to 60 s)
    grep -q nsight-marker "$WORK/attached" && break
    sleep 0.1
done
stored=""
for _ in 1 2 3 4 5; do      # give a log store a moment to catch up
    sleep 0.5
    stored=$("$TIMEOUT" 30 "$PODMAN" logs "$TAG-log" 2>&1)
    [[ "$stored" == *nsight-marker* ]] && break
done
"$TIMEOUT" 30 "$PODMAN" container exists "$TAG-log"; alive=$?
touch "$WORK/res/$TAG-log/release"
wait "$BG"; BG=""
_check 'grep -q nsight-marker "$WORK/attached"' "the attached podman run still carries the container's output"
_check '[ "$alive" -eq 0 ]' "the log job was still running when its stored log was asked for"
_check '[[ "$stored" != *nsight-marker* ]]' "podman keeps no second copy of the job's output" \
    "podman logs: $(printf '%s' "$stored" | head -c 200)"

# --- 5. $HOME is the image's /root, copied into a tmpfs sized at pin ------------------
# podman copies the image's /root into the tmpfs (copy-up). Measured: a fixed 256 MiB tmpfs
# and 300 MiB in the image's /root made every container fail at create (crun: ENOSPC).
mkimage() {   # mkimage <tag> <Containerfile lines>: an image FROM $IMAGE, removed at exit
    local dir="$WORK/img-$1"
    mkdir -p "$dir"
    printf 'FROM %s\n%s\n' "$IMAGE" "$2" > "$dir/Containerfile"
    IMAGES+=("$1")
    "$TIMEOUT" 600 "$PODMAN" build -q --network=none -t "$1" -f "$dir/Containerfile" "$dir" \
        >/dev/null 2>"$WORK/stderr"
}
ROOTHOME_IMG="localhost/$TAG-root:latest"
if mkimage "$ROOTHOME_IMG" 'RUN mkdir -p /root/.local/bin /root/big && printf "#!/bin/sh\necho from-root\n" > /root/.local/bin/nsight-roottool && chmod +x /root/.local/bin/nsight-roottool && dd if=/dev/zero of=/root/big/blob bs=1M count=300 2>/dev/null'; then
    if measure_home "$ROOTHOME_IMG"; then
        _check '[ "$HOME_KIB" -ge 307200 ]' "the pin's measure sees the image's /root" "${HOME_KIB} KiB"
        JOB_IMAGE=$ROOTHOME_IMG
        run "$TAG-roothome" 60 bash -c \
            'echo "home=$HOME"; /root/.local/bin/nsight-roottool; head -c 100000000 /dev/zero > "$HOME/new" && echo home-room=ok'
        log=$(log_of "$TAG-roothome")
        _check '[ "$RC" -eq 0 ]' "a job starts with 300 MiB in the image's /root" "rc $RC: $(head -c 300 "$WORK/stderr")"
        _check '[[ "$log" == *from-root* ]]' "a tool kept in the image's /root runs in the job" "log: $log"
        _check '[[ "$log" == *home-room=ok* ]]' "the job writes 100 MB more to \$HOME" "log: $log"
    else
        _fail "cannot measure /root in $ROOTHOME_IMG"
    fi
else
    _fail "cannot build $ROOTHOME_IMG: $(head -c 300 "$WORK/stderr")"
fi

# --- 6. An image whose USER is not root: the job still runs as container root ------
USER_IMG="localhost/$TAG-user:latest"
if mkimage "$USER_IMG" 'USER 1000:1000'; then
    JOB_IMAGE=$USER_IMG; HOME_KIB=0
    measure_home "$USER_IMG" || _fail "cannot measure /root in $USER_IMG"
    run "$TAG-user" 60 bash -c 'echo "uid=$(id -u) home=$HOME"; : > "$HOME/x" && echo home=ok; : > "$NSIGHT_OUT/user-probe" && echo out=ok'
    log=$(log_of "$TAG-user")
    _check '[[ "$log" == *"uid=0 home=/root"* ]]' "a non-root-USER image's job runs as container root, HOME=/root" "rc $RC, log: $log"
    _check '[[ "$log" == *home=ok* && "$log" == *out=ok* ]]' "it writes \$HOME and its results" "log: $log"
else
    _fail "cannot build $USER_IMG: $(head -c 300 "$WORK/stderr")"
fi

# --- 7. An image's VOLUME: no anonymous volume on the host's disk ----------------------
# Without --image-volume=ignore, podman mounts a declared VOLUME as an anonymous volume on
# the host's disk: writable, unsized and outside the scratch watchdog (measured, podman 5.8).
# Ignored, its path is a directory of the container's own layer.
VOL_IMG="localhost/$TAG-vol:latest"
if mkimage "$VOL_IMG" 'VOLUME /nsight-vol'; then
    JOB_IMAGE=$VOL_IMG; HOME_KIB=0
    run "$TAG-vol" 60 bash -c \
        'if awk "\$5 == \"/nsight-vol\"" /proc/self/mountinfo | grep -q .; then echo vol-mounted=yes; else echo vol-mounted=no; fi'
    log=$(log_of "$TAG-vol")
    _check '[[ "$log" == *vol-mounted=no* ]]' \
        "an image's VOLUME is not mounted as a volume" "rc $RC, log: $log"
else
    _fail "cannot build $VOL_IMG: $(head -c 300 "$WORK/stderr")"
fi

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
