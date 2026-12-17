# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        tinyproxy \
        iptables \
        iproute2 \
        python3 \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# tinyproxy writes its log as the tinyproxy user; the package leaves the directory root's.
RUN chown tinyproxy:tinyproxy /var/log/tinyproxy

COPY harness/tinyproxy.conf /etc/tinyproxy/tinyproxy.conf

COPY harness/images/proxy/credproxy.py /opt/credproxy/credproxy.py
COPY harness/images/proxy/usage_tap.py /opt/credproxy/usage_tap.py
COPY harness/images/proxy/counters.py /opt/credproxy/counters.py

COPY harness/images/proxy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
