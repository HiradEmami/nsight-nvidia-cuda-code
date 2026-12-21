#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Container-based smoke test for the Nsight AI Agent isolation harness.
# Requires: nsight-proxy and nsight-agent-base images built (make build).
set -euo pipefail

PASS=0
FAIL=0
POD_NAME="nsight-smoke-$$"
PROXY_NAME="${POD_NAME}-proxy"
AGENT_NAME="${POD_NAME}-agent"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_PROXY=$("$HERE/../libexec/nsight-agent-flags" image proxy)
IMAGE_AGENT=$("$HERE/../libexec/nsight-agent-flags" image agent)
# The agent container is confined with the flags `nsight` itself uses.
AGENT_FLAGS=(); POD_FLAGS=()
while IFS= read -r _f; do AGENT_FLAGS+=("$_f"); done < <("$HERE/../libexec/nsight-agent-flags" container)
while IFS= read -r _f; do POD_FLAGS+=("$_f"); done < <("$HERE/../libexec/nsight-agent-flags" pod)

NSIGHT_HOME="${NSIGHT_HOME:-$HOME/.nsight}"

_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }

_cleanup() {
    podman pod stop "$POD_NAME" 2>/dev/null || true
    podman pod rm   "$POD_NAME" 2>/dev/null || true
}
trap _cleanup EXIT

echo "Nsight AI Agent harness smoke test"
echo "─────────────────────"

# 1. Image existence
podman image exists "$IMAGE_PROXY" 2>/dev/null \
    && _pass "nsight-proxy image exists" \
    || _fail "nsight-proxy image not found (run: make build)"

podman image exists "$IMAGE_AGENT" 2>/dev/null \
    && _pass "nsight-agent-base image exists" \
    || _fail "nsight-agent-base image not found (run: make build)"

# Bail early if images are missing — remaining tests require them
if [ "$FAIL" -gt 0 ]; then
    echo ""
    echo "Cannot continue — images missing. Run: make -C harness build"
    exit 1
fi

# 2. Pod + containers start
podman pod create --name "$POD_NAME" "${POD_FLAGS[@]}" >/dev/null
podman run -d --pod "$POD_NAME" --name "$PROXY_NAME" --user 0:0 --cap-add NET_ADMIN "$IMAGE_PROXY" >/dev/null

# Wait for iptables DROP rule (max 5s)
for i in $(seq 1 25); do
    if podman exec "$PROXY_NAME" iptables -L OUTPUT -n 2>/dev/null | grep -q DROP; then
        break
    fi
    sleep 0.2
done
podman exec "$PROXY_NAME" iptables -L OUTPUT -n 2>/dev/null | grep -q DROP \
    && _pass "pod starts; proxy iptables DROP rule installed" \
    || _fail "proxy iptables DROP rule not present after 5s"

# 3. The workflow engine is read-only to the agent (root-owned; the agent is nsight-user with no
#     capability), and its hooks still execute from it
podman run --rm --pod "$POD_NAME" "${AGENT_FLAGS[@]}" --entrypoint bash "$IMAGE_AGENT" \
    -c '! touch /usr/local/libexec/nsight/hooks/x 2>/dev/null \
        && ! touch /usr/local/share/nsight/x 2>/dev/null \
        && cd "$(mktemp -d)" && git init -q && nsight-frontier >/dev/null' \
    && _pass "workflow engine read-only to the agent; hooks run from it" \
    || _fail "workflow engine is writable by the agent, or its hooks fail to run"

# 4. claude binary present and responds
podman run --rm --pod "$POD_NAME" "${AGENT_FLAGS[@]}" --entrypoint bash "$IMAGE_AGENT" \
    -c 'claude --version >/dev/null 2>&1' \
    && _pass "claude binary present in agent image" \
    || _fail "claude binary missing from agent image"

# 5. The notify broker's client is on the agent's PATH (the unit tests cover sending)
podman run --rm --pod "$POD_NAME" "${AGENT_FLAGS[@]}" --entrypoint bash "$IMAGE_AGENT" \
    -c 'command -v nsight-notify-send >/dev/null' \
    && _pass "nsight-notify-send present in the agent image" \
    || _fail "nsight-notify-send missing from the agent image"

echo ""
echo "─────────────────────"
echo "Results: $PASS PASS  $FAIL FAIL"
[ "$FAIL" -eq 0 ]
