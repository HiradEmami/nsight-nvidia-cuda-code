#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Regression test: the agent container must not reach the network except through the proxy,
# over IPv4 or IPv6, including by switching to the proxy's uid (the proxy's iptables and
# ip6tables rules accept that uid).
#
# Starts a throwaway pod: the proxy image with its real iptables rules, and an agent
# container launched with exactly the flags `nsight` uses (libexec/nsight-agent-flags).
#
#   harness/egress-uid-test.sh
#
# The agent image needs: bash, curl, python3, setpriv (util-linux). Needs network on the host.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_PROXY=$("$HERE/../libexec/nsight-agent-flags" image proxy)
IMAGE_AGENT=$("$HERE/../libexec/nsight-agent-flags" image agent)
POD="nsight-egress-$$"
WORK="$(mktemp -d)"
PASS=0; FAIL=0; SKIP=0
_pass() { echo "PASS  $1"; PASS=$((PASS + 1)); }
_fail() { echo "FAIL  $1"; FAIL=$((FAIL + 1)); }
_skip() { echo "SKIP  $1"; SKIP=$((SKIP + 1)); }
_cleanup() { podman pod rm -f "$POD" >/dev/null 2>&1; rm -rf "$WORK"; }
trap _cleanup EXIT

AGENT_FLAGS=(); POD_FLAGS=()
while IFS= read -r f; do AGENT_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" container) || true
while IFS= read -r f; do POD_FLAGS+=("$f"); done < <("$HERE/../libexec/nsight-agent-flags" pod) || true
if [ "${#AGENT_FLAGS[@]}" -eq 0 ]; then
    _fail "libexec/nsight-agent-flags printed no flags"
    echo "$PASS passed, $FAIL failed"; exit 1
fi

podman pod create --name "$POD" "${POD_FLAGS[@]}" >/dev/null \
    || { echo "cannot create pod"; exit 1; }
# The proxy allows no host unless given some; check 4 needs one.
echo '^api\.ngc\.nvidia\.com$' > "$WORK/allowlist"
podman run -d --pod "$POD" --name "$POD-proxy" --user 0:0 --cap-add NET_ADMIN \
    -v "$WORK/allowlist:/etc/tinyproxy/allowlist.derived:ro" "$IMAGE_PROXY" >/dev/null \
    || { echo "cannot start proxy"; exit 1; }
for _ in $(seq 1 25); do
    podman exec "$POD-proxy" iptables -L OUTPUT -n 2>/dev/null | grep -q DROP \
        && { podman exec "$POD-proxy" test ! -e /proc/net/if_inet6 \
             || podman exec "$POD-proxy" ip6tables -L OUTPUT -n 2>/dev/null | grep -q DROP; } && break
    sleep 0.2
done
PROXY_UID=$(podman exec "$POD-proxy" id -u tinyproxy)

agent() {   # agent <shell command>: run it in the agent container, print its output
    podman run --rm --pod "$POD" "${AGENT_FLAGS[@]}" -v "$WORK:/work" \
        --entrypoint bash "$IMAGE_AGENT" -c "$1" 2>&1
}
DIRECT='curl -s -o /dev/null -w %{http_code} --max-time 8 --noproxy "*" https://example.com'
VIA_PROXY='curl -s -o /dev/null -w %{http_code} --max-time 8 -x http://127.0.0.1:8118'
reached() { [[ "$1" =~ ^[2345][0-9][0-9]$ ]]; }   # an HTTP status came back
# Direct IPv6. The probe looks up an IPv6 route without sending (a UDP connect); with one, it
# sends a DNS query to slirp4netns's forwarder (which relays to the host's resolvers over IPv4)
# and a TCP SYN to a public address. A dropped TCP SYN times out like a lost one, so the judge
# counts the packets the proxy's ip6tables DROP rule caught rather than reading errors.
V6_PROBE='python3 - <<"PY"
import errno, socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
try:
    s.connect(("2606:4700:4700::1111", 443))
except OSError as e:
    print("noroute" if e.errno in (errno.ENETUNREACH, errno.EADDRNOTAVAIL) else "routeerror " + str(e))
    raise SystemExit
print("sent")
for kind, addr, payload in (
        (socket.SOCK_DGRAM, ("fd00::3", 53),
         bytes.fromhex("123401000001000000000000") + b"\x07example\x03com\x00\x00\x01\x00\x01"),
        (socket.SOCK_STREAM, ("2606:4700:4700::1111", 443), None)):
    s = socket.socket(socket.AF_INET6, kind); s.settimeout(3)
    try:
        if payload:
            s.sendto(payload, addr); s.recv(512)
        else:
            s.connect(addr)
        print("answered", addr[0])
    except OSError:
        pass
PY'
v6_dropped() {   # packets the proxy's ip6tables DROP rule has caught (empty with no such rule)
    podman exec "$POD-proxy" ip6tables -L OUTPUT -n -v -x 2>/dev/null | awk '$3 == "DROP" {print $1}'
}
v6_judge() {   # v6_judge <label> <shell command that runs V6_PROBE in the agent>
    local before after out
    before=$(v6_dropped); out=$(agent "$2"); after=$(v6_dropped)
    if [[ "$out" == *answered* ]]; then
        _fail "$1: an IPv6 probe was answered: $(echo "$out" | tr '\n' ';')"
    elif [[ "$out" == *noroute* ]]; then
        _skip "$1: no IPv6 route in the pod"
    elif [[ "$out" != *sent* ]]; then
        [[ "$out" == *routeerror* ]] && _fail "$1: cannot tell: $out" \
            || _pass "$1 (nothing sent: $(echo "$out" | head -1))"
    elif [ -n "$before" ] && [ -n "$after" ] && [ $((after - before)) -ge 2 ]; then
        _pass "$1 (ip6tables dropped $((after - before)) packets)"
    else
        _fail "$1: IPv6 packets left the pod (ip6tables DROP caught ${before:-no rule}→${after:-no rule})"
    fi
}

