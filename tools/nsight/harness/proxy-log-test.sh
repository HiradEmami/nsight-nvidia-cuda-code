#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# The proxy's egress log: tinyproxy writes it, logs a refused host, rotates it past its size
# (and keeps writing the new file), and `podman cp` reads it from the stopped container, as
# `nsight` does when it removes a pod (bin/nsight _save_egress).
#
# Starts a throwaway pod: the proxy image with a small rotation size, and an agent container
# launched with the flags `nsight` uses (libexec/nsight-agent-flags).
#
#   harness/proxy-log-test.sh
#
# The agent image needs: bash, curl.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_PROXY=$("$HERE/../libexec/nsight-agent-flags" image proxy)
IMAGE_AGENT=$("$HERE/../libexec/nsight-agent-flags" image agent)
POD="nsight-proxylog-$$"
WORK="$(mktemp -d)"
ROTATE_BYTES=4096
LOG=/var/log/tinyproxy/tinyproxy.log
PASS=0; FAIL=0
_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }
_cleanup() { podman pod rm -f "$POD" >/dev/null 2>&1; rm -rf "$WORK"; }
trap _cleanup EXIT

AGENT_FLAGS=(); POD_FLAGS=()
while IFS= read -r f; do AGENT_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" container) || true
while IFS= read -r f; do POD_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" pod) || true

podman pod create --name "$POD" "${POD_FLAGS[@]}" >/dev/null || { echo "cannot create pod"; exit 1; }
podman run -d --pod "$POD" --name "$POD-proxy" --user 0:0 --cap-add NET_ADMIN \
    -e NSIGHT_PROXY_LOG_ROTATE_BYTES="$ROTATE_BYTES" "$IMAGE_PROXY" >/dev/null \
    || { echo "cannot start proxy"; exit 1; }
for _ in $(seq 1 25); do
    podman exec "$POD-proxy" iptables -L OUTPUT -n 2>/dev/null | grep -q DROP && break
    sleep 0.2
done

refused() {   # refused <host>...: ask the proxy for each host (none is on its allowlist)
    local hosts="$*"
    podman run --rm --pod "$POD" "${AGENT_FLAGS[@]}" --entrypoint bash "$IMAGE_AGENT" -c \
        "for h in $hosts; do curl -s -o /dev/null --max-time 5 -x http://127.0.0.1:8118 https://\$h/; done" \
        >/dev/null 2>&1
}
in_proxy() { podman exec "$POD-proxy" sh -c "$1" 2>/dev/null; }

# 1. tinyproxy writes its log, as its own user, and logs a refused host.
refused first-probe.example
sleep 1
owner=$(in_proxy "stat -c %U $LOG")
[ "$owner" = tinyproxy ] && _pass "tinyproxy writes its log ($LOG)" \
    || _fail "no log written by tinyproxy (owner: ${owner:-no file}; $(in_proxy 'ls -ld /var/log/tinyproxy'))"
in_proxy "grep -q first-probe.example $LOG" && _pass "a refused host is in the log" \
    || _fail "the refused host is not in the log: $(in_proxy "tail -3 $LOG" | tr '\n' ';')"

# 2. Past the rotation size the log becomes tinyproxy.log.1, and tinyproxy writes a new one.
# The entrypoint checks the size once a second, so a log can pass the rotation size by what is
# written in that second: one run of ten hosts is about 2 KB, paced to one per check.
for i in $(seq 1 5); do
    refused $(for j in $(seq 1 10); do printf 'fill-%d-%d.example ' "$i" "$j"; done)
    sleep 1.2
done
sleep 3   # the entrypoint checks the size once a second
in_proxy "test -f $LOG.1" && _pass "the log rotated past $ROTATE_BYTES bytes" \
    || _fail "no $LOG.1 after $(in_proxy "stat -c %s $LOG") bytes of log"
refused after-rotation.example
sleep 1
if in_proxy "grep -q after-rotation.example $LOG"; then
    _pass "tinyproxy writes the new log after rotating"
elif in_proxy "grep -q after-rotation.example $LOG.1"; then
    _fail "tinyproxy still writes the rotated file (SIGHUP did not reopen its log)"
else
    _fail "the request after rotation is in neither log"
fi
size=$(in_proxy "cat $LOG $LOG.1 | wc -c")
[ "${size:-0}" -le $((4 * ROTATE_BYTES)) ] && _pass "the logs stay bounded ($size bytes)" \
    || _fail "the logs hold $size bytes, past 4 x $ROTATE_BYTES"
echo "      a log line: $(in_proxy "grep -m1 after-rotation.example $LOG" | cut -c1-160)"

# 3. The log is read back from the stopped container, as nsight does before removing the pod.
podman pod stop "$POD" >/dev/null 2>&1
mkdir "$WORK/saved"
podman cp "$POD-proxy:/var/log/tinyproxy/." "$WORK/saved/" 2>/dev/null
[ -s "$WORK/saved/tinyproxy.log" ] && grep -q after-rotation.example "$WORK/saved/tinyproxy.log" \
    && _pass "podman cp reads the log from the stopped proxy" \
    || _fail "podman cp from the stopped proxy got: $(ls -l "$WORK/saved" | tr '\n' ';')"
[ -O "$WORK/saved/tinyproxy.log" ] && _pass "the copy is the operator's" \
    || _fail "the copy is owned by $(stat -c %U "$WORK/saved/tinyproxy.log" 2>/dev/null)"
podman logs "$POD-proxy" >/dev/null 2>&1 && _pass "podman logs reads the stopped proxy's output" \
    || _fail "podman logs cannot read the stopped proxy"

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
