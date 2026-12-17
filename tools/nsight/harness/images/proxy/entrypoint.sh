#!/bin/sh
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -eu

# Build active allowlist: the operator's additions and the hosts of the session's configured
# providers (written by the host at every launch); with neither, no host is reachable
: > /etc/tinyproxy/allowlist
[ -f /etc/tinyproxy/allowlist.operator ] && \
    cat /etc/tinyproxy/allowlist.operator >> /etc/tinyproxy/allowlist
[ -f /etc/tinyproxy/allowlist.derived ] && \
    cat /etc/tinyproxy/allowlist.derived >> /etc/tinyproxy/allowlist

# Start tinyproxy (config drops to tinyproxy user). It binds its port, goes into the background
# and then writes its pid file, so the file means it is serving. 5 s for that.
TINYPROXY_PIDFILE=/run/tinyproxy/tinyproxy.pid
rm -f "$TINYPROXY_PIDFILE"
tinyproxy -c /etc/tinyproxy/tinyproxy.conf
i=0
until [ -s "$TINYPROXY_PIDFILE" ]; do
    i=$((i + 1))
    [ "$i" -le 100 ] || { echo "nsight-proxy: tinyproxy wrote no pid file; stopping" >&2; exit 1; }
    sleep 0.05
done
TINYPROXY_PID=$(cat "$TINYPROXY_PIDFILE")

TINYPROXY_UID=$(id -u tinyproxy)

# Allow loopback (intra-pod communication, including HTTPS_PROXY at 127.0.0.1:8118)
iptables -A OUTPUT -o lo -j ACCEPT

# Allow tinyproxy to reach the internet
iptables -A OUTPUT -m owner --uid-owner "$TINYPROXY_UID" -j ACCEPT

# Block everything else from the pod
iptables -A OUTPUT -j DROP

# The same rules for IPv6: the pod's network (slirp4netns, pasta) gives it an IPv6 address and
# default route, and an empty ip6tables chain accepts everything. A kernel with no IPv6 stack
# has nothing to filter; any other failure stops the entrypoint (set -e), so no agent starts.
# The kernel's own router and neighbor solicitations and neighbor advertisements (ICMPv6 133,
# 135, 136) have no owner uid; without them tinyproxy cannot find the IPv6 gateway. The agent
# cannot send them: that needs CAP_NET_RAW, and a ping socket sends only echo requests.
if [ -e /proc/net/if_inet6 ]; then
    ip6tables -A OUTPUT -o lo -j ACCEPT
    for icmp6_type in 133 135 136; do
        ip6tables -A OUTPUT -p ipv6-icmp --icmpv6-type "$icmp6_type" -j ACCEPT
    done
    ip6tables -A OUTPUT -m owner --uid-owner "$TINYPROXY_UID" -j ACCEPT
    ip6tables -A OUTPUT -j DROP
fi

# The credential proxy: holds the agent's model credential, which only this container has.
# It runs as uid 1001 (the operator's uid in the pod, so it can read a 0600 credential the
# operator owns; tinyproxy's uid cannot), with no capability, and no off-box egress of its own:
# the rules above accept only tinyproxy's uid, so it reaches its upstream through tinyproxy.
CREDPROXY_PID=""
if [ -f /etc/credproxy/routes.json ]; then
    mkdir -p /run/credproxy
    chown 1001:1001 /run/credproxy
    CREDPROXY_READY=/run/credproxy/ready \
        setpriv --reuid=1001 --regid=1001 --clear-groups --no-new-privs \
        --bounding-set=-all --inh-caps=-all \
        python3 /opt/credproxy/credproxy.py /etc/credproxy/routes.json &
    CREDPROXY_PID=$!
fi

# Stop if either service dies: a pod with no proxy, or no credential proxy, is not a working one.
# Meanwhile keep tinyproxy's log bounded: past the size, it becomes tinyproxy.log.1 (replacing
# the last one) and a SIGHUP (which also rereads the allowlist) has tinyproxy start a new file.
# The agent makes a log line with every request, so the newest lines are the ones kept.
LOG=/var/log/tinyproxy/tinyproxy.log
LOG_ROTATE_BYTES=${NSIGHT_PROXY_LOG_ROTATE_BYTES:-8388608}
# A stop (TERM, INT) reaches credproxy, which writes its token counters on TERM; PID 1 waits up
# to 2 s for it to exit, well inside podman's stop timeout.
stop() {
    if [ -n "$CREDPROXY_PID" ]; then
        kill -TERM "$CREDPROXY_PID" 2>/dev/null || true
        i=0
        while [ "$i" -lt 20 ] && kill -0 "$CREDPROXY_PID" 2>/dev/null; do
            sleep 0.1
            i=$((i + 1))
        done
    fi
    exit 0
}
trap stop TERM INT
while kill -0 "$TINYPROXY_PID" 2>/dev/null \
        && { [ -z "$CREDPROXY_PID" ] || kill -0 "$CREDPROXY_PID" 2>/dev/null; }; do
    if [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt "$LOG_ROTATE_BYTES" ]; then
        mv -f "$LOG" "$LOG.1" && kill -HUP "$TINYPROXY_PID"
    fi
    sleep 1
done
echo "nsight-proxy: tinyproxy or credproxy exited; stopping" >&2
exit 1