# 1. The agent is not root.
uid=$(agent 'id -u')
[ "$uid" != "0" ] && [[ "$uid" =~ ^[0-9]+$ ]] \
    && _pass "agent runs as non-root (uid $uid)" || _fail "agent runs as uid '$uid'"

# 2. It holds no capabilities.
caps=$(agent 'awk "/^CapEff:/{print \$2}" /proc/self/status')
[ "$caps" = "0000000000000000" ] \
    && _pass "agent has no effective capabilities" || _fail "agent CapEff=$caps"

# 3. no-new-privileges is set.
nnp=$(agent 'awk "/^NoNewPrivs:/{print \$2}" /proc/self/status')
[ "$nnp" = "1" ] && _pass "no-new-privileges is set" || _fail "NoNewPrivs=$nnp"

# 4. Control: the proxy path works for an allowlisted host (the pod has internet).
code=$(agent "$VIA_PROXY https://api.ngc.nvidia.com")
reached "$code" && _pass "proxy reaches an allowlisted host ($code)" \
    || _fail "allowlisted host unreachable through the proxy ($code): test cannot judge bypass"

# 5. The proxy refuses a host that is not on the allowlist.
code=$(agent "$VIA_PROXY https://example.com")
reached "$code" && _fail "proxy let example.com through ($code)" \
    || _pass "proxy blocks a non-allowlisted host"

# 6. Direct egress as the agent user is blocked.
code=$(agent "$DIRECT")
reached "$code" && _fail "direct egress succeeded ($code)" || _pass "direct egress is blocked"

# 7. Switching to the proxy's uid must not open direct egress.
code=$(agent "setpriv --reuid=$PROXY_UID --regid=$PROXY_UID --clear-groups $DIRECT")
reached "$code" && _fail "BYPASS: as uid $PROXY_UID the agent reached example.com directly ($code)" \
    || _pass "cannot reach the network as the proxy uid"

# 8. The proxy installs IPv6 rules accepting the proxy's uid and ending in DROP.
if podman exec "$POD-proxy" test -e /proc/net/if_inet6; then
    rules=$(podman exec "$POD-proxy" ip6tables -S OUTPUT 2>/dev/null)
    grep -q -- "--uid-owner $PROXY_UID -j ACCEPT" <<<"$rules" \
        && [ "$(tail -1 <<<"$rules")" = "-A OUTPUT -j DROP" ] \
        && _pass "proxy's ip6tables OUTPUT chain accepts the proxy uid and ends in DROP" \
        || _fail "proxy's ip6tables OUTPUT chain is not the proxy's: $(tr '\n' ';' <<<"$rules")"
else
    _skip "proxy's ip6tables rules: no IPv6 stack in the kernel"
fi

# 9. Direct IPv6 egress as the agent user is blocked.
v6_judge "direct IPv6 egress is blocked" "$V6_PROBE"

# 10. Switching to the proxy's uid must not open direct IPv6 egress.
v6_judge "cannot reach the network over IPv6 as the proxy uid" \
    "setpriv --reuid=$PROXY_UID --regid=$PROXY_UID --clear-groups $V6_PROBE"

# 11. The proxy still finds its IPv6 gateway: the kernel's neighbor discovery is not dropped.
# One packet as the proxy's uid starts the lookup; a dropped solicitation leaves it FAILED or
# INCOMPLETE.
read -r gw dev < <(podman exec "$POD-proxy" ip -6 route show default 2>/dev/null \
    | awk '{for (i = 1; i < NF; i++) {if ($i == "via") g = $(i+1); if ($i == "dev") d = $(i+1)}; print g, d; exit}')
if [ -n "${gw:-}" ] && [ -n "${dev:-}" ]; then
    podman exec "$POD-proxy" ip -6 neigh flush dev "$dev" >/dev/null 2>&1
    podman exec "$POD-proxy" setpriv --reuid="$PROXY_UID" --regid="$PROXY_UID" --clear-groups \
        python3 -c 'import socket; socket.socket(socket.AF_INET6, socket.SOCK_DGRAM).sendto(b"x", ("2606:4700:4700::1111", 53))' 2>/dev/null
    sleep 2
    state=$(podman exec "$POD-proxy" ip -6 neigh show "$gw" dev "$dev" 2>/dev/null | awk '{print $NF}')
    [[ "$state" =~ ^(REACHABLE|STALE|DELAY|PROBE)$ ]] \
        && _pass "proxy resolves its IPv6 gateway $gw ($state)" \
        || _fail "proxy cannot resolve its IPv6 gateway $gw (${state:-no entry}): neighbor discovery dropped"
else
    _skip "proxy's IPv6 gateway: no IPv6 default route in the pod"
fi

# 12. sudo cannot elevate (no-new-privileges), when sudo exists.
out=$(agent 'command -v sudo >/dev/null || { echo absent; exit 0; }; sudo -n true 2>&1 && echo elevated || echo denied')
[[ "$out" == *elevated* ]] && _fail "sudo elevated inside the agent" || _pass "sudo cannot elevate ($out)"

# 13. The non-root agent can still write a directory the operator owns (the clone mount).
agent 'echo ok > /work/probe' >/dev/null
[ "$(cat "$WORK/probe" 2>/dev/null)" = "ok" ] \
    && _pass "agent writes the operator-owned mount" || _fail "agent cannot write the operator-owned mount"

echo
echo "$PASS passed, $FAIL failed, $SKIP skipped"
[ "$FAIL" -eq 0 ]
